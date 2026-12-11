"""Bot 17 "Anticipation": the trading rules, by replay over the logged rows. Paper only.

The rules are deliberately few and are the locked rules where they can be:

  entry   |score_b17| >= BAR and confidence medium or high, flat, market open, no new entry on
          Friday afternoon (src.rules.decide, the same function every bot uses)
  exit    the catalyst time plus AFTER_HOURS (the forecast names the driving event and its time),
          or, when no future catalyst time is given, the forecast's own horizon (24 hours by default);
          never longer than MAX_HOLD_HOURS
          the 3% trailing stop, the Friday close and the late weekend close of the locked rules
  no reversal exit: a later forecast does not close a trade, the clock and the stop do
  costs   src.rules.trade_pnl (night spread, financing), the contract roll layer (a roll gap is
          neither profit nor loss), whole balance staked on each trade, as every bot

BAR was chosen on the first half of the banked month only (2 to 16 Nov) and is reported out of
sample on the second half; see backtest/bot17_30d_report.txt. AFTER_HOURS was fixed before any
result was seen. One month proves nothing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import List, Optional

from src import config, events, rules
from src.outcomes import parse_utc, to_float
from src.rules import FLAT, Position
from scripts.replay import roll_rebase

BAR = 2                     # chosen on the first half of the banked month only (2 to 16 Nov), see backtest/bot17_30d_report.txt
AFTER_HOURS = 2.0           # fixed in advance: leave this long after the catalyst
DEFAULT_HORIZON_HOURS = 24.0
MAX_HOLD_HOURS = 72.0

SCORE, CONF, TIMING, HORIZON, DRIVER = "score_b17", "confidence_b17", "expected_timing_b17", "horizon_b17", "driver_event_b17"


def exit_time(now_utc, catalyst_text: str, horizon_text, after_hours: float):
    """(when to leave, "catalyst" or "horizon"). The catalyst counts only if it is still ahead."""
    catalyst = events.parse_time(catalyst_text)
    cap = now_utc + timedelta(hours=MAX_HOLD_HOURS)
    if catalyst is not None and catalyst > now_utc:
        return min(catalyst + timedelta(hours=after_hours), cap), "catalyst"
    horizon = to_float(horizon_text)
    hours = horizon if horizon and horizon > 0 else DEFAULT_HORIZON_HOURS
    return min(now_utc + timedelta(hours=hours), cap), "horizon"


def replay(rows: List[dict], bar: Optional[int] = None, after_hours: Optional[float] = None,
           info: Optional[dict] = None):
    """(closed trades, open position, skipped_no_price). Rows must already carry the roll layer
    (leaderboard.race_rows does that) and be in time order. config is restored on exit."""
    bar = BAR if bar is None else bar
    after = AFTER_HOURS if after_hours is None else after_hours
    saved = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE)
    config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE = bar, -bar
    try:
        return _loop(rows, after, info)
    finally:
        config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE = saved


def _loop(rows: List[dict], after: float, info: Optional[dict]):
    position = FLAT
    last_price = None
    trades: List[dict] = []
    skipped = 0
    entry_logged, rolled = None, 0.0
    leave_at, leave_kind, driver, catalyst = None, "", "", ""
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
        # The locked decision function, with no score once a position is open: no reversal exit.
        decision = rules.decide(score=score if not before.is_open else None, confidence=confidence,
                                position=position, now_chicago=local, price=price)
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
            leave_at, leave_kind = exit_time(now_utc, str(row.get(TIMING, "") or ""), row.get(HORIZON), after)
            driver, catalyst = str(row.get(DRIVER, "") or ""), str(row.get(TIMING, "") or "")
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
                     "pnl_usd": usd, "pnl_pct": pct, "hours": hours, "source": "bot17",
                     "driver": driver, "catalyst_utc": catalyst}
            if rolled:
                trade["entry_price"], trade["roll_gap"] = entry_logged, round(rolled, 4)
            trades.append(trade)
            rolled, leave_at = 0.0, None
        if price is not None:
            last_price = price
    if info is not None:
        info["open"] = {"driver": driver, "catalyst_utc": catalyst, "leave_at": leave_at.isoformat() if leave_at else ""} \
            if position.is_open else None
        if position.is_open and rolled:
            info["open_roll"] = {"entry_price": entry_logged, "roll_gap": round(rolled, 4)}
    return trades, position, skipped
