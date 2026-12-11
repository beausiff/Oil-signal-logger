"""Input 6: the surprise measure, "room to run" versus "already priced".

For each scored hour: how strong was the news (score times a confidence weight, in units of its own
trailing spread) compared with how far Brent had ALREADY moved over the prior 1h, 4h and 24h (in
units of its own trailing hourly volatility scaled by sqrt(hours)). Both sides are scaled using only
earlier rows, so nothing about the future leaks in, and no model is called: it is arithmetic on the
scores and prices already committed.

    news_z      = score * confidence_weight / trailing std of that product
    move_z[h]   = prior h hour Brent move % / (trailing std of 1h moves * sqrt(h))
    room[h]     = news_z - move_z[h]          > 0: the news is more bullish than the price has moved
    priced[h]   = sign(news) * move_z[h]      > 0: price already moved the way the news points
    label       = "room" when sign(news)*room[h=4] >= 0.75, "priced" when <= -0.75, else "balanced"

A positive score is bullish for Brent in this repo (escalation), a negative one bearish.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Dict, List, Optional, Sequence

from . import stats
from .brent import BrentSeries
from .common import parse_utc, to_float

CONF_W = {"low": 0.5, "medium": 0.75, "high": 1.0}
HORIZONS = (1, 4, 24)
MIN_HISTORY = 24
LABEL_Z = 0.75


def news_value(row: dict) -> Optional[float]:
    s = to_float(row.get("score"))
    if s is None:
        return None
    return s * CONF_W.get(str(row.get("confidence", "")).strip().lower(), 0.5)


def surprise_table(rows: Sequence[dict], brent: BrentSeries) -> List[dict]:
    """One dict per row (time ordered). Fields None while there is not yet enough history to scale."""
    ordered = sorted((r for r in rows if parse_utc(r.get("run_utc"))), key=lambda r: parse_utc(r["run_utc"]))
    news_hist: List[float] = []
    ret1_hist: List[float] = []
    out: List[dict] = []
    for r in ordered:
        t = parse_utc(r["run_utc"])
        nv = news_value(r)
        rec: Dict[str, object] = {"run_utc": t, "news": nv, "headlines": to_float(r.get("new_headline_count"))}
        sd_news = stats.stdev(news_hist) if len(news_hist) >= MIN_HISTORY else None
        sd_ret = stats.stdev(ret1_hist) if len(ret1_hist) >= MIN_HISTORY else None
        news_z = (nv / sd_news) if (nv is not None and sd_news) else None
        rec["news_z"] = news_z
        for h in HORIZONS:
            m = brent.prior(t, h)
            mz = (m / (sd_ret * math.sqrt(h))) if (m is not None and sd_ret) else None
            rec[f"move_{h}h_pct"] = m
            rec[f"move_z_{h}h"] = mz
            rec[f"room_{h}h"] = (news_z - mz) if (news_z is not None and mz is not None) else None
            rec[f"priced_{h}h"] = (math.copysign(1.0, nv) * mz) if (nv and mz is not None) else None
        room4 = rec["room_4h"]
        if room4 is None or not nv:
            rec["label"] = ""
        else:
            signed = math.copysign(1.0, nv) * room4
            rec["label"] = "room" if signed >= LABEL_Z else ("priced" if signed <= -LABEL_Z else "balanced")
        out.append(rec)
        if nv is not None:
            news_hist.append(nv)
        m1 = brent.prior(t, 1)
        if m1 is not None:
            ret1_hist.append(m1)
    return out


def latest(rows: Sequence[dict], brent: BrentSeries, now: datetime) -> Optional[dict]:
    """The surprise record of the newest row at or before `now` (for snapshot())."""
    usable = [r for r in rows if (parse_utc(r.get("run_utc")) or now) <= now]
    if not usable:
        return None
    tab = surprise_table(usable, brent)
    return tab[-1] if tab else None
