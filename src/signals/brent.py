"""Roll adjusted Brent price series from the banked month's minute prices (backtest/feedb_prices.csv).

Every return is computed on the same contract basis through src.rolls: each quote is cleaned with
rolls.clean_quote and a window that spans a roll gets rolls.gap_between added to the later price.
"""

from __future__ import annotations

import bisect
import csv
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from .. import rolls as rolls_mod
from .common import ROOT, parse_utc, to_float

PRICES_PATH = ROOT / "backtest" / "feedb_prices.csv"
STALE_MINUTES = 30        # a price older than this at the requested time is treated as missing


class BrentSeries:
    def __init__(self, points: Sequence[Tuple[datetime, float]], rolls: Optional[Sequence] = None,
                 max_age_minutes: float = STALE_MINUTES):
        self.max_age_minutes = max_age_minutes
        self.points = sorted(points)
        self.times = [t for t, _ in self.points]
        self.rolls = list(rolls_mod.table() if rolls is None else rolls)

    @classmethod
    def load(cls, path: Path = PRICES_PATH, rolls: Optional[Sequence] = None) -> "BrentSeries":
        pts = []
        try:
            with open(path, newline="", encoding="utf-8") as fh:
                for rec in csv.DictReader(fh):
                    if rec.get("kind") != "point":
                        continue
                    t, v = parse_utc(rec["ts_utc"]), to_float(rec["value"])
                    if t is not None and v is not None:
                        pts.append((t, v))
        except OSError:
            pass
        return cls(pts, rolls)

    def price_at(self, t: datetime, max_age_minutes: Optional[float] = None) -> Optional[float]:
        max_age_minutes = self.max_age_minutes if max_age_minutes is None else max_age_minutes
        i = bisect.bisect_right(self.times, t)
        if i == 0:
            return None
        when, price = self.points[i - 1]
        if (t - when).total_seconds() > max_age_minutes * 60:
            return None
        return rolls_mod.clean_quote(price, when, self.rolls)

    def move_pct(self, start: datetime, end: datetime) -> Optional[float]:
        """Percent move from start to end on one contract basis. Either end missing gives None."""
        a, b = self.price_at(start), self.price_at(end)
        if a is None or b is None or a == 0:
            return None
        b_adj = b + rolls_mod.gap_between(start, end, self.rolls)
        return (b_adj / a - 1.0) * 100.0

    def forward(self, t: datetime, hours: float) -> Optional[float]:
        return self.move_pct(t, t + timedelta(hours=hours))

    def prior(self, t: datetime, hours: float) -> Optional[float]:
        return self.move_pct(t - timedelta(hours=hours), t)

    def first(self) -> Optional[datetime]:
        return self.times[0] if self.times else None

    def last(self) -> Optional[datetime]:
        return self.times[-1] if self.times else None
