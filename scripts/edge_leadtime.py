"""Measured lead time of the fast primary sources versus the main news feed and feed B, from live data.

Reads data/edge/fast_items.csv (written by the hourly collector: feed published time and our first_seen time)
and backup/headlines.csv, backup/headlines_b.csv (publisher time of every headline the bots saw), matches
stories by shared significant words, and writes backtest/edge_leadtime.txt. Lead is in minutes, positive
meaning the fast source published BEFORE the first matching story in the main feed. No network, no model calls.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from datetime import datetime, timezone

from src.signals import common, fastfeeds

OUT = common.ROOT / "backtest" / "edge_leadtime.txt"


def build(now: datetime = None) -> str:
    now = now or datetime.now(timezone.utc)
    items = fastfeeds.load_items()
    heads = fastfeeds.load_main_headlines()
    recs = fastfeeds.match_lead_times([i for i in items if i.get("published_utc")], heads)
    L = [f"FAST SOURCE LEAD TIMES, measured on live data, generated {common.iso(now)}",
         f"fast items logged: {len(items)} (with a publish time: {len(recs)}); main and feed B headlines compared: {len(heads)}",
         "Lead = first matching story's publisher time minus the fast item's publisher time, minutes. Positive = the fast source was first.",
         "Matching is by shared significant words (3 or more shared and Jaccard 0.3), so it undercounts: unmatched means 'no similar story found within 36h', not 'late'.",
         "Most fast items are about things the mainstream feed never covers, so a low matched share is expected. Hourly sampling only affects first_seen, not these leads.", ""]
    by = defaultdict(list)
    for r in recs:
        by[r["source"]].append(r)
    L.append(f"{'source':<24}{'items':>6} | {'main matched':>12} {'median':>8} {'p25':>7} {'p75':>7} {'fast first':>10} | {'feedB matched':>13} {'median':>8} {'fast first':>10}")
    for src, rs in sorted(by.items()):
        a, b = fastfeeds.summarise_lead(rs, "lead_min_main"), fastfeeds.summarise_lead(rs, "lead_min_feedB")
        f = lambda v: "-" if v is None else f"{v:g}"
        L.append(f"{src:<24}{len(rs):>6} | {a['matched']:>12} {f(a['median_min']):>8} {f(a['p25']):>7} {f(a['p75']):>7} {f(a['fast_first_pct']):>9}% | {b['matched']:>13} {f(b['median_min']):>8} {f(b['fast_first_pct']):>9}%")
    allr = list(recs)
    a, b = fastfeeds.summarise_lead(allr, "lead_min_main"), fastfeeds.summarise_lead(allr, "lead_min_feedB")
    L += ["", f"ALL SOURCES: main feed matched {a['matched']} of {a['items']}, median lead {a['median_min']} min, fast source first in {a['fast_first_pct']}%;"
              f" feed B matched {b['matched']} of {b['items']}, median lead {b['median_min']} min, first in {b['fast_first_pct']}%", "", "Examples (newest 15 matched):"]
    matched = [r for r in recs if r["lead_min_main"] is not None or r["lead_min_feedB"] is not None]
    for r in sorted(matched, key=lambda r: r["published_utc"])[-15:]:
        L.append(f"  {r['source']:<20} {r['published_utc'][:16]} main={r['lead_min_main']} feedB={r['lead_min_feedB']} | {r['title'][:70]} || {(r['matched_title_main'] or r['matched_title_feedB'])[:60]}")
    return "\n".join(L) + "\n"


def main() -> int:
    text = build()
    OUT.write_text(text)
    print(text[:2500])
    return 0


if __name__ == "__main__":
    sys.exit(main())
