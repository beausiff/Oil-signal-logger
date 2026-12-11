"""Pull the banked month (and margins) for every Bot 18 input that has history, from GitHub Actions.

Writes under data/edge/history/ and the tracked market list data/edge/markets.json, plus
backtest/edge_history_report.txt (what was obtained: rows, first and last time, requests used).
Caps: 2,000 requests per source (data/edge/requests_used.csv counts them, written before each call).
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.signals import common, fastfeeds, internals, predmarkets as pm, shipping

HIST = common.EDGE_DIR / "history"
REPORT = common.ROOT / "backtest" / "edge_history_report.txt"
H_START = datetime(2026, 10, 20, tzinfo=timezone.utc)
H_END = datetime(2026, 12, 6, tzinfo=timezone.utc)
KEEP_CLOSED_SINCE = "2026-10-25"
MAX_POLY, MAX_KALSHI = 90, 60


class Counted:
    """http_get that counts per source and refuses past the cap."""

    def __init__(self, counter):
        self.counter = counter

    def __call__(self, url, **kw):
        source = url.split("/")[2]
        if not self.counter.consume(source):
            return common.Resp(error="request cap reached for " + source, url=url)
        return common.http_get(url, **kw)


def span(pts):
    return (common.iso(pts[0][0]), common.iso(pts[-1][0])) if pts else ("-", "-")


def main() -> int:
    HIST.mkdir(parents=True, exist_ok=True)
    counter = common.RequestCounter(cap=common.HISTORY_REQUEST_CAP)
    get = Counted(counter)
    now = datetime.now(timezone.utc)
    lines = [f"edge history pull at {common.iso(now)} (GitHub Actions)", ""]

    # ---- prediction markets: discovery
    found = pm.discover_polymarket(get)
    kal, scanned = pm.discover_kalshi(get)
    keep = [m for m in found + kal if m.get("active") or (m.get("end") or "")[:10] >= KEEP_CLOSED_SINCE]
    tracked = pm.merge_tracked(pm.load_tracked(), keep, min_volume=2000.0)
    pm.save_tracked(tracked, now=now)
    lines.append(f"[prediction markets] polymarket candidates={len(found)} kalshi candidates={len(kal)} (series listed={scanned}); tracked={len(tracked)}")
    themes = {}
    for m in tracked:
        themes[(m['src'], m['theme'])] = themes.get((m['src'], m['theme']), 0) + 1
    lines.append("    by source and theme: " + ", ".join(f"{s}/{t}={n}" for (s, t), n in sorted(themes.items())))

    # ---- polymarket history
    variant = [None]
    vlog = []
    rows = []
    done = 0
    for m in sorted((x for x in tracked if x["src"] == "polymarket"), key=lambda x: -x.get("volume", 0))[:MAX_POLY]:
        pts = pm.poly_history(m["token"], H_START, H_END, get, 60, variant, vlog if done < 2 else None)
        done += 1
        for t, p in pts:
            rows.append({"ts_utc": common.iso(t), "market_id": m["id"], "prob": p})
    common.write_csv(HIST / "polymarket_hourly.csv", ["ts_utc", "market_id", "prob"], rows)
    nm = len({r["market_id"] for r in rows})
    lines.append(f"[polymarket history] markets asked={done} with data={nm} rows={len(rows)} working request variant={variant[0]}")
    lines += ["    " + v for v in vlog]

    # ---- kalshi history
    rows = []
    klog = []
    asked = 0
    for m in sorted((x for x in tracked if x["src"] == "kalshi" and x.get("series")), key=lambda x: -x.get("volume", 0))[:MAX_KALSHI]:
        pts = pm.kalshi_history(m["series"], m["id"], H_START, H_END, get, klog if asked < 4 else None)
        asked += 1
        for t, p in pts:
            rows.append({"ts_utc": common.iso(t), "market_id": m["id"], "prob": p})
    common.write_csv(HIST / "kalshi_hourly.csv", ["ts_utc", "market_id", "prob"], rows)
    lines.append(f"[kalshi history] markets asked={asked} with data={len({r['market_id'] for r in rows})} rows={len(rows)}")
    lines += ["    " + v for v in klog]

    # ---- FRED
    rows = []
    for s in internals.FRED_SERIES:
        pts = internals.fetch_fred(s, "2026-08-01", get)
        rows += [{"date": d.strftime("%Y-%m-%d"), "series": s, "value": v} for d, v in pts]
        lines.append(f"[fred {s}] rows={len(pts)} span={span(pts)}")
    common.write_csv(HIST / "fred_daily.csv", ["date", "series", "value"], rows)

    # ---- Yahoo hourly
    rows = []
    for sym in list(internals.YAHOO_SYMBOLS) + internals.SPREAD_TICKERS + ["BZH27.NYM", "CLG27.NYM"]:
        pts = internals.fetch_yahoo(sym, H_START - timedelta(days=5), H_END, "60m", get)
        rows += [{"bar_start_utc": common.iso(t), "symbol": sym, "close": c} for t, c in pts]
        lines.append(f"[yahoo {sym}] hourly bars={len(pts)} span={span(pts)}")
    common.write_csv(HIST / "yahoo_hourly.csv", ["bar_start_utc", "symbol", "close"], rows)

    # ---- COT
    rows = []
    for code, name in internals.CFTC_CODES.items():
        reps = internals.fetch_cftc(code, "2026-06-01", get)
        rows += [{"report_date": r["report_date"].strftime("%Y-%m-%d"), "source": "cftc_" + name, "market": r["market"], "mm_long": r["mm_long"], "mm_short": r["mm_short"], "oi": r["oi"]} for r in reps]
        lines.append(f"[cftc {name}] weekly rows={len(reps)} span={span([(r['report_date'], 0) for r in reps])}")
    ice = internals.fetch_ice_cot(2026, get)
    rows += [{"report_date": r["report_date"].strftime("%Y-%m-%d"), "source": "ice_brent", "market": r["market"], "mm_long": r["mm_long"], "mm_short": r["mm_short"], "oi": r["oi"]} for r in ice]
    lines.append(f"[ice cot] rows with BRENT in the name={len(ice)}; markets: " + "; ".join(sorted({r['market'] for r in ice})[:6]))
    common.write_csv(HIST / "cot_weekly.csv", ["report_date", "source", "market", "mm_long", "mm_short", "oi"], rows)


    # ---- shipping stress news counts (Google News RSS, one request per query per day)
    rows = []
    have_news = (HIST / "gnews_ship_items.csv").exists()
    days = [] if have_news else [datetime(2026, 10, 31, tzinfo=timezone.utc) + timedelta(days=i) for i in range(33)]
    counts = {}
    for name, query in shipping.QUERIES.items():
        n_items = 0
        for d in days:
            url = shipping.gnews_url(query, after=d.strftime("%Y-%m-%d"), before=(d + timedelta(days=1)).strftime("%Y-%m-%d"))
            r = get(url, max_bytes=1_500_000)
            if not r.ok:
                continue
            for it in fastfeeds.parse_feed(r.text, name):
                rows.append({"query": name, "published_utc": it["published_utc"], "title": it["title"][:160]})
                n_items += 1
        counts[name] = n_items
    seen = set()
    uniq = []
    for r in rows:
        k = (r["query"], r["published_utc"], r["title"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    if not have_news:
        common.write_csv(HIST / "gnews_ship_items.csv", ["query", "published_utc", "title"], uniq)
    if not have_news:
        lines.append(f"[shipping news counts] items per query (unique): " + ", ".join(f"{q}={sum(1 for r in uniq if r['query'] == q)}" for q in shipping.QUERIES) + f" over {len(days)} days; a feed returns at most about 100 items per request")
    else:
        lines.append("[shipping news counts] kept from the earlier pull (data/edge/history/gnews_ship_items.csv)")

    lines += ["", "requests used per host (cumulative, file data/edge/requests_used.csv): " + ", ".join(f"{k}={v}" for k, v in sorted(counter.counts.items()))]
    REPORT.write_text("\n".join(lines) + "\n")
    print("\n".join(l[:220] for l in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
