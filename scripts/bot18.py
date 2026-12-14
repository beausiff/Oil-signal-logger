"""Bot 18 "Edge": the trading rules, by replay over the logged rows. Paper only, never mirrored.

Bot 17's rules (scripts/bot17.py: enter on the forecast, leave 2 hours after the catalyst it names or at
its horizon, the 3% trailing stop and Friday close, no reversal exit, costs through src.rules.trade_pnl,
roll layer on) plus the hard contrarian rule asked for:

  CONTRARIAN_PCT   Do not enter in the direction of a move already made. When the forecast says long and
                   Brent has already risen at least this many percent over the prior 24 hours (or says
                   short and it has already fallen at least this much), the entry is refused ...
  FADE             ... and, when FADE is on, the OPPOSITE side is entered instead (fade the move), with
                   the same exit rules. With FADE off the entry is simply skipped.

Four numbers define the bot: BAR (entry bar), MIN_CONFIDENCE ("medium" lets medium and high through,
"high" only high), CONTRARIAN_PCT (None switches the rule off) and FADE. They are NOT chosen by hand: select()
below is the pre-registered rule, and it only ever sees the FIRST half of the banked month (2 to 16 Nov).
It was written, and committed, before the second half's model answers were computed. The chosen values
are copied into CHOSEN by hand after the backtest report says what select() returned, and the report
checks that they agree. One month proves nothing; see backtest/bot18_30d_report.txt.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from src import config, rules
from src.outcomes import parse_utc, to_float
from src.rules import FLAT, Position
from scripts import bot17
from scripts.replay import roll_rebase

SCORE, CONF, TIMING, HORIZON, DRIVER = "score_b18", "confidence_b18", "expected_timing_b18", "horizon_b18", "driver_event_b18"
AFTER_HOURS = bot17.AFTER_HOURS
MAX_HOLD_HOURS = bot17.MAX_HOLD_HOURS
PRIOR_HOURS = 24
PRIOR_TOLERANCE_HOURS = 3.0       # the reference price may be at most this far before the 24h mark

# --------------------------------------------------------- the registration --
# The candidate grid and the selection rule (fixed before the second half was computed):
BARS = (2, 3, 4, 5)
CONFIDENCES = ("medium", "high")
CONTRARIAN = (None, 1.5, 3.0)             # percent over the prior 24 hours; None = rule off
FADES = (False, True)
MIN_TRADES_TO_CHOOSE = 3
# Used when no configuration has MIN_TRADES_TO_CHOOSE first half trades.
DEFAULT = {"bar": 3, "min_confidence": "medium", "contrarian_pct": 2.0, "fade": False}
# What the live leaderboard runs. Copied from select() on the first half after the backtest; the report says
# whether select() still returns exactly this.
CHOSEN = {"bar": 2, "min_confidence": "medium", "contrarian_pct": 3.0, "fade": True}      # select() on 2 to 16 Nov, backtest/bot18_30d_report.txt


def config_key(c: dict) -> Tuple:
    return (c["bar"], c["min_confidence"], c["contrarian_pct"], c["fade"])


def candidates() -> List[dict]:
    out = []
    for bar in BARS:
        for conf in CONFIDENCES:
            for pct in CONTRARIAN:
                for fade in FADES:
                    if pct is None and fade:
                        continue                  # nothing to fade when the rule is off
                    out.append({"bar": bar, "min_confidence": conf, "contrarian_pct": pct, "fade": fade})
    return out


def complexity(c: dict) -> int:
    return int(c["contrarian_pct"] is not None) + int(bool(c["fade"])) + int(c["min_confidence"] == "high")


def prior_move_24h(points: Sequence[Tuple], now, price_now: Optional[float]) -> Optional[float]:
    """Percent move over the prior 24 hours from earlier rows (time ordered (time, price) pairs) and this row's price."""
    if price_now is None or not price_now:
        return None
    target = now - timedelta(hours=PRIOR_HOURS)
    ref = None
    for t, p in points:
        if t <= target:
            ref = (t, p)
        else:
            break
    if ref is None or (target - ref[0]) > timedelta(hours=PRIOR_TOLERANCE_HOURS) or not ref[1]:
        return None
    return (price_now / ref[1] - 1.0) * 100.0


def replay(rows: List[dict], bar: Optional[int] = None, min_confidence: Optional[str] = None, contrarian_pct="chosen",
           fade: Optional[bool] = None, info: Optional[dict] = None, after_hours: Optional[float] = None,
           prime: Optional[Sequence[dict]] = None):
    """(closed trades, open position, skipped_no_price). Rows must already carry the roll layer
    (leaderboard.race_rows does that) and be in time order. `prime` are earlier rows (same layer) whose prices
    seed the prior 24 hour move, for a replay that starts part way through a history. config is restored on exit."""
    c = CHOSEN
    bar = c["bar"] if bar is None else bar
    min_confidence = c["min_confidence"] if min_confidence is None else min_confidence
    pct = c["contrarian_pct"] if contrarian_pct == "chosen" else contrarian_pct
    fade = c["fade"] if fade is None else fade
    after = AFTER_HOURS if after_hours is None else after_hours
    saved = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE, config.ENTRY_CONFIDENCES)
    config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE = bar, -bar
    config.ENTRY_CONFIDENCES = ("high",) if min_confidence == "high" else ("medium", "high")
    try:
        return _loop(rows, after, bar, pct, fade, info, prime)
    finally:
        config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE, config.ENTRY_CONFIDENCES = saved


def _loop(rows: List[dict], after: float, bar: int, pct: Optional[float], fade: bool, info: Optional[dict],
          prime: Optional[Sequence[dict]] = None):
    position = FLAT
    last_price = None
    trades: List[dict] = []
    skipped = 0
    entry_logged, rolled = None, 0.0
    leave_at, leave_kind, driver, catalyst = None, "", "", ""
    entry_meta: Dict = {}
    points: List[Tuple] = []
    for r in prime or ():
        t0, p0 = parse_utc(str(r.get("run_utc", ""))), to_float(r.get("brent_price"))
        if t0 is not None and p0 is not None:
            points.append((t0, p0))
    counts = {"blocked": 0, "faded": 0}
    for row in rows:
        when = parse_utc(row.get("run_chicago", ""))
        now_utc = parse_utc(str(row.get("run_utc", "")))
        if when is None or now_utc is None:
            continue
        local = when.astimezone(rules.CHICAGO)
        raw = to_float(row.get(SCORE))
        score = int(raw) if raw is not None else None
        confidence = (row.get(CONF) or "").strip() or None
        price = to_float(row.get("brent_price"))
        if price is None:
            skipped += 1
        position, last_price, gap = roll_rebase(position, row, last_price)
        rolled += gap
        before = position
        decide_score = score if not before.is_open else None
        prior = None
        faded = False
        if (decide_score is not None and pct is not None and confidence in config.ENTRY_CONFIDENCES
                and abs(decide_score) >= bar):
            prior = prior_move_24h(points, now_utc, price)
            if prior is not None and ((decide_score > 0 and prior >= pct) or (decide_score < 0 and prior <= -pct)):
                if fade:
                    decide_score, faded = -decide_score, True
                    counts["faded"] += 1
                else:
                    decide_score = None
                    counts["blocked"] += 1
        decision = rules.decide(score=decide_score, confidence=confidence, position=position, now_chicago=local, price=price)
        position = decision.position_after
        if (decision.action == "hold" and before.is_open and price is not None and rules.is_market_open(local)
                and leave_at is not None and now_utc >= leave_at):
            decision = rules.Decision(action="close", position_after=FLAT, exit_reason=leave_kind,
                                      notes="%s_exit" % leave_kind)
            position = FLAT
        if decision.action in ("buy", "sell"):
            position = Position(side=position.side, entry_price=position.entry_price, entry_utc=str(row.get("run_utc", "")),
                                entry_score=position.entry_score, best_price=position.best_price,
                                trade_id="R-%s-%s" % (str(row.get("run_utc", ""))[:16], position.side[0].upper()))
            entry_logged, rolled = position.entry_price, 0.0
            leave_at, leave_kind = bot17.exit_time(now_utc, str(row.get(TIMING, "") or ""), row.get(HORIZON), after)
            driver, catalyst = str(row.get(DRIVER, "") or ""), str(row.get(TIMING, "") or "")
            entry_meta = {"faded": faded, "forecast_score": score, "prior_24h_pct": None if prior is None else round(prior, 3)}
        elif decision.action == "close" and before.is_open:
            exit_price = price
            if exit_price is None:
                exit_price = last_price if last_price is not None else before.entry_price
            entry_at = parse_utc(before.entry_utc or "")
            usd, pnl_pct = rules.trade_pnl(before.side, before.entry_price or 0.0, exit_price or 0.0, entry_at, now_utc)
            hours = round((now_utc - entry_at).total_seconds() / 3600.0, 1) if entry_at else ""
            trade = {"side": before.side, "entry_utc": before.entry_utc, "entry_price": before.entry_price,
                     "entry_score": before.entry_score, "exit_utc": str(row.get("run_utc", "")),
                     "exit_price": exit_price, "reason": decision.exit_reason or "manual",
                     "pnl_usd": usd, "pnl_pct": pnl_pct, "hours": hours, "source": "bot18",
                     "driver": driver, "catalyst_utc": catalyst}
            trade.update(entry_meta)
            if rolled:
                trade["entry_price"], trade["roll_gap"] = entry_logged, round(rolled, 4)
            trades.append(trade)
            rolled, leave_at = 0.0, None
        if price is not None:
            last_price = price
            points.append((now_utc, price))
    if info is not None:
        info["open"] = {"driver": driver, "catalyst_utc": catalyst, "leave_at": leave_at.isoformat() if leave_at else ""} \
            if position.is_open else None
        info["blocked_entries"] = counts["blocked"]
        info["faded_entries"] = counts["faded"]
        if position.is_open and rolled:
            info["open_roll"] = {"entry_price": entry_logged, "roll_gap": round(rolled, 4)}
    return trades, position, skipped


# ------------------------------------------------------------- selection ----

def ending_balance(rows: List[dict], c: dict, prime: Optional[Sequence[dict]] = None) -> Tuple[float, List[dict], Optional[Position], dict]:
    """(balance counting an open position at the last price, trades, open position, info) for one configuration."""
    from scripts import leaderboard
    info: dict = {}
    trades, position, _ = replay(list(rows), bar=c["bar"], min_confidence=c["min_confidence"],
                                 contrarian_pct=c["contrarian_pct"], fade=c["fade"], info=info, prime=prime)
    balance = leaderboard.compound(trades)
    last = leaderboard.last_price(list(rows))
    if position.is_open and last is not None and position.entry_price:
        _, pnl_pct = rules.trade_pnl(position.side, position.entry_price, last, parse_utc(position.entry_utc or ""),
                                     parse_utc(str(rows[-1]["run_utc"])) if rows else None)
        balance *= 1 + pnl_pct / 100.0
    return balance, trades, position, info


def select(first_half: List[dict]) -> Tuple[dict, List[dict], str]:
    """THE SELECTION RULE (written before the second half was computed; it takes the first half rows and
    nothing else, so the second half cannot influence it).

    Among the candidate configurations with at least MIN_TRADES_TO_CHOOSE closed trades on the first half,
    take the highest first half ending balance (an open position counted at the last price). Ties go to the
    simpler configuration (fewer of: contrarian rule on, fade on, high confidence only), then to the higher
    bar. If none has enough trades, DEFAULT.

    Returns (chosen, table, why). The table has every candidate with its first half result."""
    table = []
    for c in candidates():
        balance, trades, position, info = ending_balance(first_half, c)
        table.append(dict(c, balance=balance, trades=len(trades), winners=sum(1 for t in trades if t["pnl_usd"] > 0),
                          blocked=info.get("blocked_entries", 0), faded=info.get("faded_entries", 0)))
    ok = [t for t in table if t["trades"] >= MIN_TRADES_TO_CHOOSE]
    if not ok:
        return dict(DEFAULT), table, "no configuration had %d or more first half trades, so the default is used" % MIN_TRADES_TO_CHOOSE
    best = max(ok, key=lambda t: (round(t["balance"], 6), -complexity(t), t["bar"]))
    chosen = {k: best[k] for k in ("bar", "min_confidence", "contrarian_pct", "fade")}
    return chosen, table, ("the highest first half ending balance among configurations with %d or more trades "
                           "(ties: fewer rule switches, then the higher bar)" % MIN_TRADES_TO_CHOOSE)
