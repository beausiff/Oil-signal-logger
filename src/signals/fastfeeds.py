"""Input 5: fast primary sources, and the measured lead time against the main news feed.

Feeds (measured from GitHub Actions 2026-12-11), all public RSS, no key:
  reachable   Jerusalem Post front page (the breaking feed is stale since 2025), IRNA English, Mehr English, White House
              briefings and presidential actions, a public Truth Social archive of Trump's posts
              (trumpstruth.org/feed, third party, not official)
  blocked     Times of Israel (Cloudflare 403 captcha), CENTCOM (Akamai 403), Press TV (TLS
              certificate error from the runner), Tasnim (DNS does not resolve)
Each hourly run records items it has not seen, with the feed's own published time AND our first_seen
time. The lead time compares the feed's published time with the published time of the first matching
story in the main news feed (backup/headlines.csv) and feed B (backup/headlines_b.csv). Matching is
by shared significant words, so it undercounts: a fast item with no match is "not matched", not "late".
Hourly sampling means first_seen is coarse (up to an hour late); the published time is exact.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import feedparser

from . import common
from .common import http_get, iso, parse_utc

FEEDS = [
    # jpost breaking-news feed (rssfeedsheadlines.aspx) is stale: its newest item was from June 2025, so it is not polled.
    ("jpost_front", "https://www.jpost.com/rss/rssfeedsfrontpage.aspx", True),
    ("irna_en", "https://en.irna.ir/rss", True),
    ("mehr_en", "https://en.mehrnews.com/rss", True),
    ("whitehouse_briefings", "https://www.whitehouse.gov/briefings-statements/feed/", False),
    ("whitehouse_actions", "https://www.whitehouse.gov/presidential-actions/feed/", False),
    ("trump_truth_archive", "https://trumpstruth.org/feed", False),
]
ITEMS_PATH = common.EDGE_DIR / "fast_items.csv"
ITEM_COLUMNS = ["first_seen_utc", "source", "guid", "published_utc", "title", "link"]

# Items from the busy general feeds are logged only when they mention an oil driver.
RELEVANT = re.compile(r"iran|israel|hormuz|oil|crude|brent|opec|gulf|houthi|tanker|missile|strike|ceasefire|cease-fire|"
                      r"sanction|tehran|idf|hezbollah|yemen|saudi|iraq|nuclear|enrich|pentagon|navy|war|attack|drone", re.I)

STOP = set(("the a an and or of to in on for with at by from as is are was were be been it its this that these those "
           "after before over under into amid says said say will would could may might new more than not has have had "
           "his her their our your who what when where how why about against between during up down out off").split())


def significant_tokens(text: str) -> Set[str]:
    words = re.findall(r"[a-z][a-z'\-]{3,}", (text or "").lower())
    return {w.strip("'-") for w in words if w not in STOP}


def similar(a: Set[str], b: Set[str], min_shared: int = 3, min_jaccard: float = 0.3) -> bool:
    if not a or not b:
        return False
    shared = len(a & b)
    return shared >= min_shared and shared / len(a | b) >= min_jaccard


def parse_feed(text: str, source: str) -> List[dict]:
    fp = feedparser.parse(text)
    out = []
    for e in fp.entries:
        pub = parse_utc(e.get("published") or e.get("updated") or "")
        title = re.sub(r"\s+", " ", (e.get("title") or "")).strip()
        guid = e.get("id") or e.get("guid") or e.get("link") or title
        if not title or not guid:
            continue
        out.append({"source": source, "guid": str(guid), "published_utc": iso(pub) if pub else "", "title": title[:300], "link": e.get("link", "")})
    return out


def load_items(path: Path = ITEMS_PATH) -> List[dict]:
    return common.read_csv(path)


def collect_items(now: datetime, get: Callable = http_get, path: Path = ITEMS_PATH,
                  feeds: Sequence[Tuple[str, str, bool]] = FEEDS) -> Tuple[List[dict], Dict[str, dict]]:
    """Fetch every feed, append unseen items to the CSV. Returns (new items, per source status)."""
    seen = {(r["source"], r["guid"]) for r in load_items(path)}
    new: List[dict] = []
    status: Dict[str, dict] = {}
    for name, url, needs_filter in feeds:
        r = get(url, max_bytes=2_000_000)
        if not r.ok:
            status[name] = {"ok": False, "error": r.error or f"HTTP {r.status}"}
            continue
        items = parse_feed(r.text, name)
        pubs = [parse_utc(i["published_utc"]) for i in items if i["published_utc"]]
        newest = max(pubs) if pubs else None
        status[name] = {"ok": True, "items": len(items), "newest_utc": iso(newest) if newest else "",
                        "age_hours": round((now - newest).total_seconds() / 3600, 2) if newest else None}
        for it in items:
            key = (it["source"], it["guid"])
            if key in seen:
                continue
            seen.add(key)
            if needs_filter and not RELEVANT.search(it["title"]):
                continue
            # A stale or undated feed (JPost's breaking feed served 2025 items) must not look like news now.
            pub = parse_utc(it["published_utc"])
            if pub is not None and (now - pub) > timedelta(days=3):
                continue
            new.append(dict(it, first_seen_utc=iso(now)))
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        import csv
        with open(path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=ITEM_COLUMNS, extrasaction="ignore")
            if not existed:
                w.writeheader()
            w.writerows(new)
    return new, status


def collect(now: datetime, get: Callable = http_get, path: Path = ITEMS_PATH) -> List[dict]:
    """Log rows: items first seen this run per source, plus feed freshness."""
    new, status = collect_items(now, get, path)
    rows = []
    for name, st in status.items():
        if st.get("ok"):
            rows.append(common.row(now, f"fast:{name}:new_items", sum(1 for n in new if n["source"] == name), now, "rss",
                                   f"feed has {st['items']} items, newest {st['newest_utc']}"))
            if st.get("age_hours") is not None:
                rows.append(common.row(now, f"fast:{name}:feed_age_h", st["age_hours"], now, "rss", "hours since the newest item was published"))
        else:
            rows.append(common.row(now, f"fast:{name}:error", 1, now, "rss", st.get("error", "")[:120]))
    return rows


# --------------------------------------------------------------- leadtime --

def load_main_headlines(root: Path = common.ROOT) -> List[dict]:
    """Main feed (Google News, backup/headlines.csv) and feed B (backup/headlines_b.csv) with publisher time."""
    out = []
    for fname, label in (("headlines.csv", "main"), ("headlines_b.csv", "feedB")):
        for r in common.read_csv(root / "backup" / fname):
            pub = parse_utc(r.get("published_utc"))
            if pub is None:
                continue
            out.append({"feed": label, "published": pub, "first_logged": parse_utc(r.get("run_utc")), "title": r.get("title", ""), "source": r.get("source", ""),
                        "tokens": significant_tokens(r.get("title", ""))})
    out.sort(key=lambda h: h["published"])
    return out


# Words that identify the same outlet inside a headline's `source`: a story carried by an aggregator that
# simply republishes the fast source (feed B carries Mehr, IRNA and others) is not an independent confirmation.
OWN_OUTLET = {"irna_en": ("irna", "islamic republic news"), "mehr_en": ("mehr",), "jpost_front": ("jerusalem post", "jpost"),
              "whitehouse_briefings": ("white house",), "whitehouse_actions": ("white house",), "trump_truth_archive": ("truth social", "trump")}


def match_lead_times(items: Sequence[dict], headlines: Sequence[dict], window_hours: float = 36.0) -> List[dict]:
    """One record per fast item: the earliest matching main feed and feed B story, and the lead in minutes
    (positive = the fast source published first). `matched_*` is None when nothing similar appeared in the window."""
    import bisect
    pubs = [h["published"] for h in headlines]
    out = []
    for it in items:
        t = parse_utc(it.get("published_utc"))
        if t is None:
            continue
        toks = significant_tokens(it["title"])
        lo = bisect.bisect_left(pubs, t - timedelta(hours=1))
        hi = bisect.bisect_right(pubs, t + timedelta(hours=window_hours))
        best: Dict[str, dict] = {}
        for h in headlines[lo:hi]:
            if h["feed"] in best:
                continue
            own = OWN_OUTLET.get(it["source"], ())
            if any(w in (h.get("source") or "").lower() for w in own):
                continue
            if similar(toks, h["tokens"]):
                best[h["feed"]] = h
        rec = {"source": it["source"], "published_utc": it["published_utc"], "first_seen_utc": it.get("first_seen_utc", ""), "title": it["title"][:120]}
        for feed in ("main", "feedB"):
            h = best.get(feed)
            rec[f"lead_min_{feed}"] = round((h["published"] - t).total_seconds() / 60.0, 1) if h else None
            rec[f"matched_title_{feed}"] = h["title"][:100] if h else ""
        out.append(rec)
    return out


def summarise_lead(records: Sequence[dict], key: str) -> dict:
    vals = sorted(r[key] for r in records if r.get(key) is not None)
    n = len(records)
    if not vals:
        return {"items": n, "matched": 0, "median_min": None, "p25": None, "p75": None, "fast_first_pct": None}
    def q(p):
        return vals[min(len(vals) - 1, int(p * (len(vals) - 1) + 0.5))]
    return {"items": n, "matched": len(vals), "median_min": q(0.5), "p25": q(0.25), "p75": q(0.75),
            "fast_first_pct": round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 1)}
