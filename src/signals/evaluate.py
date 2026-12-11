"""The leading indicator test. Everything here is point in time: a feature at grid time t uses only
values that were known at t (each series carries the time it became known), and the outcome is the roll
adjusted Brent move AFTER t.

Layout
  Grid      the hourly run times of the banked month (backtest/feedb_30d_rows.csv, 2026-11-02 to 2026-12-01)
  AsOf      a series of (known_at, value) with "latest known at t" and "change over the last h hours"
  features  one function per input returning {feature name: [value per grid time]}
  run_tests rank correlation with the next 4h and 24h move, circular shift p, and the partial version that
            controls for the banked feed B score and the Brent move of the prior 4h (does it add anything
            beyond the scores and momentum?)
"""

from __future__ import annotations

import bisect
import math
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import internals, selfgrade, stats, surprise
from .brent import BrentSeries
from .common import parse_utc, to_float

HORIZONS = (4, 24)


class AsOf:
    """(known_at, value) pairs. `at(t)` is the newest value known at or before t, or None if older than max_age."""

    def __init__(self, items: Iterable[Tuple[datetime, float]]):
        self.items = sorted(items)
        self.times = [t for t, _ in self.items]

    def at(self, t: datetime, max_age_hours: Optional[float] = None) -> Optional[float]:
        i = bisect.bisect_right(self.times, t)
        if i == 0:
            return None
        when, v = self.items[i - 1]
        if max_age_hours is not None and (t - when).total_seconds() > max_age_hours * 3600:
            return None
        return v

    def change(self, t: datetime, hours: float, kind: str = "diff", max_age_hours: Optional[float] = None) -> Optional[float]:
        a, b = self.at(t - timedelta(hours=hours), max_age_hours), self.at(t, max_age_hours)
        if a is None or b is None:
            return None
        if kind == "log":
            return math.log(b / a) * 100.0 if a > 0 and b > 0 else None
        if kind == "pp":
            return (b - a) * 100.0
        return b - a

    def last_two(self, t: datetime) -> Optional[Tuple[float, float]]:
        i = bisect.bisect_right(self.times, t)
        return (self.items[i - 2][1], self.items[i - 1][1]) if i >= 2 else None


class Grid:
    def __init__(self, rows: Sequence[dict], brent: BrentSeries):
        self.rows = sorted((r for r in rows if parse_utc(r.get("run_utc"))), key=lambda r: parse_utc(r["run_utc"]))
        self.times = [parse_utc(r["run_utc"]) for r in self.rows]
        self.brent = brent
        self.y = {h: [brent.forward(t, h) for t in self.times] for h in HORIZONS}
        self.prior4 = [brent.prior(t, 4) for t in self.times]
        self.prior24 = [brent.prior(t, 24) for t in self.times]
        self.score_b = [to_float(r.get("score")) for r in self.rows]

    def __len__(self):
        return len(self.times)

    def map(self, fn: Callable[[datetime], Optional[float]]) -> List[Optional[float]]:
        return [fn(t) for t in self.times]


# ------------------------------------------------------------ feature sets --

THEME_SIGN = {"iran_war_end": -1, "hormuz": -1, "us_strikes_iran": +1, "oil_price": +1, "other_mideast": +1}


def pm_features(points_by_market: Dict[str, List[Tuple[datetime, float]]], meta: Dict[str, dict], grid: Grid,
                min_changes: int = 12) -> Tuple[Dict[str, List[Optional[float]]], Dict[str, str], List[str]]:
    """Per market change in probability (percentage points) over the prior 4h and 24h, plus a signed theme index
    for themes with an obvious oil direction (peace and reopening bearish, strikes and price bullish). Markets
    whose feature is non zero in fewer than `min_changes` grid hours are left out as stale."""
    feats: Dict[str, List[Optional[float]]] = {}
    notes: Dict[str, str] = {}
    skipped: List[str] = []
    theme_acc: Dict[Tuple[str, int], List[List[Optional[float]]]] = {}
    for mid, pts in points_by_market.items():
        series = AsOf(pts)
        m = meta.get(mid, {})
        for h in (4, 24):
            vals = grid.map(lambda t: series.change(t, h, "pp", max_age_hours=12))
            nz = sum(1 for v in vals if v)
            if nz < min_changes:
                skipped.append(f"{mid}:{h}h")
                continue
            name = f"pm:{m.get('src', '?')}:{mid}:d{h}h"
            feats[name] = vals
            notes[name] = f"[{m.get('theme', '?')}] {str(m.get('question', ''))[:70]}"
            sign = THEME_SIGN.get(m.get("theme", ""))
            if sign is not None:
                theme_acc.setdefault((m["theme"], h), []).append([None if v is None else sign * v for v in vals])
    for (theme, h), cols in theme_acc.items():
        agg = []
        for i in range(len(grid)):
            xs = [c[i] for c in cols if c[i] is not None]
            agg.append(sum(xs) / len(xs) if xs else None)
        name = f"pm_theme:{theme}:d{h}h"
        feats[name] = agg
        notes[name] = f"mean of {len(cols)} markets, sign {THEME_SIGN[theme]:+d} (positive = bullish oil)"
    return feats, notes, skipped


def series_change_feature(series: AsOf, grid: Grid, hours: float, kind: str = "log", max_age_hours: Optional[float] = None) -> List[Optional[float]]:
    return grid.map(lambda t: series.change(t, hours, kind, max_age_hours))


def daily_step_feature(series: AsOf, grid: Grid, kind: str = "log") -> List[Optional[float]]:
    """Change between the last two values known at t (a daily or weekly series stepping when a new value lands)."""
    out = []
    for t in grid.times:
        lt = series.last_two(t)
        if lt is None:
            out.append(None)
        elif kind == "log":
            out.append(math.log(lt[1] / lt[0]) * 100.0 if lt[0] > 0 and lt[1] > 0 else None)
        else:
            out.append(lt[1] - lt[0])
    return out


def fred_asof(rows: Sequence[dict], series: str) -> AsOf:
    items = []
    for r in rows:
        if r.get("series") == series:
            d, v = parse_utc(r["date"]), to_float(r["value"])
            if d is not None and v is not None:
                items.append((internals.fred_known_at(d), v))
    return AsOf(items)


def yahoo_asof(rows: Sequence[dict], symbol: str) -> AsOf:
    items = []
    for r in rows:
        if r.get("symbol") == symbol:
            t, v = parse_utc(r["bar_start_utc"]), to_float(r["close"])
            if t is not None and v is not None:
                items.append((internals.bar_known_at(t), v))
    return AsOf(items)


def cot_asof(rows: Sequence[dict], source: str, normalise: bool = True) -> AsOf:
    items = []
    for r in rows:
        if r.get("source") == source:
            d = parse_utc(r["report_date"])
            lo, sh, oi = to_float(r["mm_long"]), to_float(r["mm_short"]), to_float(r.get("oi"))
            if d is None or lo is None or sh is None:
                continue
            net = lo - sh
            items.append((internals.cot_known_at(d), (net / oi * 100.0) if (normalise and oi) else net))
    return AsOf(items)


def spread_asof(a: AsOf, b: AsOf, grid_hours: Sequence[datetime]) -> AsOf:
    """a minus b, sampled at the times where both have a value."""
    items = []
    for t in sorted(set(a.times) | set(b.times)):
        va, vb = a.at(t, 6), b.at(t, 6)
        if va is not None and vb is not None:
            items.append((t, va - vb))
    return AsOf(items)


# --------------------------------------------------------------- the test --

def run_one(name: str, x: List[Optional[float]], grid: Grid, horizons: Sequence[int] = HORIZONS, shifts: int = 600,
            partial_shifts: int = 250, partial: bool = True) -> List[dict]:
    out = []
    controls = [grid.score_b, grid.prior4]
    for h in horizons:
        y = grid.y[h]
        res = stats.circular_shift_test(x, y, min_shift=max(48, h * 2), max_shifts=shifts)
        hit, n_hit = stats.sign_hit_rate(x, y)
        rec = {"feature": name, "horizon": h, "n": res["n"], "rho": res["stat"], "p": res["p"], "hit": hit, "n_hit": n_hit,
               "partial_rho": None, "partial_p": None}
        if partial and res["stat"] is not None:
            pr = stats.circular_shift_test(x, y, min_shift=max(48, h * 2), max_shifts=partial_shifts, controls=controls)
            rec["partial_rho"], rec["partial_p"] = pr["stat"], pr["p"]
        out.append(rec)
    return out
