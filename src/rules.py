"""Locked trading rules and paper position bookkeeping.

Pure functions only: no network, no sheet access. Everything here is unit
tested, because these rules are the experiment.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from . import config

CHICAGO = ZoneInfo(config.MARKET_TZ)

MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, SATURDAY, SUNDAY = range(7)


def to_chicago(dt_utc: datetime) -> datetime:
    return dt_utc.astimezone(CHICAGO)


def is_market_open(now_chicago: datetime) -> bool:
    """CME crude hours: Sunday 17:00 open, Friday 16:00 close, 16:00-17:00 break."""
    day = now_chicago.weekday()
    hour = now_chicago.hour

    if day == SATURDAY:
        return False
    if day == SUNDAY:
        return hour >= config.SUNDAY_OPEN_HOUR
    if day == FRIDAY:
        return hour < config.FRIDAY_CLOSE_HOUR
    # Monday to Thursday: open except the daily maintenance break.
    return not (config.DAILY_BREAK_START_HOUR <= hour < config.DAILY_BREAK_END_HOUR)


def is_holiday_closed(now_chicago: datetime) -> bool:
    """Inside a config.MARKET_HOLIDAYS closure: from the daily break start on the
    day before (the holiday's session would open that evening) to the end of the
    holiday date. The price feed is frozen then, so nothing may be opened."""
    day = now_chicago.date()
    if day.isoformat() in config.MARKET_HOLIDAYS:
        return True
    return (now_chicago.hour >= config.DAILY_BREAK_START_HOUR
            and (day + timedelta(days=1)).isoformat() in config.MARKET_HOLIDAYS)


def entries_allowed(now_chicago: datetime) -> bool:
    """No new entries after 10:00 Chicago on Friday, or in a holiday closure."""
    if is_holiday_closed(now_chicago):
        return False
    if now_chicago.weekday() == FRIDAY and now_chicago.hour >= config.FRIDAY_NO_NEW_ENTRY_HOUR:
        return False
    return True


def is_friday_close_run(now_chicago: datetime) -> bool:
    """True from the last scheduled run before the Friday 16:00 close."""
    return (
        now_chicago.weekday() == FRIDAY
        and now_chicago.hour >= config.FRIDAY_FORCED_CLOSE_HOUR
        and now_chicago.hour < config.FRIDAY_CLOSE_HOUR
    )


def is_weekend_shutdown(now_chicago: datetime) -> bool:
    """Inside the Friday close to Sunday reopen shutdown."""
    day = now_chicago.weekday()
    if day == SATURDAY:
        return True
    if day == FRIDAY:
        return now_chicago.hour >= config.FRIDAY_CLOSE_HOUR
    if day == SUNDAY:
        return now_chicago.hour < config.SUNDAY_OPEN_HOUR
    return False


@dataclass(frozen=True)
class Position:
    side: str  # "long" | "short" | "flat"
    entry_price: Optional[float] = None
    entry_utc: Optional[str] = None
    entry_score: Optional[int] = None
    best_price: Optional[float] = None
    trade_id: Optional[str] = None
    # UTC time of the contract roll (src/rolls.py) this position's entry and best
    # price were last moved for. Stops a roll being taken off twice.
    roll_applied: Optional[str] = None

    @property
    def is_open(self) -> bool:
        return self.side in ("long", "short")


FLAT = Position(side="flat")


@dataclass(frozen=True)
class Decision:
    action: str  # buy | sell | hold | close | flat | error
    position_after: Position
    exit_reason: Optional[str] = None
    notes: str = ""


def update_best_price(position: Position, price: float) -> Position:
    """Ratchet the best price seen since entry. Never moves against the trade."""
    if not position.is_open or price is None:
        return position
    if position.best_price is None:
        return replace(position, best_price=price)
    if position.side == "long":
        return replace(position, best_price=max(position.best_price, price))
    return replace(position, best_price=min(position.best_price, price))


def trailing_stop_hit(position: Position, price: float) -> bool:
    """3% retrace from the best price since entry, checked hourly."""
    if not position.is_open or price is None or position.best_price is None:
        return False
    band = config.TRAILING_STOP_PCT / 100.0
    if position.side == "long":
        return price <= position.best_price * (1 - band)
    return price >= position.best_price * (1 + band)


def reversal_exit(position: Position, score: int) -> bool:
    if not position.is_open or score is None:
        return False
    if position.side == "long":
        return score <= config.EXIT_LONG_SCORE
    return score >= config.EXIT_SHORT_SCORE


def pnl(side: str, entry_price: float, exit_price: float) -> tuple:
    """Dollars per barrel and percent, after one round trip of spread."""
    gross = (exit_price - entry_price) if side == "long" else (entry_price - exit_price)
    net = gross - config.SPREAD_USD_PER_BBL
    pct = (net / entry_price) * 100.0 if entry_price else 0.0
    return round(net, 4), round(pct, 4)


def _is_night(when: datetime) -> bool:
    start, end = config.NIGHT_HOURS_UTC
    return when.hour >= start or when.hour < end


def rollover_nights(entry_utc: datetime, exit_utc: datetime) -> int:
    """Rollovers held through, a Friday one counting 3 for the weekend."""
    if entry_utc is None or exit_utc is None or exit_utc <= entry_utc:
        return 0
    nights = 0
    day = entry_utc.replace(hour=config.ROLLOVER_HOUR_UTC, minute=0, second=0, microsecond=0)
    if day <= entry_utc:
        day += timedelta(days=1)
    while day <= exit_utc:
        if day.weekday() < 5:
            nights += 3 if day.weekday() == FRIDAY else 1
        day += timedelta(days=1)
    return nights


def trade_pnl(side: str, entry_price: float, exit_price: float,
              entry_utc: Optional[datetime], exit_utc: Optional[datetime]) -> tuple:
    """Dollars per barrel and percent after spread (wider in thin hours) and
    overnight financing. Without times it is exactly pnl()."""
    if entry_utc is None or exit_utc is None:
        return pnl(side, entry_price, exit_price)
    gross = (exit_price - entry_price) if side == "long" else (entry_price - exit_price)
    half = config.SPREAD_USD_PER_BBL / 2.0
    spread = sum(half * (config.NIGHT_SPREAD_MULT if _is_night(t) else 1.0) for t in (entry_utc, exit_utc))
    financing = entry_price * config.FINANCING_PCT_PER_NIGHT / 100.0 * rollover_nights(entry_utc, exit_utc)
    net = gross - spread - financing
    pct = (net / entry_price) * 100.0 if entry_price else 0.0
    return round(net, 4), round(pct, 4)


def decide(
    *,
    score: Optional[int],
    confidence: Optional[str],
    position: Position,
    now_chicago: datetime,
    price: Optional[float],
) -> Decision:
    """Apply the locked rules in priority order and return the resulting action."""
    market_open = is_market_open(now_chicago)

    if not market_open:
        if position.is_open and is_weekend_shutdown(now_chicago):
            # The Friday rule is "flat over the weekend". If the run that was
            # meant to close it never fired, close at the first opportunity
            # rather than carry the position through a weekend the test was
            # explicitly designed to sit out.
            return Decision(
                action="close",
                position_after=FLAT,
                exit_reason="friday",
                notes="friday_close_missed_closing_late",
            )
        note = "market_closed"
        if position.is_open:
            note = "market_closed_position_carried"
        return Decision(action="flat", position_after=position, notes=note)

    position = update_best_price(position, price)

    # 1. Friday forced close beats everything else.
    if position.is_open and is_friday_close_run(now_chicago):
        return Decision(
            action="close",
            position_after=FLAT,
            exit_reason="friday",
            notes="friday_forced_close",
        )

    # 2. Trailing stop, checked on price.
    if position.is_open and trailing_stop_hit(position, price):
        return Decision(
            action="close",
            position_after=FLAT,
            exit_reason="stop",
            notes="trailing_stop_%.1fpct" % config.TRAILING_STOP_PCT,
        )

    # 3. Reversal exit, checked on score.
    if position.is_open and reversal_exit(position, score):
        return Decision(
            action="close",
            position_after=FLAT,
            exit_reason="reversal",
            notes="reversal_score_%s" % score,
        )

    if position.is_open:
        return Decision(action="hold", position_after=position, notes="position_held")

    # 4. Entries. One position at a time, so we only get here when flat.
    if score is None or confidence not in config.ENTRY_CONFIDENCES:
        return Decision(action="flat", position_after=FLAT, notes="no_entry_signal")

    if price is None:
        return Decision(action="flat", position_after=FLAT, notes="no_price_no_entry")

    wants_long = score >= config.ENTRY_LONG_SCORE
    wants_short = score <= config.ENTRY_SHORT_SCORE

    if not (wants_long or wants_short):
        return Decision(action="flat", position_after=FLAT, notes="below_entry_threshold")

    if not entries_allowed(now_chicago):
        note = "holiday_no_new_entries" if is_holiday_closed(now_chicago) else "friday_no_new_entries"
        return Decision(action="flat", position_after=FLAT, notes=note)

    side = "long" if wants_long else "short"
    opened = Position(
        side=side,
        entry_price=price,
        entry_score=score,
        best_price=price,
    )
    return Decision(
        action="buy" if side == "long" else "sell",
        position_after=opened,
        notes="entry_score_%s_conf_%s" % (score, confidence),
    )
