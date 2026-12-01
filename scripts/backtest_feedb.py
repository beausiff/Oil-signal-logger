"""Feed B backtest: bank a month of NewsAPI.ai headlines, then replay feed B over them.

    python -m scripts.backtest_feedb --fetch-only    # TASK 1: bank the headlines (<= 400 requests ever)

Banking: for every UTC day from 29 days before today up to today, ALL articles
matching exactly the live feed B query (src.news_b.build_body with the LOCKED
source filter), newest first, paged until the day is exhausted (pages_total),
at most 12 pages a day. One file per day: backtest/feedb_archive/YYYY-MM-DD.jsonl,
first line {"_meta": ...}, then one slim article per line (title, source, url,
dateTime, dateTimePub).

Budget. NewsAPI.ai is a FREE tier with a one time allowance of tokens (1 request =
1 token). This script keeps its OWN counter in backtest/feedb_archive/requests_used.txt,
written BEFORE every request, hard cap 400 for all runs together. It never touches the
live feed's counter (sheet tab feed_b_state, "requests_used"): it does not import the
sheet code at all. The API response carries no remaining-token figure, so the guarantee
for the live feed is arithmetic: the account had about 1,400 tokens left, 400 are the
most this script can ever use, the live feed needs about 500 until 2026-12-20.

The key (env NEWSAPI_AI_KEY) goes in the JSON body only and every printed or written
string passes through src.news_b.redact.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from src import news_b

BACKTEST = "backtest"
ARCHIVE_DIR = os.path.join(BACKTEST, "feedb_archive")
REQUESTS_PATH = os.path.join(ARCHIVE_DIR, "requests_used.txt")
SUMMARY_PATH = os.path.join(ARCHIVE_DIR, "summary.txt")
MAX_REQUESTS = 400
PAGE_LIMIT = 12
DAYS_BACK = 29
SPACING_SECONDS = 1.0
MAX_FAILED_DAYS_IN_A_ROW = 3

say = news_b.say
redact = news_b.redact


# --------------------------------------------------------------- the cap ----

class RequestCapExceeded(RuntimeError):
    pass


class RequestCounter:
    """Counts NewsAPI.ai requests in a file. The count is written BEFORE the request."""

    def __init__(self, path: str = REQUESTS_PATH, cap: int = MAX_REQUESTS):
        self.path, self.cap = path, cap
        try:
            self.used = int(open(path).read().strip())
        except (OSError, ValueError):
            self.used = 0

    def consume(self) -> None:
        if self.used >= self.cap:
            raise RequestCapExceeded("request cap of %d NewsAPI.ai requests reached" % self.cap)
        self.used += 1
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w") as fh:
            fh.write("%d\n" % self.used)

    @property
    def remaining(self) -> int:
        return self.cap - self.used


# ------------------------------------------------------------ the archive ----

def day_path(day: date, archive_dir: str = ARCHIVE_DIR) -> str:
    return os.path.join(archive_dir, "%s.jsonl" % day.isoformat())


def load_day(day: date, archive_dir: str = ARCHIVE_DIR) -> Optional[dict]:
    path = day_path(day, archive_dir)
    if not os.path.exists(path):
        return None
    meta, arts = None, []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            if "_meta" in obj:
                meta = obj["_meta"]
            else:
                arts.append(obj)
    return {"meta": meta, "articles": arts} if meta else None


def save_day(day: date, meta: dict, articles: List[dict], archive_dir: str = ARCHIVE_DIR) -> None:
    os.makedirs(archive_dir, exist_ok=True)
    tmp = day_path(day, archive_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(redact(json.dumps({"_meta": meta})) + "\n")
        for a in articles:
            fh.write(redact(json.dumps(a, ensure_ascii=False)) + "\n")
    os.replace(tmp, day_path(day, archive_dir))


def is_final(day: date, existing: Optional[dict]) -> bool:
    """A day is final (never refetched) when its fetch finished all pages AND was made
    after the day had ended, so nothing more can be indexed into it."""
    if not existing:
        return False
    meta = existing["meta"]
    if not meta.get("complete") or meta.get("truncated"):
        return False
    fetched = datetime.fromisoformat(str(meta.get("fetched_at", "")).replace("Z", "+00:00")) \
        if meta.get("fetched_at") else None
    if fetched is None:
        return False
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    day_end = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
    return fetched >= day_end


def window_days(today: date, days_back: int = DAYS_BACK) -> List[date]:
    return [today - timedelta(days=i) for i in range(days_back, -1, -1)]


# --------------------------------------------------------------- fetching ----

def fetch_day(day: date, key: str, counter: RequestCounter, poster: Callable = news_b.post,
              session=None, page_limit: int = PAGE_LIMIT, sleep: Callable = time.sleep,
              spacing: float = SPACING_SECONDS, now: Callable = lambda: datetime.now(timezone.utc),
              end_percentile: Optional[int] = None) -> dict:
    """Page one UTC day, newest first. Returns {"meta", "articles", "error"}.

    RequestCapExceeded propagates after the pages already fetched are returned in
    the exception's `partial` attribute (the caller does not save a partial day as complete).
    """
    if end_percentile is None:
        end_percentile = news_b.SOURCE_RANK_END_PERCENTILE
    articles: List[dict] = []
    seen = set()
    total = pages_total = None
    pages_fetched = 0
    truncated = False
    error = ""
    complete = False
    for page in range(1, page_limit + 1):
        counter.consume()                      # written BEFORE the request
        if pages_fetched:
            sleep(spacing)
        body = news_b.build_body(key, day, day, page, end_percentile)
        data, err = poster(body, session)
        pages_fetched = page
        if data is None:
            error = redact(err)[:300]
            break
        p = news_b.parse_page(data)
        if page == 1:
            total, pages_total = p["total"], p["pages"]
        for a in p["results"]:
            s = news_b.slim(a)
            ident = (s["url"], s["dateTime"], s["title"])
            if ident not in seen:          # a growing day can shift an article onto the next page
                seen.add(ident)
                articles.append(s)
        if not p["results"] or (pages_total is not None and page >= pages_total):
            complete = True
            break
        if page >= page_limit:
            truncated = True
            break
    meta = {"day": day.isoformat(), "totalResults": total, "pages_total": pages_total,
            "pages_fetched": pages_fetched, "truncated": truncated, "complete": complete and not error,
            "articles": len(articles), "fetched_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "filter": news_b.FILTER_DECISION}
    if error:
        meta["error"] = error
    return {"meta": meta, "articles": articles, "error": error}


def fetch_all(today: date, key: str, counter: RequestCounter, archive_dir: str = ARCHIVE_DIR,
              poster: Callable = news_b.post, session=None, page_limit: int = PAGE_LIMIT,
              sleep: Callable = time.sleep, spacing: float = SPACING_SECONDS,
              now: Callable = lambda: datetime.now(timezone.utc), days_back: int = DAYS_BACK) -> List[dict]:
    """Oldest day first (it is the one that leaves the free window first). Returns one status dict per day."""
    out: List[dict] = []
    failed_in_a_row = 0
    for day in window_days(today, days_back):
        existing = load_day(day, archive_dir)
        if is_final(day, existing):
            out.append({"day": day.isoformat(), "status": "kept", "meta": existing["meta"]})
            continue
        if failed_in_a_row >= MAX_FAILED_DAYS_IN_A_ROW:
            out.append({"day": day.isoformat(), "status": "skipped_after_failures", "meta": None})
            continue
        try:
            res = fetch_day(day, key, counter, poster, session, page_limit, sleep, spacing, now)
        except RequestCapExceeded as exc:
            say(str(exc))
            out.append({"day": day.isoformat(), "status": "cap_reached", "meta": None})
            break
        meta = res["meta"]
        if res["error"] and not res["articles"]:
            failed_in_a_row += 1
            out.append({"day": day.isoformat(), "status": "failed: %s" % res["error"][:120], "meta": meta})
            if existing:
                continue        # keep whatever was banked before
            continue
        failed_in_a_row = 0
        # never replace a bigger archive of the same day with a smaller one
        if existing and len(existing["articles"]) > len(res["articles"]) and not meta["complete"]:
            out.append({"day": day.isoformat(), "status": "kept_larger_existing", "meta": existing["meta"]})
            continue
        save_day(day, meta, res["articles"], archive_dir)
        out.append({"day": day.isoformat(), "status": "saved" if meta["complete"] else "saved_incomplete",
                    "meta": meta})
    return out


def summary_text(statuses: List[dict], counter: RequestCounter) -> str:
    lines = ["FEED B HEADLINE ARCHIVE (filter: %s), request counter %d of %d"
             % (news_b.FILTER_DECISION, counter.used, counter.cap)]
    arts = days = trunc = 0
    for s in statuses:
        m = s.get("meta") or {}
        lines.append("%s  %-22s articles %s  totalResults %s  pages %s/%s  truncated %s  fetched_at %s"
                     % (s["day"], s["status"][:22], m.get("articles", "-"), m.get("totalResults", "-"),
                        m.get("pages_fetched", "-"), m.get("pages_total", "-"),
                        "YES" if m.get("truncated") else "no", m.get("fetched_at", "-")))
        if m and s["status"] in ("saved", "saved_incomplete", "kept", "kept_larger_existing"):
            days += 1
            arts += int(m.get("articles") or 0)
            trunc += 1 if m.get("truncated") else 0
    lines.append("days banked %d, articles %d, truncated days %d" % (days, arts, trunc))
    return redact("\n".join(lines)) + "\n"


def run_fetch(today: Optional[date] = None) -> int:
    key = news_b.get_key()
    counter = RequestCounter()
    if not key:
        say("NO KEY: secret NEWSAPI_AI_KEY is not set")
        return 0
    today = today or datetime.now(timezone.utc).date()
    say("fetch: %d days up to %s, requests used %d of %d" % (DAYS_BACK + 1, today, counter.used, counter.cap))
    statuses = fetch_all(today, key, counter)
    text = summary_text(statuses, counter)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    with open(SUMMARY_PATH, "w", encoding="utf-8") as fh:
        fh.write(text)
    say(text)
    return 0


# ------------------------------------------------------------ price probe ----

PROBE_PATH = os.path.join(BACKTEST, "feedb_price_probe.txt")
PRICE_PROBE_REQUESTS_PATH = os.path.join(BACKTEST, "feedb_price_probe_used.txt")


def run_price_probe(now: Optional[datetime] = None) -> int:
    """About 12 OilPriceAPI requests: how far back does the history reach, and what does a response look like.

    Counted in backtest/feedb_price_probe_used.txt (cap 25, separate from the 1,500 of the backtest proper)."""
    import requests
    from src import config
    from src.price import _price_points
    api_key = os.environ.get("OILPRICE_API_KEY", "").strip()
    out: List[str] = []

    def w(text=""):
        out.append(redact(text))
        say(text)

    if not api_key:
        w("NO KEY: OILPRICE_API_KEY is not set")
    else:
        counter = RequestCounter(PRICE_PROBE_REQUESTS_PATH, 25)
        now = now or datetime.now(timezone.utc)
        base = now.replace(hour=14, minute=0, second=0, microsecond=0)
        w("OILPRICE HISTORY PROBE, %s UTC, requests used so far %d of 25" % (now.strftime("%Y-%m-%d %H:%M"), counter.used))
        sess = requests.Session()
        headers = {"Authorization": "Token %s" % api_key}

        def get(path, params, label):
            counter.consume()
            try:
                r = sess.get(config.OILPRICE_BASE_URL + path, params=params, headers=headers, timeout=30)
                status, text = r.status_code, r.text or ""
                body = r.json() if status == 200 else None
            except Exception as exc:  # noqa: BLE001
                w("%s: %s %s" % (label, type(exc).__name__, redact(str(exc))[:100]))
                return
            pts = _price_points(body) if body is not None else []
            if pts:
                gaps = sorted((pts[i + 1][0] - pts[i][0]).total_seconds() / 60 for i in range(len(pts) - 1))
                w("%s: HTTP %s, %d points, first %s %.2f, last %s %.2f, median gap %s min"
                  % (label, status, len(pts), pts[0][0].strftime("%m-%d %H:%M"), pts[0][1],
                     pts[-1][0].strftime("%m-%d %H:%M"), pts[-1][1], "%.0f" % gaps[len(gaps) // 2] if gaps else "-"))
            else:
                keys = sorted(body.keys()) if isinstance(body, dict) else type(body).__name__
                w("%s: HTTP %s, 0 points, keys %s, body %s" % (label, status, keys, redact(text)[:160].replace("\n", " ")))

        for days in (1, 3, 6, 8, 10, 14, 20, 29):
            day = base - timedelta(days=days)
            while day.weekday() >= 5:
                day -= timedelta(days=1)
            get(config.OILPRICE_RANGE_PATH,
                {"by_code": config.BRENT_CODE, "by_period[from]": int(day.timestamp()),
                 "by_period[to]": int((day + timedelta(hours=1)).timestamp()),
                 "per_page": config.OILPRICE_RANGE_PER_PAGE},
                "range 1h window %d days back (%s)" % (days, day.strftime("%m-%d %H:%M")))
        d = base - timedelta(days=3)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        get(config.OILPRICE_RANGE_PATH,
            {"by_code": config.BRENT_CODE, "by_period[from]": int(d.timestamp()),
             "by_period[to]": int((d + timedelta(hours=6)).timestamp()), "per_page": 100},
            "range 6h window 3 days back")
        for path in ("/prices/past_week", "/prices/past_month"):
            get(path, {"by_code": config.BRENT_CODE, "per_page": 100}, path)
    os.makedirs(BACKTEST, exist_ok=True)
    with open(PROBE_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--fetch-only", action="store_true", help="bank the headlines and stop")
    p.add_argument("--probe-prices", action="store_true", help="about 12 OilPriceAPI requests: how far back is history")
    a = p.parse_args(argv)
    if a.probe_prices:
        return run_price_probe()
    if a.fetch_only:
        return run_fetch()
    say("nothing to do yet: use --fetch-only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
