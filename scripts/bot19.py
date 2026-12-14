"""Bot 19 "Panel": the trading rules, by replay over the logged rows. Paper only, never mirrored.

The rules are deliberately few and are the locked rules where they can be (src.rules.decide, src.rules.trade_pnl,
the roll layer, the 3% trailing stop, the Friday close). On top of them:

  the view    on an hour the panel was called (tier 2) with urgency at least URGENCY, the judge's score and
              confidence; on every other hour the screen's (tier 1) score and confidence
  stand aside if the judge says both the bull and the bear are credible and its own confidence is low, the score is
              set to 0 (STAND "zero"), clipped to plus or minus 1 ("clip1") or left alone ("off"). Stand aside is
              the default: with no clear view nothing is traded
  entry       |view| >= BAR with confidence medium or high, flat, market open, no new entry on Friday afternoon
  exit        the catalyst time the view names plus AFTER hours, or, with no future catalyst time, the view's own
              horizon (24 hours by default), never longer than 72 hours; the 3% trailing stop; the Friday close;
              a judge reversal: a panel call that points the other way with |view| >= BAR and medium or high
              confidence closes the position. A screen only (tier 1) hour never closes a trade
  costs       src.rules.trade_pnl (night spread, financing), the contract roll layer, whole balance staked on each trade

Four numbers define the bot: BAR, AFTER, URGENCY, STAND. They are NOT chosen by hand: select() below is the
pre-registered rule, and it only ever sees the FIRST half of the banked month (2 to 16 Nov). It was written, and
committed, before the second half's model answers were computed. The chosen values are copied into CHOSEN by hand
after the backtest report says what select() returned, and the report checks that they agree. One month proves nothing;
see backtest/bot19_30d_report.txt.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from src import config, events, rules
from src.outcomes import parse_utc, to_float
from src.rules import FLAT, Position
from scripts import bot17
from scripts.replay import roll_rebase

SCORE, CONF, TIMING, HORIZON, DRIVER = "score_b19", "confidence_b19", "expected_timing_b19", "horizon_b19", "driver_event_b19"
MAX_HOLD_HOURS = bot17.MAX_HOLD_HOURS

# --------------------------------------------------------- the registration --
# The candidate grid and the selection rule (fixed before the second half was computed):
BARS = (2, 3, 4, 5)
AFTERS = (0.0, 2.0, 4.0)                   # hours after the catalyst time
URGENCIES = (2, 3, 4)                      # minimum tier 1 urgency for a tier 2 view to count
STANDS = ("zero", "clip1", "off")
MIN_TRADES_TO_CHOOSE = 3
# Used when no configuration has MIN_TRADES_TO_CHOOSE first half trades.
DEFAULT = {"bar": 3, "after": 2.0, "urgency": 3, "stand": "zero"}
# What the live leaderboard and the live escalation threshold use. Copied from select() on the first half after the
# backtest; the report says whether select() still returns exactly this.
# select() on the first half (2 to 16 Nov, 358 hours of model answers, backtest/bot19_30d_report.txt of run 49378492541) returned
# bar 2, 2 hours after the catalyst, urgency floor 4, stand aside "zero" (3 trades, $105.78). Copied here by hand, and committed
# BEFORE any second half model answer was computed.
CHOSEN = {"bar": 2, "after": 2.0, "urgency": 4, "stand": "zero"}
STAND_RANK = {"zero": 2, "clip1": 1, "off": 0}


def config_key(c: dict) -> Tuple:
    return (c["bar"], c["after"], c["urgency"], c["stand"])


def candidates() -> List[dict]:
    return [{"bar": b, "after": a, "urgency": u, "stand": s} for b in BARS for a in AFTERS for u in URGENCIES for s in STANDS]


def view(row: dict, cfg: dict) -> Tuple[Optional[int], Optional[str], bool]:
    """(score, confidence, panel view) the bot acts on in this row, under cfg."""
    tier = str(row.get("tier_b19", "") or "")
    urgency = to_float(row.get("urgency_b19"))
    panel = tier == "2" and urgency is not None and urgency >= cfg["urgency"]
    if panel:
        raw = to_float(row.get(SCORE))
        conf = (row.get(CONF) or "").strip() or None
        score = int(raw) if raw is not None else None
        if score is not None and str(row.get("credible_b19", "")) == "B1R1" and conf == "low":
            if cfg["stand"] == "zero":
                score = 0
            elif cfg["stand"] == "clip1":
                score = max(-1, min(1, score))
        return score, conf, True
    raw = to_float(row.get("tier1_score_b19"))
    conf = (row.get("tier1_conf_b19") or "").strip() or None
    if raw is None:                                # a row written before the split columns, or a carried one
        raw = to_float(row.get(SCORE))
        conf = (row.get(CONF) or "").strip() or None
    return (int(raw) if raw is not None else None), conf, False


def replay(rows: List[dict], cfg: Optional[dict] = None, info: Optional[dict] = None, **override):
    """(closed trades, open position, skipped_no_price). Rows must already carry the roll layer
    (leaderboard.race_rows does that) and be in time order. config is restored on exit."""
    cfg = dict(CHOSEN if cfg is None else cfg, **override)
    saved = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE)
    config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE = cfg["bar"], -cfg["bar"]
    try:
        return _loop(rows, cfg, info)
    finally:
        config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE = saved


def _loop(rows: List[dict], cfg: dict, info: Optional[dict]):
    position = FLAT
    last_price = None
    trades: List[dict] = []
    skipped = 0
    entry_logged, rolled = None, 0.0
    leave_at, leave_kind, driver, catalyst, entry_priced = None, "", "", "", ""
    bar = cfg["bar"]
    for row in rows:
        when = parse_utc(row.get("run_chicago", ""))
        now_utc = parse_utc(str(row.get("run_utc", "")))
        if when is None or now_utc is None:
            continue
        local = when.astimezone(rules.CHICAGO)
        score, confidence, panel = view(row, cfg)
        price = to_float(row.get("brent_price"))
        if price is None:
            skipped += 1
        position, last_price, gap = roll_rebase(position, row, last_price)
        rolled += gap
        before = position
        # The locked decision function, with no score once a position is open: no scorer reversal exit.
        decision = rules.decide(score=score if not before.is_open else None, confidence=confidence,
                                position=position, now_chicago=local, price=price)
        position = decision.position_after
        if decision.action == "hold" and before.is_open and price is not None and rules.is_market_open(local):
            reverse = (panel and score is not None and confidence in config.ENTRY_CONFIDENCES and abs(score) >= bar
                       and ((score > 0) != (before.side == "long")))
            if reverse:
                decision = rules.Decision(action="close", position_after=FLAT, exit_reason="judge_reversal", notes="judge_reversal")
                position = FLAT
            elif leave_at is not None and now_utc >= leave_at:
                decision = rules.Decision(action="close", position_after=FLAT, exit_reason=leave_kind, notes="%s_exit" % leave_kind)
                position = FLAT
        if decision.action in ("buy", "sell"):
            position = Position(side=position.side, entry_price=position.entry_price, entry_utc=str(row.get("run_utc", "")),
                                entry_score=position.entry_score, best_price=position.best_price,
                                trade_id="R-%s-%s" % (str(row.get("run_utc", ""))[:16], position.side[0].upper()))
            entry_logged, rolled = position.entry_price, 0.0
            leave_at, leave_kind = bot17.exit_time(now_utc, str(row.get(TIMING, "") or ""), row.get(HORIZON), cfg["after"])
            driver, catalyst = str(row.get(DRIVER, "") or ""), str(row.get(TIMING, "") or "")
            entry_priced = str(row.get("priced_b19", "") or "")
        elif decision.action == "close" and before.is_open:
            exit_price = price
            if exit_price is None:
                exit_price = last_price if last_price is not None else before.entry_price
            entry_at = parse_utc(before.entry_utc or "")
            usd, pct = rules.trade_pnl(before.side, before.entry_price or 0.0, exit_price or 0.0, entry_at, now_utc)
            hours = round((now_utc - entry_at).total_seconds() / 3600.0, 1) if entry_at else ""
            trade = {"side": before.side, "entry_utc": before.entry_utc, "entry_price": before.entry_price,
                     "entry_score": before.entry_score, "exit_utc": str(row.get("run_utc", "")),
                     "exit_price": exit_price, "reason": decision.exit_reason or "manual",
                     "pnl_usd": usd, "pnl_pct": pct, "hours": hours, "source": "bot19",
                     "driver": driver, "catalyst_utc": catalyst, "priced": entry_priced}
            if rolled:
                trade["entry_price"], trade["roll_gap"] = entry_logged, round(rolled, 4)
            trades.append(trade)
            rolled, leave_at = 0.0, None
        if price is not None:
            last_price = price
    if info is not None:
        info["open"] = {"driver": driver, "catalyst_utc": catalyst, "leave_at": leave_at.isoformat() if leave_at else "",
                        "priced": entry_priced} if position.is_open else None
        if position.is_open and rolled:
            info["open_roll"] = {"entry_price": entry_logged, "roll_gap": round(rolled, 4)}
    return trades, position, skipped


def balance_of(trades: Sequence[dict]) -> float:
    from scripts import leaderboard
    return leaderboard.compound(list(trades))


def run_config(rows: Sequence[dict], cfg: dict) -> dict:
    trades, position, _ = replay(list(rows), cfg)
    balance = balance_of(trades)
    now_bal = balance
    if position.is_open and rows:
        from scripts import leaderboard
        last = leaderboard.last_price(list(rows))
        if last is not None and position.entry_price:
            _, pct = rules.trade_pnl(position.side, position.entry_price, last, parse_utc(position.entry_utc or ""),
                                     parse_utc(str(rows[-1]["run_utc"])))
            now_bal = balance * (1 + pct / 100.0)
    return {"cfg": cfg, "trades": trades, "position": position, "balance": balance, "balance_now": now_bal,
            "wins": sum(1 for t in trades if t["pnl_usd"] > 0)}


def select(first_half: Sequence[dict]) -> Tuple[dict, List[dict], str]:
    """The registered selection rule, fixed before the second half was computed: among every (bar, after, urgency,
    stand) with at least MIN_TRADES_TO_CHOOSE closed trades on the first half, the highest first half ending
    balance (open position marked at the last price); ties go to the higher bar, then the higher urgency, then the
    stricter stand aside rule (zero over clip1 over off), then the larger margin after the catalyst. When none has
    that many trades, DEFAULT. Returns (config, the table, why)."""
    table = [run_config(first_half, c) for c in candidates()]
    ok = [t for t in table if len(t["trades"]) >= MIN_TRADES_TO_CHOOSE]
    if not ok:
        return dict(DEFAULT), table, "no configuration had %d or more first half trades, so the default is used" % MIN_TRADES_TO_CHOOSE
    best = max(ok, key=lambda t: (round(t["balance_now"], 6), t["cfg"]["bar"], t["cfg"]["urgency"], STAND_RANK[t["cfg"]["stand"]], t["cfg"]["after"]))
    return dict(best["cfg"]), table, ("the highest first half ending balance among the %d of %d configurations with %d or more trades"
                                      % (len(ok), len(table), MIN_TRADES_TO_CHOOSE))
