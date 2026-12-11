"""The multi day story trend for Bot 17: a compact summary of the last few days.

Pure, no network, no model. Built from rows already logged (price, the scorer's score and its
key headlines), only rows logged before the run time, so it cannot see ahead.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

from .outcomes import parse_utc, to_float

DAYS = 7
HEADLINE_CHARS = 95


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    return (b / a - 1.0) * 100.0 if a and b else None


def _price_at_or_before(points: Sequence[tuple], when: datetime) -> Optional[float]:
    found = None
    for t, p in points:
        if t <= when:
            found = p
        else:
            break
    return found


def _fmt_pct(v: Optional[float]) -> str:
    return "n/a" if v is None else "%+.1f%%" % v


def _fmt_score(v: Optional[float]) -> str:
    return "n/a" if v is None else "%+.1f" % v


def summarise(rows: Sequence[dict], now: datetime, days: int = DAYS) -> str:
    """The trend text. `rows` are logged signal rows (any order); only rows before `now` count.
    Scores are scorer A's `score` column, which every row has, live and in the backtest."""
    pts, scored = [], []
    for r in rows:
        when = parse_utc(str(r.get("run_utc", "")))
        if when is None or when >= now:
            continue
        price = to_float(r.get("brent_price"))
        if price is not None:
            pts.append((when, price))
        score = to_float(r.get("score"))
        if score is not None:
            scored.append((when, score, str(r.get("key_headlines", "") or "")))
    pts.sort()
    scored.sort(key=lambda x: x[0])
    if not pts:
        return "(no logged prices yet, no trend)"
    last_t, last_p = pts[-1]

    lines = []
    deltas = []
    for label, hours in (("24h", 24), ("3d", 72), ("7d", 168)):
        then = _price_at_or_before(pts, last_t - timedelta(hours=hours))
        deltas.append("%s %s" % (label, _fmt_pct(_pct(then, last_p))))
    lines.append("Brent %.2f at %s. Change: %s." % (last_p, last_t.strftime("%d %b %H:%MZ"), ", ".join(deltas)))

    def mean_score(lo_h: float, hi_h: float) -> Optional[float]:
        vals = [s for t, s, _ in scored if last_t - timedelta(hours=hi_h) <= t < last_t - timedelta(hours=lo_h) + timedelta(seconds=1)]
        return sum(vals) / len(vals) if vals else None

    recent, prior = mean_score(0, 24), mean_score(24, days * 24)
    lines.append("Mean news score (positive = escalation, negative = easing): last 24h %s, the %d days before that %s."
                 % (_fmt_score(recent), days - 1, _fmt_score(prior)))
    p3 = _pct(_price_at_or_before(pts, last_t - timedelta(hours=72)), last_p)
    if recent is not None and p3 is not None:
        if recent >= 1.5 and p3 <= -2:
            lines.append("News has leaned escalatory while the price fell over 3 days (price may already be ahead of, or against, the news).")
        elif recent <= -1.5 and p3 >= 2:
            lines.append("News has leaned easing while the price rose over 3 days.")

    by_day: Dict[str, List[tuple]] = {}
    for when, price in pts:
        if when >= last_t - timedelta(days=days):
            by_day.setdefault(when.date().isoformat(), []).append((when, price))
    score_by_day: Dict[str, List[tuple]] = {}
    for when, s, kh in scored:
        if when >= last_t - timedelta(days=days):
            score_by_day.setdefault(when.date().isoformat(), []).append((s, kh))
    prev_close = _price_at_or_before(pts, datetime.combine(
        (last_t - timedelta(days=days)).date(), datetime.min.time(), tzinfo=timezone.utc) - timedelta(seconds=1))
    lines.append("By UTC day (close, change on the day, mean score, the strongest hour's lead headline):")
    for day in sorted(by_day):
        close = by_day[day][-1][1]
        ss = score_by_day.get(day, [])
        mean = sum(s for s, _ in ss) / len(ss) if ss else None
        lead = ""
        if ss:
            top = max(ss, key=lambda x: abs(x[0]))[1].split(" | ")[0].strip()
            lead = '"%s"' % top[:HEADLINE_CHARS] if top else ""
        lines.append("  %s  %.2f  %s  mean %s  %s" % (day, close, _fmt_pct(_pct(prev_close, close)), _fmt_score(mean), lead))
        prev_close = close
    return "\n".join(lines)


def price_path(rows: Sequence[dict], now: datetime, price_now: Optional[float] = None) -> str:
    """Brent at fixed look backs (1h, 2h, 4h, 8h, 12h, 24h, 48h, 72h) and the 24h range, from
    rows logged before `now`, plus the current price when given."""
    pts = []
    for r in rows:
        when = parse_utc(str(r.get("run_utc", "")))
        price = to_float(r.get("brent_price"))
        if when is not None and when < now and price is not None:
            pts.append((when, price))
    pts.sort()
    if price_now is None and pts:
        price_now = pts[-1][1]
    if price_now is None:
        return "(no price)"
    out = ["now %.2f" % price_now]
    for h in (1, 2, 4, 8, 12, 24, 48, 72):
        p = _price_at_or_before(pts, now - timedelta(hours=h))
        out.append("%dh ago %s" % (h, "%.2f (%s)" % (p, _fmt_pct(_pct(p, price_now))) if p else "n/a"))
    day = [p for t, p in pts if t >= now - timedelta(hours=24)] + [price_now]
    out.append("24h range %.2f to %.2f" % (min(day), max(day)))
    return "; ".join(out)
