"""Input 4: shipping stress.

What was found, measured from GitHub Actions on 2026-12-11:
* Tanker freight proxy: tanker equities FRO, DHT, STNG, TNK from Yahoo hourly bars. Logged by
  internals.collect (keys yf:tanker_*). Free, hourly, history for November obtained.
* Lloyd's Joint War Committee listed areas and circulars: lmalloyds.com answers 200 but the old JWC
  URL now lands on the LMA home page and no circular list is reachable without a login or a
  browser. NOT COLLECTED. Owner item: the JWC circular PDFs and listed area changes would need a manual
  look or a paid insurance data feed.
* UKMTO recent incidents: ukmto.org/recent-incidents is a Sitecore/Next.js page that loads incidents
  through a GraphQL endpoint with a front end key; there is no public RSS or JSON API. NOT SCRAPED
  (it would mean reusing the site's embedded key). JMIC (cusnc.navy.mil) answers 403 Access Denied to the runner.
* Free stand in used instead: counts of news stories about UKMTO, war risk insurance and Hormuz
  tanker attacks from Google News RSS searches (keyless, the same source the hourly bot uses). It
  measures how loud the shipping stress story is, not the premium itself, and it moves WITH the
  news, so it is a coincident rather than a leading indicator. History for November is available
  by day with the after: and before: search operators (scripts/edge_history.py).
* OilPriceAPI lists Baltic dry/capesize/panamax/supramax indices but no tanker rate (no BDTI/BCTI/VLCC code).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional
from urllib.parse import quote

from . import common
from .common import http_get, iso, parse_utc
from .fastfeeds import parse_feed

GNEWS = "https://news.google.com/rss/search"
QUERIES = {
    "ukmto": '"UKMTO"',
    "war_risk": '"war risk" (tanker OR shipping OR insurance OR premium)',
    "jwc": '"Joint War Committee" OR "listed areas" OR "JMIC advisory"',
    "hormuz_attack": "Hormuz (tanker OR vessel OR ship) (attack OR attacked OR struck OR seized OR mine)",
}


def gnews_url(query: str, when: str = "1d", after: Optional[str] = None, before: Optional[str] = None) -> str:
    q = query + (f" after:{after} before:{before}" if after and before else f" when:{when}")
    return f"{GNEWS}?q={quote(q)}&hl=en-US&gl=US&ceid=US:en"


def count_recent(items: List[dict], now: datetime, hours: float = 24.0) -> int:
    n = 0
    for it in items:
        t = parse_utc(it.get("published_utc"))
        if t is not None and now - timedelta(hours=hours) <= t <= now:
            n += 1
    return n


def collect(now: datetime, get: Callable = http_get) -> List[dict]:
    rows = []
    for name, query in QUERIES.items():
        r = get(gnews_url(query), max_bytes=1_500_000)
        if not r.ok:
            continue
        items = parse_feed(r.text, "gnews")
        pubs = [parse_utc(i["published_utc"]) for i in items if i["published_utc"]]
        rows.append(common.row(now, f"ship:gnews:{name}_24h", count_recent(items, now, 24), now, "google_news_rss",
                               f"items in feed={len(items)}, newest={iso(max(pubs)) if pubs else '-'}"))
    return rows
