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
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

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

_HELD_SECRETS: List[str] = []     # real keys set aside while the simulation runs (see simulated_key)


def redact(text) -> str:
    """news_b.redact, plus any key that is set aside during the simulation."""
    s = news_b.redact(text)
    for value in _HELD_SECRETS:
        if len(value) >= 6:
            s = s.replace(value, "***")
    return s


def say(text="") -> None:
    print(redact(text), flush=True)


# --------------------------------------------------------------- the cap ----

class RequestCapExceeded(RuntimeError):
    pass


class RequestCounter:
    """Counts NewsAPI.ai requests in a file. The count is written BEFORE the request."""

    def __init__(self, path: str = REQUESTS_PATH, cap: int = MAX_REQUESTS, label: str = "NewsAPI.ai request"):
        self.path, self.cap, self.label = path, cap, label
        try:
            self.used = int(open(path).read().strip())
        except (OSError, ValueError):
            self.used = 0

    def consume(self) -> None:
        if self.used >= self.cap:
            raise RequestCapExceeded("cap of %d %ss reached" % (self.cap, self.label))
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



# =========================================================== the backtest ====
#
# Pieces, all offline except the two fetchers (OilPriceAPI history, the model):
#   SimApi      serves the banked articles in the NewsAPI.ai response format, with no look ahead
#   PriceBook   OilPriceAPI history, one window per simulated hour, cached, counted, capped (1,500)
#   ScoreCache  every model answer, so a rerun never rescores and the report can be rebuilt offline
#   simulate()  drives the LIVE feed B code (src.feed_b.run_once) over the simulated hours

import bisect
import csv
import io
import math
import statistics
from collections import deque
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, field

from src import config, context, feed_b, news, outcomes, rolls, rules, scorer, sheets, stats
from src import main as live_main

PRICES_PATH = os.path.join(BACKTEST, "feedb_prices.csv")
PRICES_USED_PATH = os.path.join(BACKTEST, "feedb_prices_used.txt")
CALLS_PATH = os.path.join(BACKTEST, "feedb_calls_used.txt")
SCORES_PATH = os.path.join(BACKTEST, "feedb_30d_scores.jsonl")
ROWS_PATH = os.path.join(BACKTEST, "feedb_30d_rows.csv")
HEADLINES_OUT_PATH = os.path.join(BACKTEST, "feedb_30d_headlines.csv")
REPORT_PATH = os.path.join(BACKTEST, "feedb_30d_report.txt")
WINDOW_PATH = os.path.join(BACKTEST, "feedb_30d_window.txt")
DAILY_PATH = os.path.join(BACKTEST, "brent_daily.csv")
MAX_PRICE_REQUESTS = 1500
MAX_MODEL_CALLS = 800
MAX_FAILED_SCORES_IN_A_ROW = 4
MAX_RUNTIME_MINUTES = 115      # then stop cleanly so the files are committed; a rerun continues
RUN_MINUTE = 5
PRICE_WINDOW_MINUTES = 60
EMPTY_WINDOW_ATTEMPTS = 2
PLACEHOLDER_KEY = "SIMULATED-NO-NETWORK"
# The columns the backtest rows have always had. The scorer B columns appended to the live
# signals tab later (score_b2 and so on) are not part of this feed B simulation.
SIGNALS_COLUMNS: List[str] = list(sheets.SCHEMAS[sheets.SIGNALS])[:sheets.SCHEMAS[sheets.SIGNALS].index("event_flags") + 1]


class StopSimulation(RuntimeError):
    """The simulation cannot go on (a cap, or a missing model answer in offline mode)."""


# ----------------------------------------------------------------- archive ----

def load_archive(archive_dir: str = ARCHIVE_DIR) -> List[dict]:
    """Every banked article once, with the archive day it was banked under and its index time."""
    out: List[dict] = []
    seen = set()
    if not os.path.isdir(archive_dir):
        return out
    for name in sorted(os.listdir(archive_dir)):
        if not name.endswith(".jsonl"):
            continue
        day = name[:-len(".jsonl")]
        res = load_day(date.fromisoformat(day), archive_dir)
        if not res:
            continue
        for a in res["articles"]:
            ident = (a.get("url"), a.get("dateTime"), a.get("title"))
            if ident in seen:
                continue
            seen.add(ident)
            out.append(dict(a, _day=day, _idx=news_b.index_time(a)))
    return out


def archive_end(archive_dir: str = ARCHIVE_DIR) -> Optional[datetime]:
    """The latest moment any archive file was fetched: nothing after it is banked."""
    latest = None
    if not os.path.isdir(archive_dir):
        return None
    for name in os.listdir(archive_dir):
        if name.endswith(".jsonl"):
            res = load_day(date.fromisoformat(name[:-6]), archive_dir)
            f = news._parse_iso(str(res["meta"].get("fetched_at", ""))) if res else None
            if f is not None and (latest is None or f > latest):
                latest = f
    return latest


def first_archive_day(archive_dir: str = ARCHIVE_DIR) -> Optional[date]:
    days = [n[:-6] for n in os.listdir(archive_dir) if n.endswith(".jsonl")] if os.path.isdir(archive_dir) else []
    return date.fromisoformat(min(days)) if days else None


class SimApi:
    """The NewsAPI.ai getArticles endpoint, answered from the archive.

    Same body, same response shape as the real one. The only thing it adds is the
    clock: an article whose index time (dateTime) is after `now` does not exist yet,
    so a simulated run can never see news that was not indexed when it ran.
    """

    def __init__(self, articles: Sequence[dict]):
        by_day: Dict[str, List[dict]] = {}
        for a in articles:
            if a.get("_idx") is not None:
                by_day.setdefault(a["_day"], []).append(a)
        self.by_day = by_day
        self.now: Optional[datetime] = None
        self.calls = 0
        self.calls_by_run = 0

    def poster(self, body: dict, session=None):
        self.calls += 1
        self.calls_by_run += 1
        d0, d1 = str(body["dateStart"]), str(body["dateEnd"])
        pool = [a for day, arts in self.by_day.items() if d0 <= day <= d1 for a in arts
                if self.now is None or a["_idx"] <= self.now]
        pool.sort(key=lambda a: a["_idx"], reverse=True)
        count = int(body.get("articlesCount") or news_b.PAGE_SIZE)
        page = int(body.get("articlesPage") or 1)
        chunk = pool[(page - 1) * count: page * count]
        results = [{k: v for k, v in a.items() if not k.startswith("_")} for a in chunk]
        return {"articles": {"results": results, "totalResults": len(pool),
                             "pages": int(math.ceil(len(pool) / float(count))) if pool else 0}}, ""


# ------------------------------------------------------------------ prices ----

class PriceBook:
    """OilPriceAPI Brent history in windows of one hour, each fetched once.

    Append only CSV: `window` lines say a window was asked for and how many points it
    gave, `point` lines are the prices. Every request is counted in a file BEFORE it is
    made and the 1,501st is refused. A window that came back empty is asked for once
    more on a later run (a failed call and an empty answer look the same through
    src.price.fetch_brent_range), then left alone.
    """

    def __init__(self, path: str = PRICES_PATH, counter: Optional[RequestCounter] = None,
                 fetcher: Optional[Callable] = None, offline: bool = False):
        self.path = path
        self.counter = counter or RequestCounter(PRICES_USED_PATH, MAX_PRICE_REQUESTS, "OilPriceAPI request")
        self.fetcher = fetcher
        self.offline = offline
        self.windows: Dict[str, dict] = {}
        self._points: Dict[datetime, float] = {}
        self._sorted: Optional[List[Tuple[datetime, float]]] = None
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, newline="", encoding="utf-8") as fh:
            for rec in csv.DictReader(fh):
                if rec["kind"] == "window":
                    w = self.windows.setdefault(rec["ts_utc"], {"end": rec["end_utc"], "n": 0, "attempts": 0})
                    w["n"], w["end"] = int(rec["n"] or 0), rec["end_utc"]
                    w["attempts"] += 1
                elif rec["kind"] == "point":
                    t = outcomes.parse_utc(rec["ts_utc"])
                    if t is not None:
                        self._points[t] = float(rec["value"])

    def _append(self, lines: List[List[str]]) -> None:
        new = not os.path.exists(self.path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["kind", "ts_utc", "value", "end_utc", "n"])
            w.writerows(lines)

    @property
    def points(self) -> List[Tuple[datetime, float]]:
        if self._sorted is None:
            self._sorted = sorted(self._points.items())
        return self._sorted

    def window_has_data(self, start: datetime, end: datetime) -> bool:
        i = bisect.bisect_left(self.points, (start, -1e18))
        return i < len(self.points) and self.points[i][0] <= end

    def ensure(self, start: datetime, end: datetime) -> None:
        """Have this window fetched. May raise RequestCapExceeded; never fetches when offline."""
        key = start.isoformat()
        known = self.windows.get(key)
        if known and (known["n"] > 0 or known["attempts"] >= EMPTY_WINDOW_ATTEMPTS):
            return
        if self.offline or self.fetcher is None:
            return
        self.counter.consume()                     # written BEFORE the request
        pts = self.fetcher(start, end)
        lines = [["window", key, "", end.isoformat(), str(len(pts))]]
        for t, price in pts:
            if t not in self._points:
                lines.append(["point", t.isoformat(), repr(float(price)), "", ""])
            self._points[t] = float(price)
        self._append(lines)
        w = self.windows.setdefault(key, {"end": end.isoformat(), "n": 0, "attempts": 0})
        w["n"], w["attempts"] = len(pts), w["attempts"] + 1
        self._sorted = None

    def latest_at_or_before(self, t: datetime) -> Optional[Tuple[datetime, float]]:
        pts = self.points
        i = bisect.bisect_right(pts, (t, 1e18))
        return pts[i - 1] if i else None


def find_history_floor(book: PriceBook, first_day: date, last_day: date, span: int = 10) -> Optional[date]:
    """The first weekday (from first_day) whose 02:05 UTC hour has OilPriceAPI data.

    The history the plan serves starts a fixed time back from today, so the oldest
    banked days may have no prices at all. Binary search, assuming the history is
    continuous after its start: at most 4 requests."""
    days = []
    d = first_day
    while d <= last_day and len(days) < span:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    if not days:
        return None

    def has(day: date) -> bool:
        end = datetime(day.year, day.month, day.day, 2, RUN_MINUTE, tzinfo=timezone.utc)
        start = end - timedelta(minutes=PRICE_WINDOW_MINUTES)
        book.ensure(start, end)
        return book.window_has_data(start, end)

    if not has(days[-1]):
        return None
    lo, hi = 0, len(days) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if has(days[mid]):
            hi = mid
        else:
            lo = mid + 1
    return days[lo]


def run_times(first_day: date, last_run: datetime) -> List[datetime]:
    """Minute 5 of every hour from first_day 02:05 UTC to last_run (inclusive)."""
    t = datetime(first_day.year, first_day.month, first_day.day, 2, RUN_MINUTE, tzinfo=timezone.utc)
    out = []
    while t <= last_run:
        out.append(t)
        t += timedelta(hours=1)
    return out


def last_run_before(fetched_at: datetime) -> datetime:
    """The last minute-5 run time that is not after the fetch."""
    t = fetched_at.astimezone(timezone.utc).replace(minute=RUN_MINUTE, second=0, microsecond=0)
    return t if t <= fetched_at else t - timedelta(hours=1)


# ------------------------------------------------------------------ scores ----

class ScoreCache:
    """Every model answer, one JSON line each, appended as it arrives. Failed attempts are
    kept for the spend figure but are not reused: a rerun asks the model again for them."""

    def __init__(self, path: str = SCORES_PATH):
        self.path = path
        self.hits: Dict[str, dict] = {}
        self.entries: List[dict] = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        e = json.loads(line)
                        self.entries.append(e)
                        if e.get("ok"):
                            self.hits[e["run_utc"]] = e

    def record(self, run_utc: str, score: Optional[scorer.Score], usage: scorer.Usage) -> None:
        entry = {"run_utc": run_utc, "ok": score is not None,
                 "score": ({"score": score.score, "confidence": score.confidence, "direction": score.direction,
                            "key_headlines": score.key_headlines, "new_information": score.new_information,
                            "reasoning": score.reasoning} if score is not None else None),
                 "usage": {"in": usage.input_tokens, "out": usage.output_tokens, "attempts": usage.attempts,
                           "error": redact(usage.error)[:200]}}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(redact(json.dumps(entry, ensure_ascii=False)) + "\n")
        self.entries.append(entry)
        if score is not None:
            self.hits[run_utc] = entry

    def spend_usd(self) -> float:
        return sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd
                   for e in self.entries)

    def usage_for(self, run_utc: str) -> scorer.Usage:
        u = self.hits[run_utc]["usage"]
        return scorer.Usage(input_tokens=u["in"], output_tokens=u["out"], attempts=u["attempts"])

    def score_for(self, run_utc: str) -> scorer.Score:
        s = self.hits[run_utc]["score"]
        return scorer.Score(score=int(s["score"]), confidence=s["confidence"], direction=s["direction"],
                            key_headlines=list(s["key_headlines"]), new_information=bool(s["new_information"]),
                            reasoning=s["reasoning"])


def make_score_fn(cache: ScoreCache, current: Dict[str, str], live_client=None, calls: Optional[RequestCounter] = None,
                  scorer_fn: Callable = scorer.score_news) -> Callable:
    """The score_fn handed to feed_b.run_once. A cached answer is replayed; otherwise the real
    scorer is called (when allowed and under the call cap), exactly as feed B calls it."""
    streak = {"failed": 0}

    def score_fn(headlines, recent, window_minutes=None):
        run_utc = current["run_utc"]
        if run_utc in cache.hits:
            return cache.score_for(run_utc), cache.usage_for(run_utc)
        if live_client is None or calls is None:
            raise StopSimulation("no model answer for %s and scoring is off" % run_utc)
        if calls.remaining < 2:        # one scoring may use two calls (a retry on bad JSON)
            raise StopSimulation("model call cap reached: %d of %d calls used" % (calls.used, calls.cap))
        scored, usage = scorer_fn(headlines, recent, client=live_client, window_minutes=window_minutes)
        cache.record(run_utc, scored, usage)
        streak["failed"] = 0 if scored is not None else streak["failed"] + 1
        if streak["failed"] >= MAX_FAILED_SCORES_IN_A_ROW:       # a dead key must not eat the call cap
            raise StopSimulation("scorer failed %d times in a row (%s)" % (streak["failed"], redact(usage.error)[:100]))
        return scored, usage
    return score_fn


class CountedClient:
    """Wraps an Anthropic client: the call is counted in a file BEFORE it is made."""

    def __init__(self, inner, counter: RequestCounter):
        self.messages = _CountedMessages(inner.messages, counter)


class _CountedMessages:
    def __init__(self, inner, counter: RequestCounter):
        self._inner, self._counter = inner, counter

    def create(self, **kwargs):
        self._counter.consume()
        return self._inner.create(**kwargs)


# ------------------------------------------------------------ the store ----

def cell(value) -> str:
    """How a value comes back from the sheet: text, booleans as TRUE / FALSE, None as blank."""
    if value is None:
        return ""
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    return str(value)


class SimStore:
    """feed B's store (src.feed_b.SheetStore) in memory. Rows read back as sheet text."""

    def __init__(self):
        self.main: List[dict] = []
        self.tabs: Dict[str, List[dict]] = {feed_b.SIGNALS_B: [], feed_b.HEADLINES_B: []}
        self.state: dict = {k: "" for k in feed_b.STATE_KEYS}

    def main_rows(self) -> List[dict]:
        return list(self.main)

    def rows(self, tab: str) -> List[dict]:
        return list(self.tabs.get(tab, []))

    def ensure_tabs(self) -> None:
        pass

    def append(self, tab: str, rows: Sequence[dict]) -> None:
        header = feed_b.SCHEMAS_B[tab]
        self.tabs.setdefault(tab, []).extend({c: cell(r.get(c)) for c in header} for r in rows)

    def known_hashes(self, count: int) -> List[str]:
        return [r["hash"] for r in self.tabs[feed_b.HEADLINES_B]][-count:]

    def get_state(self) -> dict:
        # The live lifetime request counter does not apply to a simulation: no request is made.
        return dict(self.state, requests_used="0")

    def set_state(self, state: dict) -> None:
        self.state = {k: cell(state.get(k)) for k in feed_b.STATE_KEYS}

    def write_table(self, tab: str, rows) -> None:
        pass


@contextmanager
def simulated_key():
    """feed B refuses to fetch without a key. The simulated API needs none, and the real key
    must not be reachable from the simulation, so it is replaced for the duration."""
    saved = os.environ.get(news_b.KEY_ENV)
    if saved:
        _HELD_SECRETS.append(saved)
    os.environ[news_b.KEY_ENV] = PLACEHOLDER_KEY
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(news_b.KEY_ENV, None)
        else:
            os.environ[news_b.KEY_ENV] = saved


def quote_for(book: PriceBook, run_dt: datetime) -> Tuple[str, str]:
    """(price, price_time_utc) as the live run logs them: the latest quote at or before the run,
    however old it is (a closed market logs the last quote)."""
    q = book.latest_at_or_before(run_dt)
    if q is None:
        return "", ""
    return repr(round(q[1], 4)), q[0].strftime("%Y-%m-%dT%H:%M:%S.000Z")


def main_row_for(run_dt: datetime, book: PriceBook) -> dict:
    chicago = rules.to_chicago(run_dt)
    price, price_time = quote_for(book, run_dt)
    row = {c: "" for c in SIGNALS_COLUMNS}
    row.update({"run_utc": run_dt.isoformat(), "run_chicago": chicago.isoformat(),
                "rules_version": config.RULES_VERSION, "market_open": rules.is_market_open(chicago),
                "brent_price": price, "price_time_utc": price_time})
    return {k: cell(v) for k, v in row.items()}


@dataclass
class SimResult:
    store: SimStore
    times: List[datetime]
    done: int = 0
    stopped: str = ""
    statuses: Dict[str, int] = field(default_factory=dict)
    sim_requests_per_run: List[int] = field(default_factory=list)
    cut_short_runs: int = 0
    api_errors: int = 0
    last_output: List[str] = field(default_factory=list)


def simulate(times: Sequence[datetime], api: SimApi, book: PriceBook, score_fn_factory: Callable,
             cache: ScoreCache, on_row: Optional[Callable] = None, deadline: Optional[float] = None) -> SimResult:
    """Run the LIVE feed B code once per simulated hour.

    src.feed_b.run_once does everything it does live: pick the row, compute the news window
    from the gap to the previous row (src.main.news_window_minutes), page the (simulated) API,
    keep articles published inside the window, dedupe against the earlier headlines, keep the
    newest 40, score with the context rows, apply src.rules.decide to its own position and
    write the row. Only the store, the API, the clock and the scorer are injected.
    """
    store = SimStore()
    result = SimResult(store=store, times=list(times))
    current: Dict[str, str] = {}
    score_fn = score_fn_factory(cache, current)
    with simulated_key():
        for rt in times:
            if deadline is not None and time.monotonic() > deadline:
                result.stopped = "runtime budget reached, rerun to continue"
                break
            try:
                book.ensure(rt - timedelta(minutes=PRICE_WINDOW_MINUTES), rt)
            except RequestCapExceeded as exc:
                result.stopped = str(exc)
                break
            row = main_row_for(rt, book)
            store.main.append(row)
            current["run_utc"] = row["run_utc"]
            api.now = rt
            api.calls_by_run = 0
            before = len(store.tabs[feed_b.SIGNALS_B])
            captured = io.StringIO()
            try:
                with redirect_stdout(captured):        # feed B prints four lines a run; keep the job log short
                    status = feed_b.run_once(store, now_utc=rt + timedelta(seconds=30), score_fn=score_fn,
                                             poster=api.poster)
            except StopSimulation as exc:
                store.main.pop()
                result.stopped = str(exc)
                break
            finally:
                result.last_output = captured.getvalue().splitlines()[-6:]
            result.statuses[status] = result.statuses.get(status, 0) + 1
            result.sim_requests_per_run.append(api.calls_by_run)
            if len(store.tabs[feed_b.SIGNALS_B]) == before:
                result.stopped = "run_once wrote no row at %s (status %s)" % (row["run_utc"], status)
                break
            note = store.tabs[feed_b.SIGNALS_B][-1]["notes"]
            if "window_cut_short" in note:
                result.cut_short_runs += 1
            if "newsapi_error" in note or "newsapi_no_key" in note:
                result.api_errors += 1
            result.done += 1
            if on_row:
                on_row(store)
    return result


# --------------------------------------------------------- finished rows ----

def load_daily(path: str = DAILY_PATH) -> List[Tuple[str, float]]:
    return context.load_daily_file(Path(path))


def add_context(rows: List[dict], daily: Sequence[Tuple[str, float]], meetings: Sequence[date]) -> None:
    """vol20_pct, ma200 and event_flags per row, rebuilt with the live code (src.context).

    Daily history: the committed FRED file (backtest/brent_daily.csv), keeping only closes dated
    before the row's UTC date, then the simulated log of earlier rows for later days, then this
    row's price: the same recipe as context.assemble. event_flags is a pure function of the clock
    and data/opec_meetings.csv."""
    for i, row in enumerate(rows):
        run_dt = outcomes.parse_utc(row["run_utc"])
        price = outcomes.to_float(row.get("brent_price"))
        daily_then = [(d, p) for d, p in daily if d < run_dt.date().isoformat()]
        logged = outcomes.build_price_series(rows[:i])
        series, _ = context.extend_daily_series(daily_then, logged, price, run_dt)
        metrics = context.daily_metrics(series, price)
        row["context_version"] = context.CONTEXT_VERSION
        row["vol20_pct"] = cell(metrics.get("vol20_pct"))
        row["ma200"] = cell(metrics.get("ma200"))
        row["event_flags"] = context.event_flags(run_dt, meetings)


def add_outcomes(rows: List[dict], points: Sequence[Tuple[datetime, float]]) -> None:
    """price_1h / 4h / 24h / 72h and the moves, by the live rule (src.outcomes): the nearest
    price within 20 minutes of the target, for a target that has already passed."""
    if not points:
        return
    now_utc = points[-1][0]
    keyed = [dict(r, _row=i) for i, r in enumerate(rows)]
    times = [p[0] for p in points]
    window = timedelta(minutes=config.OUTCOME_MATCH_WINDOW_MINUTES)
    for item in outcomes.pending_targets(keyed, now_utc):
        lo = bisect.bisect_left(times, item["target"] - window)
        hi = bisect.bisect_right(times, item["target"] + window)
        updates, _ = outcomes.resolve([item], points[lo:hi])
        for rownum, cells in updates.items():
            rows[rownum].update({k: cell(v) for k, v in cells.items()})


def finished_rows(store: SimStore, book: PriceBook, daily, meetings) -> List[dict]:
    rows = []
    for r in store.tabs[feed_b.SIGNALS_B]:
        row = {c: r.get(c, "") for c in SIGNALS_COLUMNS}
        rows.append(row)
    add_context(rows, daily, meetings)
    add_outcomes(rows, book.points)
    return rows


def write_rows(path: str, rows: Sequence[dict], columns: Sequence[str] = SIGNALS_COLUMNS) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: redact(r.get(c, "")) for c in columns})
    os.replace(tmp, path)


def write_headlines(path: str, store: SimStore) -> None:
    write_rows(path, store.tabs[feed_b.HEADLINES_B], feed_b.HEADLINES_B_SCHEMA)


# ================================================================ the report ====

def _f(x) -> Optional[float]:
    return outcomes.to_float(x)


def mean_or_none(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def max_drawdown_pct(path: Sequence[float]) -> float:
    peak, worst = None, 0.0
    for x in path:
        peak = x if peak is None or x > peak else peak
        if peak:
            worst = max(worst, (peak - x) / peak * 100.0)
    return worst


def bot_summary(bot: dict, race: List[dict], entry: dict) -> dict:
    """Standings entry plus the figures the report adds: worst trade and max drawdown (closed trades)."""
    from scripts import leaderboard
    trades, _position, _info = leaderboard.run_bot_full(bot, race)
    balance, path = leaderboard.STARTING_BALANCE, [leaderboard.STARTING_BALANCE]
    for t in trades:
        balance *= 1.0 + leaderboard.sized_pct(t) / 100.0
        path.append(balance)
    path.append(entry["balance_now"])
    pcts = [leaderboard.sized_pct(t) for t in trades]
    usd = [leaderboard.sized_usd(t) for t in trades]
    return {"entry": entry, "trades": trades, "worst_pct": min(pcts) if pcts else None,
            "worst_usd": min(usd) if usd else None, "max_dd": max_drawdown_pct(path)}


def luck_counts(bot: dict, race: List[dict], total_usd: float) -> Optional[Tuple[int, int]]:
    """(shifts that matched or beat the real total, shifts) by the existing circular shift test."""
    from scripts import leaderboard, replay
    totals = replay.shuffled_strategy(
        race, runner=lambda scratch: (leaderboard._sized_trades(leaderboard.run_bot(bot, scratch)[0]),))
    if not totals:
        return None
    return sum(1 for t in totals if t >= total_usd), len(totals)


def prediction_lines(rows: List[dict]) -> List[str]:
    from scripts import hypotheses
    out = []
    for horizon in ("1h", "4h", "24h"):
        for label, sample in (("all clean rows", hypotheses.clean_rows(rows, horizon)),
                              ("clean rows scored from fresh news only",
                               [r for r in hypotheses.clean_rows(rows, horizon) if r.get("score_source") == "live"])):
            data = hypotheses.paired(sample, "score", horizon, False)
            if len(data) < 30:
                out.append("  score vs next %-3s move, %-40s n=%d, too few to test" % (horizon, label, len(data)))
                continue
            xs, ys = [d[0] for d in data], [d[1] for d in data]
            r = stats.pearson(xs, ys)
            t = stats.circular_shift_test(xs, ys, rounds=2000) if r is not None else None
            if r is None or t is None:
                out.append("  score vs next %-3s move, %-40s n=%d, no variance" % (horizon, label, len(data)))
                continue
            out.append("  score vs next %-3s move, %-40s n=%-4d r=%+.3f  circular shift p=%.3f  %s"
                       % (horizon, label, len(data), r, t["p"], "SIGNAL" if t["p"] < 0.05 else "indistinguishable from chance"))
    return out


def validation_lines(rows: List[dict], sim_headlines: Sequence[dict], signals_b_path: str,
                     headlines_b_path: str, signals_path: str) -> List[str]:
    """Compare the rebuild with what feed B really logged for the same hours."""
    from scripts.pilot_archive_vs_live import title_overlap
    out: List[str] = []

    def load(path):
        if not os.path.exists(path):
            return []
        with open(path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    live = load(signals_b_path)
    live_by_hour = {r["run_utc"][:13]: r for r in live if r.get("run_utc")}
    pairs = []
    for r in rows:
        lr = live_by_hour.get(r["run_utc"][:13])
        if lr is None:
            continue
        a, b = _f(r.get("score")), _f(lr.get("score"))
        if a is None or b is None:
            continue
        pairs.append((r, lr, a, b))

    def stat_block(label, ps):
        if not ps:
            out.append("  %s: no pairs" % label)
            return
        a, b = [p[2] for p in ps], [p[3] for p in ps]
        d = [abs(x - y) for x, y in zip(a, b)]
        rr = stats.pearson(a, b)
        out.append("  %s: n=%d  Pearson r=%s  mean absolute difference=%.2f points  within 1 point=%.0f%%  within 2 points=%.0f%%  "
                   "mean score backtest %.2f, live %.2f"
                   % (label, len(ps), "n/a" if rr is None else "%+.3f" % rr, sum(d) / len(d),
                      100.0 * sum(x <= 1 for x in d) / len(d), 100.0 * sum(x <= 2 for x in d) / len(d),
                      sum(a) / len(a), sum(b) / len(b)))

    out.append("hours in both the backtest and live feed B (backup/signals_b.csv): %d of %d live rows"
               % (len({p[0]['run_utc'][:13] for p in pairs}), len(live)))
    stat_block("all hours with a score on both sides", pairs)
    stat_block("hours scored from fresh news on both sides (no carried scores)",
               [p for p in pairs if p[0].get("score_source") == "live" and p[1].get("score_source") == "live"])
    live_heads: Dict[str, List[dict]] = {}
    for h in load(headlines_b_path):
        live_heads.setdefault(h["run_utc"][:13], []).append(h)
    sim_heads: Dict[str, List[dict]] = {}
    for h in sim_headlines:
        sim_heads.setdefault(h["run_utc"][:13], []).append(h)
    hours = sorted(set(live_heads) & {r["run_utc"][:13] for r in rows})
    hash_share, fuzzy_share, back_share = [], [], []
    for hr in hours:
        lh, sh = live_heads[hr], sim_heads.get(hr, [])
        lset, sset = {h["hash"] for h in lh}, {h["hash"] for h in sh}
        hash_share.append(len(lset & sset) / len(lset))
        if sset:
            back_share.append(len(lset & sset) / len(sset))
        fz = title_overlap([h["title"] for h in lh], [h["title"] for h in sh])
        if fz is not None:
            fuzzy_share.append(fz)
    if hours:
        out.append("  headline overlap over %d hours that have live headlines: %.0f%% of the live headlines are also in the backtest "
                   "(same hash), %.0f%% by fuzzy title match; %.0f%% of the backtest headlines are also in the live set"
                   % (len(hours), 100 * mean_or_none(hash_share), 100 * mean_or_none(fuzzy_share),
                      100 * (mean_or_none(back_share) or 0.0)))
        lc = [len(live_heads[hr]) for hr in hours]
        sc = [len(sim_heads.get(hr, [])) for hr in hours]
        out.append("  average headlines per hour sent to the scorer: live %.1f, backtest %.1f" % (sum(lc) / len(lc), sum(sc) / len(sc)))
    else:
        out.append("  no hours with live headlines to compare")
    logged = load(signals_path)
    logged_by_hour: Dict[str, List[dict]] = {}
    for r in logged:
        logged_by_hour.setdefault(r["run_utc"][:13], []).append(r)
    diffs = []
    for r in rows:
        mine = _f(r.get("brent_price"))
        for lr in logged_by_hour.get(r["run_utc"][:13], []):
            theirs = _f(lr.get("brent_price"))
            if mine is not None and theirs is not None:
                diffs.append(abs(mine - theirs))
                break
    if diffs:
        out.append("  price sanity check against the price the main logger recorded in the same UTC hour: n=%d, mean absolute "
                   "difference $%.3f/bbl (the two are taken a few minutes apart, so some difference is expected)"
                   % (len(diffs), sum(diffs) / len(diffs)))
    else:
        out.append("  price sanity check: no hour has a price on both sides")
    return out


def build_report(result: SimResult, rows: List[dict], book: PriceBook, cache: ScoreCache, calls_used: int,
                 window: dict, sim_headlines: Sequence[dict] = (), headlines_path: str = "backup/headlines_b.csv",
                 signals_b_path: str = "backup/signals_b.csv", signals_path: str = "backup/signals.csv",
                 with_luck: bool = True) -> str:
    from scripts import leaderboard
    out: List[str] = []
    w = out.append
    n = len(rows)
    if not rows:
        return "FEED B 30 DAY BACKTEST\n\nNo rows were simulated yet: %s\n" % (result.stopped or "nothing to report")

    prices = [_f(r.get("brent_price")) for r in rows]
    priced = [p for p in prices if p is not None]
    open_rows = [r for r in rows if rules.is_market_open(rules.to_chicago(outcomes.parse_utc(r["run_utc"])))]
    zero = [r for r in rows if str(r.get("new_headline_count", "")).strip() == "0"]
    errors = [r for r in rows if r.get("action") == "error"]
    live_scored = [r for r in rows if r.get("score_source") == "live"]
    carried = [r for r in rows if r.get("score_source") == "carried"]
    scored_vals = [int(_f(r["score"])) for r in rows if _f(r.get("score")) is not None]
    table = leaderboard.standings(rows, with_luck=False)
    race = leaderboard.race_rows(rows)

    w("FEED B 30 DAY BACKTEST: what the six bots (and bots 7 to 16) would have done on feed B's NewsAPI.ai headlines")
    w("=" * 100)
    w("")
    w("IN PLAIN WORDS")
    plain_at = len(out)          # filled in at the end, once the standings are known
    base_bots = {b["key"]: b for b in table["bots"]}
    w("")
    w("WHAT WAS SIMULATED")
    w("period covered: %s to %s UTC" % (rows[0]["run_utc"][:16], rows[-1]["run_utc"][:16]))
    w("window file: first run %s, last run %s (last full hour before the headline fetch of %s)"
      % (window.get("first", "?"), window.get("last", "?"), window.get("fetched_at", "?")))
    w("hours simulated: %d" % n)
    w("hours with zero headlines (nothing new, score carried forward): %d" % len(zero))
    w("hours with the market open (CME calendar, as live): %d of %d" % (len(open_rows), n))
    w("hours scored from fresh news: %d; carried from an earlier hour: %d; scoring or news errors: %d" % (len(live_scored), len(carried), len(errors)))
    stale_open = [r for r in open_rows if (outcomes.quote_age_minutes(r) is None or outcomes.quote_age_minutes(r) > 30)]
    by_day: Dict[str, int] = {}
    for r in stale_open:
        by_day[r["run_utc"][:10]] = by_day.get(r["run_utc"][:10], 0) + 1
    w("market-open hours with no fresh price (quote missing or older than 30 minutes, so excluded from the prediction check): %d%s"
      % (len(stale_open), (" (" + ", ".join("%s: %d" % kv for kv in sorted(by_day.items())) + ")") if by_day else ""))
    empty = sorted(k for k, v in book.windows.items() if v["n"] == 0)
    w("OilPriceAPI hour windows that came back empty (a vendor gap, or a failed call): %d%s"
      % (len(empty), (", from %s to %s" % (empty[0][:16], empty[-1][:16])) if empty else ""))
    if scored_vals:
        w("score distribution (all rows with a score): mean %+.2f, min %d, max %d" % (sum(scored_vals) / len(scored_vals), min(scored_vals), max(scored_vals)))
        dist = {}
        for s in scored_vals:
            dist[s] = dist.get(s, 0) + 1
        w("  " + "  ".join("%+d:%d" % (k, dist[k]) for k in sorted(dist)))
        for label, vals in (("fresh news only", [int(_f(r['score'])) for r in live_scored if _f(r.get('score')) is not None]),):
            if vals:
                w("  %s: mean %+.2f, hours at +6 or above %d, at -6 or below %d (the entry bars)"
                  % (label, sum(vals) / len(vals), sum(v >= 6 for v in vals), sum(v <= -6 for v in vals)))
    w("simulated NewsAPI.ai requests per run (the live cap is 2): mean %.2f, max %d; runs cut short by that cap: %d"
      % (mean_or_none(result.sim_requests_per_run) or 0.0, max(result.sim_requests_per_run or [0]), result.cut_short_runs))
    w("")

    w("STANDINGS (replayed with the existing scripts.leaderboard code; rules, bots and costs untouched)")
    w("Each bot stakes its whole balance on each trade, costs are the spread, night spread and financing in src.rules.trade_pnl. "
      "Max drawdown is measured on the balance after each closed trade, and the open position at the end is marked at the last price.")
    hdr = "  %-46s %14s %7s %8s %12s %12s %s"
    w(hdr % ("bot", "100 USD is now", "trades", "winners", "worst trade", "max drawdown", "luck check (shifts that matched or beat it)"))
    summaries = {}
    luck = {}
    all_bots = [(b, e) for b, e in zip(leaderboard.BOTS, table["bots"])]
    c2 = table.get("cohort2", {})
    if c2.get("started"):
        all_bots += list(zip(leaderboard.NEW_BOTS, c2["bots"])) + [(leaderboard.REFERENCE_BOT, c2["reference"])]
    for bot, entry in all_bots:
        base_race = race if bot.get("cohort", 1) == 1 else leaderboard.cohort2_rows(rows)
        if bot["key"] == "wide_stop":
            w("  -- bots 7 to 16, each starting flat with 100 USD on the first simulated row, like the others --")
        s = bot_summary(bot, base_race, entry)
        summaries[bot["key"]] = s
        luck_text = ""
        if bot.get("calendar") or bot.get("trend_only"):
            luck_text = "n/a, reads no news"
        elif entry["trades"] == 0:
            luck_text = "no trades, nothing to test"
        elif not with_luck:
            luck_text = "skipped"
        else:
            lc = luck_counts(bot, base_race, entry["total_usd"])
            if lc:
                luck[bot["key"]] = lc
                luck_text = "%d of %d shifts matched or beat it (p=%.3f)%s" % (
                    lc[0], lc[1], (lc[0] + 1) / (lc[1] + 1),
                    "" if entry["trades"] >= leaderboard.MIN_TRADES_FOR_LUCK else "; only %d trade%s, weak evidence" % (entry["trades"], "" if entry["trades"] == 1 else "s"))
            else:
                luck_text = "too few rows to shift"
        label = "Reference: Bot 1 rules, same rows" if bot.get("reference") else entry["label"]
        w(hdr % (label[:46], "%.2f" % entry["balance_now"], entry["trades"], entry["winners"],
                 "%+.2f%%" % s["worst_pct"] if s["worst_pct"] is not None else "-", "%.1f%%" % s["max_dd"], luck_text))

    b = table.get("benchmark") or {}
    if b.get("first_price"):
        path = [p for p in priced]
        w(hdr % ("Buy and hold", "%.2f" % b["balance_now"], "-", "-", "-", "%.1f%%" % max_drawdown_pct(path),
                 "Brent %.2f -> %.2f (%+.2f%%)" % (b["first_price"], b["last_price"], b["pct"])))
    if c2.get("started"):
        w("")
        w("Missing input decisions for bots 7 to 16 (decisions where a context input was unavailable and that one feature was skipped): "
          + ", ".join("%s %d" % (e["label"].split(":")[0], e["missing_input_decisions"]) for e in c2["bots"]))
    w("")
    w("Trade counts are small, so one trade moves a balance a lot. With 16 bots, some will look good or bad by luck alone. "
      "A bot is only worth believing if it also beats most of the circular shifts.")
    w("")

    w("DOES THE SCORE PREDICT THE PRICE? (market open rows, fresh quote, market open at the horizon; the clean sample from scripts/hypotheses.py)")
    # Forward moves that span a contract roll are put on one contract basis first (src/rolls.py).
    pred_lines = prediction_lines(rolls.adjust_rows(rows))
    out.extend(pred_lines)
    w("")

    w("VALIDATION AGAINST LIVE FEED B (is the rebuild faithful?)")
    out.extend(validation_lines(rows, sim_headlines, signals_b_path, headlines_path, signals_path))
    w("")

    w("HOW THIS SIMULATION DIFFERS FROM LIVE (read before trusting any number)")
    for line in DIFFERENCES:
        w("  - " + line)
    w("")

    w("THE TRADES (closed trades, per unit, before sizing; a bot whose trades are identical to an earlier bot's is not repeated)")
    shown = {}
    for bot, entry in all_bots:
        sm = summaries[bot["key"]]
        sig = [(t["entry_utc"], t["exit_utc"], t["side"]) for t in sm["trades"]]
        if not sm["trades"] and not entry.get("open"):
            continue
        twin = next((k for k, v in shown.items() if v == sig), None)
        shown[bot["key"]] = sig
        if twin and sig:
            w("  %s: same trades as %s" % (entry["label"], summaries[twin]["entry"]["label"]))
            continue
        w("  %s: %d closed trade%s%s" % (entry["label"], len(sm["trades"]), "" if len(sm["trades"]) == 1 else "s",
                                       ", then still open: %s from %s" % (entry["open"]["side"], entry["open"]["entry_price"]) if entry.get("open") else ""))
        for t in sm["trades"][:12]:
            w("      %-5s in %s at %.2f, out %s at %.2f (%s), %+.2f%%"
              % (t["side"], str(t["entry_utc"])[:16], t["entry_price"] or 0.0, str(t["exit_utc"])[:16], t["exit_price"] or 0.0,
                 t["reason"], t["pnl_pct"]))
        if len(sm["trades"]) > 12:
            w("      ... and %d more" % (len(sm["trades"]) - 12))
    w("")

    w("COST AND REQUESTS")
    w("NewsAPI.ai requests used to bank the headlines: %s of %d (backtest/feedb_archive/requests_used.txt)"
      % (RequestCounter(REQUESTS_PATH, MAX_REQUESTS).used, MAX_REQUESTS))
    w("OilPriceAPI requests used: %d of %d" % (book.counter.used, book.counter.cap))
    w("model calls used: %d of %d; model spend from the scorer's usage figures: $%.2f (%d answers cached, %d failed answers)"
      % (calls_used, MAX_MODEL_CALLS, cache.spend_usd(), len(cache.hits), sum(1 for e in cache.entries if not e["ok"])))
    # ---- the plain words, from the numbers above
    plain: List[str] = []
    vals = [int(_f(r["score"])) for r in rows if _f(r.get("score")) is not None]
    n_bar = sum(1 for v in vals if abs(v) >= config.ENTRY_LONG_SCORE)
    n_bar4 = sum(1 for v in vals if abs(v) >= 4)
    bench = table.get("benchmark") or {}
    originals = table["bots"]
    plain.append("This replays the live feed B pipeline (the real src/feed_b.py code) over %d hours of banked NewsAPI.ai headlines, %s to %s, as if it had "
                 "run every hour. It is a simulation, not a record of trades. Every bot starts with 100 USD on the first simulated row."
                 % (n, rows[0]["run_utc"][:10], rows[-1]["run_utc"][:10]))
    if bench.get("first_price"):
        plain.append("Over the same hours Brent moved from %.2f to %.2f (%+.1f%%), so buy and hold ended on %.2f USD after a worst fall of %.1f%%."
                     % (bench["first_price"], bench["last_price"], bench["pct"], bench["balance_now"], max_drawdown_pct(priced)))
    plain.append("The model's scores were mild: they ran from %+d to %+d with a mean of %+.2f, and reached the +6 / -6 entry bar in only %d of %d hours "
                 "(%d hours reached +4 / -4). So the original rules (Bot 1, 2 and 6) made %s trade(s) in a month, and the lower bar (Bot 3, 4) %s."
                 % (min(vals), max(vals), sum(vals) / len(vals), n_bar, len(vals), n_bar4,
                    "/".join(str(base_bots[k]["trades"]) for k in ("original", "hold_longer", "opposite")),
                    "/".join(str(base_bots[k]["trades"]) for k in ("lower_bar", "lower_bar_hold"))))
    made = [e for e in originals if e["balance_now"] > 100.0]
    plain.append("Of the 6 original bots, %d finished above 100 USD and %d below: %s."
                 % (len(made), len(originals) - len(made),
                    "; ".join("%s %.2f" % (e["label"].split(":")[0], e["balance_now"]) for e in originals)))
    if c2.get("started"):
        c2e = c2["bots"]
        plain.append("Of bots 7 to 16, %d finished above 100 USD: %s."
                     % (sum(1 for e in c2e if e["balance_now"] > 100.0),
                        "; ".join("%s %.2f" % (e["label"].split(":")[0], e["balance_now"]) for e in c2e)))
    if bench.get("balance_now"):
        beat = [e["label"].split(":")[0] for e in originals + (c2.get("bots") or []) if e["balance_now"] > bench["balance_now"]]
        plain.append("%d of %d bots finished ahead of buy and hold (%s), mostly by staying out of a falling market, which is not the same as reading news well."
                     % (len(beat), len(originals) + len(c2.get("bots") or []), ", ".join(beat) or "none"))
    few = max(e["trades"] for e in originals + (c2.get("bots") or []) if e["key"] not in ("calendar", "trend_only"))
    plain.append("The luck check needs at least %d trades to mean much; the most any news reading bot made was %d, so no bot's result here can be told "
                 "apart from luck." % (leaderboard.MIN_TRADES_FOR_LUCK, few) if few < leaderboard.MIN_TRADES_FOR_LUCK else
                 "Read the luck check column: a bot is only interesting if few shifts of its own scores match or beat it.")
    plain.append("The score did not predict the next move: see the prediction section (correlations near zero, none significant against the circular shift test)."
                 if all("SIGNAL" not in l for l in pred_lines) else
                 "At least one prediction test came out as a SIGNAL against the circular shift test: see the prediction section, and remember several tests were run.")
    if result.stopped:
        plain.append("THIS RUN IS INCOMPLETE: %s. Rows simulated: %d of %d planned." % (result.stopped, result.done, len(result.times)))
    out[plain_at:plain_at] = plain
    return redact("\n".join(out)) + "\n"


DIFFERENCES = [
    "Index time. A simulated run at hh:05:00 sees only articles whose index time (dateTime) is at or before that moment. A live run fetches "
    "about a minute after its main row's time and can see slightly more.",
    "Run times. Simulated runs are exactly hh:05:00. Live runs land at an irregular minute, so the live windows and the gaps between rows differ a little.",
    "Request limit. The live run makes at most 2 NewsAPI.ai requests (200 articles). The simulation goes through the same code and the same limit, "
    "against an API rebuilt from the banked day files, so it is applied here too; runs it cut short are counted above.",
    "Banked data. The archive holds what the API returned when it was fetched (December 1), not what it would have returned at the time. "
    "Articles can be re-dated or dropped later; the source filter is the live one (endSourceRankPercentile 30), whose ranks are today's.",
    "Prices. Live logs the latest OilPriceAPI quote at run time. The backtest uses the latest point of the OilPriceAPI history at or before run time, "
    "from one hour windows. The API only keeps a limited history, so the simulation starts where prices exist, not on the first banked day.",
    "Forward moves. Computed from the same history with the live rule (nearest price within 20 minutes), not from the runs' own logged prices.",
    "Context for bots 7 to 16. ma200 and vol20_pct come from the committed daily FRED file for closes before the run date and from the simulated "
    "price log after it; live used FRED with its publication lag. event_flags is exact. Rows carry context_version c1.",
    "Scores. The same model, prompt and effort, but a model is not deterministic: a live row and its rebuild can differ by a point or two with identical headlines.",
    "Context rows. As live, each hour is scored with the previous 24 simulated rows. Early hours therefore have a shorter history than live rows did.",
    "Positions. Feed B's paper position is carried by the same code, but the rows have no trade ledger; the standings come from replaying the rows, as for live.",
    "Two run history issues are not modelled: dropped GitHub runs (the simulation has every hour) and API outages.",
]


# ================================================================ the runners ====

def read_window(path: str = WINDOW_PATH) -> dict:
    out: dict = {}
    try:
        for line in open(path, encoding="utf-8"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                out[k] = v
    except OSError:
        pass
    return out


def write_window(window: dict, path: str = WINDOW_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for k in ("first", "last", "fetched_at", "history_floor_day"):
            if k in window:
                fh.write("%s=%s\n" % (k, window[k]))


def real_price_fetcher(start: datetime, end: datetime):
    from src.price import fetch_brent_range
    time.sleep(0.4)
    return fetch_brent_range(start, end)


def plan_window(book: PriceBook, archive_dir: str = ARCHIVE_DIR, path: str = WINDOW_PATH) -> Optional[dict]:
    """First and last simulated run, fixed on the first score run so a rerun continues the same plan."""
    window = read_window(path)
    if window.get("first") and window.get("last"):
        return window
    fetched, first_banked = archive_end(archive_dir), first_archive_day(archive_dir)
    if fetched is None or first_banked is None:
        return None
    floor = find_history_floor(book, first_banked, fetched.date())
    if floor is None:
        return None
    window = {"first": datetime(floor.year, floor.month, floor.day, 2, RUN_MINUTE, tzinfo=timezone.utc).isoformat(),
              "last": last_run_before(fetched).isoformat(), "fetched_at": fetched.isoformat(),
              "history_floor_day": floor.isoformat()}
    write_window(window, path)
    return window


def run_window_times(window: dict) -> List[datetime]:
    first = outcomes.parse_utc(window["first"])
    return run_times(first.date(), outcomes.parse_utc(window["last"]))


def fetch_forward_windows(book: PriceBook, last_run: datetime, now: Optional[datetime] = None) -> None:
    """Hour windows after the last run, up to 72 hours or now, so the last rows get their forward moves."""
    now = now or datetime.now(timezone.utc)
    t = last_run + timedelta(hours=1)
    while t <= min(now, last_run + timedelta(hours=72)):
        book.ensure(t - timedelta(minutes=PRICE_WINDOW_MINUTES), t)
        t += timedelta(hours=1)


def _finish(result: SimResult, book: PriceBook, cache: ScoreCache, calls: RequestCounter, window: dict,
            api: SimApi, full: bool, with_luck: bool) -> int:
    daily = load_daily()
    meetings = context.load_opec_dates()
    rows = finished_rows(result.store, book, daily, meetings)
    write_rows(ROWS_PATH, rows)
    say("rows written: %d of %d planned%s" % (len(rows), len(result.times),
                                               ("; stopped: %s" % result.stopped) if result.stopped else ""))
    if full:
        write_headlines(HEADLINES_OUT_PATH, result.store)
        text = build_report(result, rows, book, cache, calls.used, window,
                            sim_headlines=result.store.tabs[feed_b.HEADLINES_B], with_luck=with_luck)
        with open(REPORT_PATH, "w", encoding="utf-8") as fh:
            fh.write(text)
        say("report written: %s (%d lines)" % (REPORT_PATH, text.count("\n")))
    return 0


def run_score() -> int:
    """Price, simulate and score. Resumable: cached model answers and price windows are never asked for again."""
    book = PriceBook(fetcher=real_price_fetcher if os.environ.get("OILPRICE_API_KEY", "").strip() else None)
    if book.fetcher is None:
        say("NO KEY: OILPRICE_API_KEY is not set, only cached prices can be used")
    cache = ScoreCache()
    calls = RequestCounter(CALLS_PATH, MAX_MODEL_CALLS, "model call")
    client = None
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        client = CountedClient(scorer._client(), calls)
    else:
        say("NO KEY: ANTHROPIC_API_KEY is not set, only cached model answers can be used")
    try:
        window = plan_window(book)
        if window is None:
            say("cannot plan the window: no archive, or no price history reaches the banked days")
            return 0
        times = run_window_times(window)
        fetch_forward_windows(book, times[-1])
    except RequestCapExceeded as exc:
        say(str(exc))
        return 0
    say("plan: %d runs from %s to %s; prices requests used %d of %d; model calls used %d of %d; answers cached %d"
        % (len(times), window["first"][:16], window["last"][:16], book.counter.used, book.counter.cap,
           calls.used, calls.cap, len(cache.hits)))
    api = SimApi(load_archive())
    progress = {"n": 0}

    def on_row(store: SimStore) -> None:
        progress["n"] += 1
        write_rows(ROWS_PATH, store.tabs[feed_b.SIGNALS_B])          # saved after every row
        if progress["n"] % 50 == 0:
            say("  simulated %d of %d hours, model calls %d, spend $%.2f"
                % (progress["n"], len(times), calls.used, cache.spend_usd()))

    result = simulate(times, api, book, lambda c, cur: make_score_fn(c, cur, client, calls), cache, on_row=on_row,
                      deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60)
    say("simulation: %d of %d hours, statuses %s, model calls %d of %d, spend $%.2f%s"
        % (result.done, len(times), result.statuses, calls.used, calls.cap, cache.spend_usd(),
           ("; stopped: %s" % result.stopped) if result.stopped else ""))
    return _finish(result, book, cache, calls, window, api, full=False, with_luck=False)


def run_report(with_luck: bool = True) -> int:
    """Rebuild everything from the saved files (no network) and write the report."""
    book = PriceBook(offline=True)
    cache = ScoreCache()
    calls = RequestCounter(CALLS_PATH, MAX_MODEL_CALLS, "model call")
    window = read_window()
    if not window.get("first"):
        say("no plan yet (backtest/feedb_30d_window.txt): run mode score first")
        return 0
    times = run_window_times(window)
    api = SimApi(load_archive())
    result = simulate(times, api, book, lambda c, cur: make_score_fn(c, cur, None, None), cache)
    return _finish(result, book, cache, calls, window, api, full=True, with_luck=with_luck)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--fetch-only", action="store_true", help="bank the headlines and stop")
    p.add_argument("--probe-prices", action="store_true", help="about 12 OilPriceAPI requests: how far back is history")
    p.add_argument("--score", action="store_true", help="price, simulate and score (resumable)")
    p.add_argument("--report", action="store_true", help="rebuild standings and the report from the saved files")
    a = p.parse_args(argv)
    if a.probe_prices:
        return run_price_probe()
    if a.fetch_only:
        return run_fetch()
    if a.score:
        return run_score()
    if a.report:
        return run_report()
    say("nothing to do: use --fetch-only, --score or --report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
