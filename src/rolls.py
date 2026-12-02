"""Contract roll adjustment for the Brent price feed.

The vendor serves a continuous "front month" price. When the front ICE Brent
contract expires, the feed moves to the next month, which can trade several
dollars away. The jump is not a market move: a trader who rolled the position
would have neither made nor lost it. This module finds such rolls, keeps them in
an audit table (data/contract_rolls.csv) and applies them as a layer on top of
the logged prices. Raw logged prices are never edited.

The fingerprint seen on 2026-11-30 (see backtest/roll_fault_report.txt): on the
expiry day the feed flip flops between two price levels. One is the expired
contract frozen at its last print (95.62, re-served to the cent), the other is
the live next month contract (about 4.8 lower). After a few hours only the new
level remains. A real crash has no such frozen old level that comes back.

Detection rule (all of these must hold):
  1. The quote is inside the roll window: from one hour before the ICE Brent
     expiry (last business day of the month, 19:30 London time) to three days
     after the expiry date.
  2. A step between consecutive quotes of at least STEP_PCT.
  3. A later quote returns to within RETURN_TOL dollars of the old level (the
     expired contract re-served), and after that a quote is at the new level
     again (both levels recur, so it is a flip flop and not one bad tick).
A step with no flip flop is NOT classed as a roll, however close to expiry.

Pure functions, no network, except live_adjust which can take a fetcher.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .outcomes import parse_utc, to_float

TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / "contract_rolls.csv"
TABLE_COLUMNS = ["expiry_date", "roll_time_utc", "old_price", "new_price", "gap",
                 "stale_until_utc", "applied", "how_determined"]

# A step must be at least this many percent between consecutive quotes. Chosen
# from the logged hourly moves: over the 169 hourly spaced open market moves the
# 99th percentile is 1.1 percent after taking out the roll day, and the largest
# clean move is 1.8 percent. 2.5 is a safe margin above that and below every
# gap seen at a month end (3.5 to 5.4 percent).
STEP_PCT = 2.5
# The expired contract is re-served at its last print. 25 cents covers the old
# contract's last ticks (95.62 to 95.82 on 2026-11-30) and is far tighter than
# any step.
RETURN_TOL = 0.25
# The window around an expiry in which a roll can be recognised.
WINDOW_AFTER_DAYS = 3
# Live use only: how long after the step a quote at the old level counts as the
# expired contract. The committed table carries its own stale_until_utc.
STALE_HOURS = 6.0
# Slack added after the last logged re-serve of the old level when the table is built.
STALE_MARGIN_MINUTES = 30
# Two quotes further apart than this are not "consecutive": a jump across a data
# gap (a vendor hole, a dropped run) is a move over time, not a step.
MAX_STEP_GAP_HOURS = 6.0
# Hours after a step in which the old level must come back for it to be a flip flop.
FLIP_HOURS = 6.0


# ---------------------------------------------------------------- calendar --

def last_business_day(year: int, month: int) -> date:
    """Last weekday of the month. ICE Brent for delivery month M ceases trading on
    the last business day of month M-2, so every month end is one expiry.
    (UK bank holidays are not modelled: none falls on the last weekday of a month
    in the race window.)"""
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    day = nxt - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


LONDON = ZoneInfo("Europe/London")
EXPIRY_LONDON_HOUR, EXPIRY_LONDON_MINUTE = 19, 30
# The window opens this long before the expiry time. The vendor already serves
# some next month prints before the old contract stops (seen from 18:50 UTC on
# 2026-11-30), and nothing before this can be a roll.
WINDOW_LEAD_HOURS = 1.0


def expiry_cutoff(expiry: date) -> datetime:
    """When ICE stops trading the expiring contract, in UTC (19:30 London)."""
    local = datetime(expiry.year, expiry.month, expiry.day, EXPIRY_LONDON_HOUR, EXPIRY_LONDON_MINUTE,
                     tzinfo=LONDON)
    return local.astimezone(timezone.utc)


def expiry_window(expiry: date) -> Tuple[datetime, datetime]:
    start = expiry_cutoff(expiry) - timedelta(hours=WINDOW_LEAD_HOURS)
    day = datetime(expiry.year, expiry.month, expiry.day, tzinfo=timezone.utc)
    return start, day + timedelta(days=1 + WINDOW_AFTER_DAYS)


def expiry_for(when: datetime) -> Optional[date]:
    """The expiry whose roll window contains this time, else None."""
    when = when.astimezone(timezone.utc)
    for back in (0, 1):
        year, month = when.year, when.month - back
        if month < 1:
            year, month = year - 1, 12
        expiry = last_business_day(year, month)
        start, end = expiry_window(expiry)
        if start <= when < end:
            return expiry
    return None


# ----------------------------------------------------------------- quotes --

Quote = Tuple[datetime, float]


def quote_time(row: dict) -> Optional[datetime]:
    """When the row's price was true: the quote's own time, else the run time."""
    return parse_utc(row.get("price_time_utc", "")) or parse_utc(row.get("run_utc", ""))


def quotes_from_rows(rows: Sequence[dict]) -> List[Quote]:
    """Fresh quotes, oldest first. A row repeating an earlier quote time (the
    same quote logged twice) adds nothing."""
    seen = set()
    out: List[Quote] = []
    for row in rows:
        price = to_float(row.get("brent_price_raw", row.get("brent_price")))
        when = quote_time(row)
        if price is None or when is None or when in seen:
            continue
        seen.add(when)
        out.append((when, price))
    out.sort(key=lambda q: q[0])
    return out


# --------------------------------------------------------------- detection --

@dataclass
class Scan:
    status: str = "none"            # none | step | confirmed
    t0: Optional[datetime] = None   # first quote at the new level
    old: Optional[float] = None     # last quote at the old level before the step
    new: Optional[float] = None     # that first new level quote
    confirmed_at: Optional[datetime] = None
    last_old: Optional[datetime] = None   # latest quote seen at the old level
    last_kind: str = ""             # kind of the newest quote: pre | old | new | other
    old_reprints: int = 0

    @property
    def gap(self) -> Optional[float]:
        return None if self.old is None or self.new is None else round(self.old - self.new, 4)


def scan(quotes: Sequence[Quote], step_pct: float = STEP_PCT, tol: float = RETURN_TOL,
         flip_hours: float = FLIP_HOURS, max_gap_hours: float = MAX_STEP_GAP_HOURS) -> Scan:
    """Run the detection rule over time ordered quotes of ONE roll window. The
    first quote is the last one before the step. Order matters: a quote is only
    compared with what came before it."""
    out = Scan()
    if not quotes:
        return out
    old = quotes[0][1]
    prev_when = quotes[0][0]
    out.last_kind = "pre"
    seen_old_after = False
    for when, price in quotes[1:]:
        gap_h = (when - prev_when).total_seconds() / 3600.0
        prev_when = when
        if out.t0 is None:
            if abs(price / old - 1.0) * 100.0 >= step_pct and gap_h <= max_gap_hours:
                out.t0, out.new, out.old, out.status, out.last_kind = when, price, old, "step", "new"
            else:
                old = price
                out.last_kind = "pre"
            continue
        if when - out.t0 > timedelta(hours=flip_hours):
            # Too late to be part of the flip flop. A real rally back toward the
            # old level a day later must not look like the expired contract.
            out.last_kind = "other"
            continue
        if abs(price - old) <= tol:
            old = price               # the old contract's own last ticks
            seen_old_after = True
            out.old_reprints += 1
            out.last_old = when
            out.last_kind = "old"
        elif abs(price / old - 1.0) * 100.0 >= step_pct:
            out.last_kind = "new"
            if seen_old_after and out.status != "confirmed":
                out.status, out.confirmed_at = "confirmed", when
        else:
            out.last_kind = "other"
    return out


@dataclass(frozen=True)
class Roll:
    expiry_date: str
    t0: datetime
    old_price: float
    new_price: float
    gap: float
    stale_until: datetime
    how: str = ""
    applied: bool = True


def find_rolls(rows: Sequence[dict]) -> Tuple[List[Roll], List[dict]]:
    """(confirmed rolls, suspected steps that were NOT confirmed) over logged rows.

    A suspected step is a qualifying step inside a roll window with no flip flop.
    It is reported for the audit trail and never applied."""
    quotes = quotes_from_rows(rows)
    if len(quotes) < 2:
        return [], []
    first, last = quotes[0][0], quotes[-1][0]
    expiries = set()
    day = first.date() - timedelta(days=40)
    while day <= last.date() + timedelta(days=40):
        expiries.add(last_business_day(day.year, day.month))
        day += timedelta(days=28)
    rolls: List[Roll] = []
    suspects: List[dict] = []
    for expiry in sorted(expiries):
        start, end = expiry_window(expiry)
        inside = [q for q in quotes if start <= q[0] < end]
        before = [q for q in quotes if q[0] < start]
        if not inside:
            continue
        seq = ([before[-1]] if before else []) + inside
        res = scan(seq)
        if res.status == "confirmed":
            rolls.append(Roll(
                expiry_date=expiry.isoformat(), t0=res.t0, old_price=res.old, new_price=res.new,
                gap=res.gap, stale_until=(res.last_old or res.t0) + timedelta(minutes=STALE_MARGIN_MINUTES),
                how="flip flop: old level re-served %d times after the step, new level returned; "
                    "step %.1f%% in the expiry window" % (res.old_reprints, abs(res.new / res.old - 1) * 100)))
        elif res.status == "step":
            suspects.append({"expiry_date": expiry.isoformat(), "t0": res.t0, "old": res.old,
                             "new": res.new, "gap": res.gap})
    return rolls, suspects


# ------------------------------------------------------------------ table --

def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat()


def write_table(path: Path, rolls: Sequence[Roll], suspects: Sequence[dict] = ()) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(TABLE_COLUMNS)
        rows = [(r.t0, [r.expiry_date, _iso(r.t0), r.old_price, r.new_price, r.gap,
                        _iso(r.stale_until), "yes", r.how]) for r in rolls]
        for s in suspects:
            rows.append((s["t0"], [s["expiry_date"], _iso(s["t0"]), s["old"], s["new"], s["gap"], "",
                                   "no", "suspected, NOT applied: step of the right size at expiry but "
                                         "no flip flop, so it cannot be told from a real move"]))
        for _, row in sorted(rows, key=lambda x: x[0]):
            writer.writerow(row)


def load_table(path: Optional[Path] = None, include_unapplied: bool = False) -> List[Roll]:
    """The applied rolls, oldest first. Any problem reading it returns []: a roll
    layer that cannot load simply leaves prices as logged."""
    try:
        with open(path or TABLE_PATH, newline="", encoding="utf-8") as handle:
            raw = list(csv.DictReader(handle))
    except OSError:
        return []
    out: List[Roll] = []
    for row in raw:
        try:
            applied = str(row.get("applied", "")).strip().lower() == "yes"
            if not applied and not include_unapplied:
                continue
            t0 = parse_utc(row["roll_time_utc"])
            stale = parse_utc(row.get("stale_until_utc", "")) or t0
            out.append(Roll(expiry_date=row["expiry_date"], t0=t0, old_price=float(row["old_price"]),
                            new_price=float(row["new_price"]), gap=float(row["gap"]),
                            stale_until=stale, how=row.get("how_determined", ""), applied=applied))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda r: r.t0)
    return out


_CACHE: Dict[str, object] = {}


def table() -> List[Roll]:
    if "rolls" not in _CACHE:
        _CACHE["rolls"] = load_table()
    return _CACHE["rolls"]  # type: ignore[return-value]


# ------------------------------------------------------------- adjustment --

def clean_quote(price: float, when: datetime, rolls: Sequence[Roll]) -> float:
    """The quote on the contract basis in force when it was taken. A re-serve of
    the expired contract shortly after a roll is moved onto the new contract;
    every other quote is returned as it is."""
    current: Optional[Roll] = None
    for roll in rolls:
        if when >= roll.t0:
            current = roll
    if current is not None and when <= current.stale_until and abs(price - current.old_price) <= RETURN_TOL:
        return round(price - current.gap, 4)
    return price


def gap_between(start: datetime, end: datetime, rolls: Optional[Sequence[Roll]] = None) -> float:
    """Sum of the gaps of the rolls that happened after `start` and up to `end`:
    how much lower a price at `end` sits than the same market level at `start`
    purely because of contract switches."""
    rolls = table() if rolls is None else rolls
    return round(sum(r.gap for r in rolls if start < r.t0 <= end), 4)


HOURS = (1, 4, 24, 72)


def _num(value: float) -> str:
    return repr(round(value, 4))


def adjust_rows(rows: List[dict], rolls: Optional[Sequence[Roll]] = None) -> List[dict]:
    """The roll layer over logged rows (the rows list is not modified).

    A row whose price needs a change becomes a copy with
      brent_price      a stale re-serve of the expired contract moved onto the new
                       contract (by the roll gap); every other price as logged
      brent_price_raw  the price as logged
      roll_gap         on the first row at or after a roll: the gap. A replay moves
                       an open position's entry and best price down by it, so the
                       roll is neither profit nor loss and cannot trigger a stop
      roll_adjusted    "yes"
    A forward price (price_1h and so on) is cleaned the same way. For a row whose
    horizon spans a roll the forward price is put on the row's own contract basis
    (plus the gap) and the move recomputed. Rows no roll touches are the same
    objects. A bad row is left as logged. Fail soft."""
    rolls = table() if rolls is None else rolls
    if not rolls:
        return rows
    marked = set()
    out: List[dict] = []
    for row in rows:
        try:
            out.append(_adjust_row(row, rolls, marked))
        except Exception:  # noqa: BLE001
            out.append(row)
    return out


def _adjust_row(row: dict, rolls: Sequence[Roll], marked: set) -> dict:
    price = to_float(row.get("brent_price"))
    when = quote_time(row)
    run_at = parse_utc(row.get("run_utc", ""))
    if when is None:
        return row
    changes: Dict[str, object] = {}
    if price is not None:
        cleaned = clean_quote(price, when, rolls)
        if cleaned != price:
            changes.update(brent_price=_num(cleaned), brent_price_raw=row.get("brent_price", ""))
        else:
            cleaned = price
        # The roll event: the first row whose quote is at or after the roll.
        for roll in rolls:
            if roll.expiry_date not in marked and when >= roll.t0:
                marked.add(roll.expiry_date)
                changes["roll_gap"] = _num(roll.gap)
    else:
        cleaned = None
    if run_at is not None:
        for hours in HOURS:
            fwd = to_float(row.get("price_%dh" % hours))
            if fwd is None:
                continue
            target = run_at + timedelta(hours=hours)
            f_clean = clean_quote(fwd, target, rolls)
            shift = gap_between(when, target, rolls)
            if shift:
                f_clean = f_clean + shift
                if cleaned:
                    changes["move_%dh_pct" % hours] = _num((f_clean / cleaned - 1.0) * 100.0)
            if f_clean != fwd:
                changes["price_%dh" % hours] = _num(f_clean)
    if not changes:
        return row
    changes["roll_adjusted"] = "yes"
    return dict(row, **changes)


def spans_roll(row: dict, hours: int, rolls: Optional[Sequence[Roll]] = None) -> bool:
    """Does this row's forward horizon cross a roll?"""
    when, run_at = quote_time(row), parse_utc(row.get("run_utc", ""))
    if when is None or run_at is None:
        return False
    return gap_between(when, run_at + timedelta(hours=hours), rolls) != 0


def shift_position(position, gap: float):
    """A position's price levels moved down by a roll gap. Entry and best move
    together, so the trailing stop distance and the profit are unchanged by the roll."""
    from dataclasses import replace
    return replace(
        position,
        entry_price=None if position.entry_price is None else round(position.entry_price - gap, 4),
        best_price=None if position.best_price is None else round(position.best_price - gap, 4),
    )


# ------------------------------------------------------------------- live --

@dataclass
class LiveAdjust:
    price: Optional[float]            # the price the rules should see
    roll: Optional[Roll] = None       # a confirmed roll in force, if any
    pending: bool = False             # an unconfirmed step: do not act on this price
    note: str = ""


def live_adjust(recent_rows: Sequence[dict], price: Optional[float], when: datetime,
                fetch_range: Optional[Callable[[datetime, datetime], Sequence[Quote]]] = None) -> LiveAdjust:
    """The live hourly path. recent_rows are raw logged rows, price is this run's
    raw quote taken at `when`. Never raises: any problem returns the price as is.

    Outside a roll window, or with no qualifying step, the price is returned
    untouched and nothing else happens. Inside a window, a step of STEP_PCT or
    more is checked for the flip flop. If the minute level range is available
    (fetch_range) it is read once to look for the old level re-served, because
    hourly rows can miss it."""
    try:
        if price is None or expiry_for(when) is None:
            return LiveAdjust(price)
        expiry = expiry_for(when)
        start, end = expiry_window(expiry)
        quotes = [q for q in quotes_from_rows(recent_rows) if q[0] < when]
        before = [q for q in quotes if q[0] < start]
        inside = [q for q in quotes if start <= q[0]]
        seq = ([before[-1]] if before else []) + inside + [(when, price)]
        res = scan(seq)
        if res.status == "none" and (len(seq) < 2 or abs(price / seq[-2][1] - 1) * 100 < STEP_PCT):
            return LiveAdjust(price)
        if res.status != "confirmed" and fetch_range is not None:
            dense = list(fetch_range(max(start, when - timedelta(hours=8)), when))
            if dense:
                merged = sorted({q[0]: q for q in seq + dense}.values(), key=lambda q: q[0])
                res = scan(merged)
        if res.status == "confirmed":
            roll = Roll(expiry_date=expiry.isoformat(), t0=res.t0, old_price=res.old, new_price=res.new,
                        gap=res.gap, stale_until=res.t0 + timedelta(hours=STALE_HOURS), how="live flip flop",
                        applied=True)
            return LiveAdjust(clean_quote(price, when, [roll]), roll=roll, note="roll_confirmed_gap=%.2f" % roll.gap)
        if res.status == "step" and ((res.last_kind == "new" and res.t0 == when) or res.last_kind == "old"):
            # The step itself, or the old level coming back after it, with no
            # confirmation yet: the price is ambiguous, so it is not acted on.
            # A step that is still there on the next run is treated as real.
            return LiveAdjust(None, pending=True, note="roll_step_unconfirmed_price_not_acted_on")
        return LiveAdjust(price)
    except Exception as exc:  # noqa: BLE001
        return LiveAdjust(price, note="roll_check_failed:%s" % type(exc).__name__)
