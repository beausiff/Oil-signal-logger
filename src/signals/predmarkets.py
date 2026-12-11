"""Input 1: prediction markets (Polymarket and Kalshi) tied to oil drivers.

Source, cost, latency, reachability (measured from GitHub Actions, 2026-12-11):
* Polymarket gamma API  https://gamma-api.polymarket.com  public, no key, free, reachable.
  Gives the current Yes probability (outcomePrices) for any market, open or closed.
  The old CLOB price history endpoint was retired (HTTP 410); history now lives at
  https://data-api.polymarket.com/v2/prices-history (see poly_history).
* Kalshi public market data  https://api.elections.kalshi.com/trade-api/v2  public, no key,
  free, reachable. Hourly candlesticks per market for history.
Latency: the probability is the market's own last price, so it is as fresh as the last trade
(minutes on liquid markets, hours on thin ones). Thin markets move on one trade: the log keeps
volume so thin ones can be dropped in the test.

Discovery matches question text against oil driver keywords and writes data/edge/markets.csv.
The tracked list only ever grows (a market that closed stays in it, flagged inactive), so
the hourly log has no holes.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import common
from .common import Resp, from_unix, http_get, iso, parse_utc, to_float

GAMMA = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
MARKETS_PATH = common.EDGE_DIR / "markets.csv"      # csv: the repo .gitignore drops *.json
MARKET_COLUMNS = ["src", "id", "token", "series", "event", "slug", "theme", "question", "volume", "end", "active", "updated_utc"]

SEARCH_QUERIES = ["iran", "hormuz", "ceasefire", "israel", "netanyahu", "war powers", "opec",
                  "crude oil", "brent", "oil price", "iran strike", "iran deal", "khamenei",
                  "strait of hormuz", "houthi", "saudi", "gulf"]

# A market is kept only when it names a STRONG oil driver, or a WEAK regional word together with a war word.
STRONG = re.compile(r"\b(iran|iranian|tehran|hormuz|khamenei|persian gulf|opec|brent|wti|crude|oil price|price of oil|"
                    r"oil prices|war powers|houthi|houthis|netanyahu|kharg|barrel)\b", re.I)
WEAK = re.compile(r"\b(israel|israeli|saudi|gaza|lebanon|hezbollah|yemen|iraq|syria|oil|sanction|sanctions)\b", re.I)
WAR_WORD = re.compile(r"\b(war|ceasefire|cease-fire|strike|strikes|attack|invade|invasion|missile|nuclear|regime|"
                      r"prime minister|election|peace|military|troops|tanker|embargo)\b", re.I)
# Obvious noise that shares a word (sports, golf "gulf", esports).
NOISE = re.compile(r"\b(nba|nfl|nhl|mlb|ncaa|premier league|counter-strike|cs2|valorant|dota|league of legends|"
                   r"oilers|oil kings|world series|super bowl|o/u|spread:|fifa|world cup|eurovision|lol:|esports)\b", re.I)
# Caps for NEW additions per (source, theme), highest volume first. The tracked list never loses a market.
THEME_CAP = {"other_mideast": 8, "oil_price": 14, "israel_leadership": 10, "iran_regime": 6}
DEFAULT_CAP = 14

THEMES: List[Tuple[str, re.Pattern]] = [
    ("hormuz", re.compile(r"hormuz|shipping lane|tanker", re.I)),
    ("opec", re.compile(r"\bopec\b", re.I)),
    ("oil_price", re.compile(r"\b(brent|wti|crude|oil)\b.*(\$|price|above|below|hit|reach|settle|close|high|low)|"
                             r"(price|above|below|hit|reach).*\b(brent|wti|crude|oil)\b", re.I)),
    ("war_powers", re.compile(r"war powers|congress.*(iran|authoriz)|authori[sz]ation for use of military", re.I)),
    ("us_strikes_iran", re.compile(r"(u\.?s\.?|united states|trump|america).*(strike|attack|bomb|military)|"
                                   r"(strike|attack|bomb).*iran", re.I)),
    ("israel_leadership", re.compile(r"netanyahu|knesset|israeli (election|prime)|prime minister of israel|bennett|lapid", re.I)),
    ("iran_regime", re.compile(r"khamenei|supreme leader|regime", re.I)),
    ("iran_war_end", re.compile(r"cease-?fire|peace|end.*war|war.*end|deal|agreement|negotiat|talks|truce", re.I)),
    ("other_mideast", re.compile(r"houthi|yemen|saudi|iraq|syria|lebanon|hezbollah|gaza", re.I)),
]


def classify(text: str) -> Optional[str]:
    if not text or NOISE.search(text):
        return None
    if not (STRONG.search(text) or (WEAK.search(text) and WAR_WORD.search(text))):
        return None
    for name, pat in THEMES:
        if pat.search(text):
            return name
    return "other_mideast"


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            out = json.loads(value)
            return out if isinstance(out, list) else []
        except ValueError:
            return []
    return []


def yes_index(outcomes: Sequence) -> int:
    for i, o in enumerate(outcomes):
        if str(o).strip().lower() == "yes":
            return i
    return 0


# ---------------------------------------------------------- polymarket --

def parse_poly_market(m: dict, event_title: str = "") -> Optional[dict]:
    """One gamma market dict -> a tracked entry, or None when it is not oil relevant or has no tokens."""
    question = m.get("question") or ""
    text = f"{question} {event_title}".strip()
    theme = classify(text)
    if theme is None:
        return None
    outcomes = _json_list(m.get("outcomes"))
    tokens = _json_list(m.get("clobTokenIds"))
    if not tokens:
        return None
    idx = yes_index(outcomes) if outcomes else 0
    if idx >= len(tokens):
        idx = 0
    prices = [to_float(x) for x in _json_list(m.get("outcomePrices"))]
    return {
        "src": "polymarket", "id": str(m.get("id")), "token": str(tokens[idx]), "slug": m.get("slug") or "",
        "question": question[:200], "event": event_title[:120], "theme": theme,
        "volume": to_float(m.get("volumeNum") if m.get("volumeNum") is not None else m.get("volume")) or 0.0,
        "end": m.get("endDate") or m.get("endDateIso") or "",
        "active": bool(m.get("active")) and not bool(m.get("closed")),
        "prob": prices[idx] if idx < len(prices) else None,
    }


def discover_polymarket(get: Callable = http_get, counter: Optional[common.RequestCounter] = None,
                        queries: Sequence[str] = SEARCH_QUERIES, pages: int = 2) -> List[dict]:
    found: Dict[str, dict] = {}
    for q in queries:
        for page in range(1, pages + 1):
            if counter is not None and not counter.consume("polymarket"):
                return list(found.values())
            r = get(f"{GAMMA}/public-search", params={"q": q, "limit_per_type": 50, "page": page, "keep_closed_markets": 1})
            data = r.json() if r.ok else None
            if not isinstance(data, dict):
                break
            events = data.get("events") or []
            for ev in events:
                for m in ev.get("markets") or []:
                    entry = parse_poly_market(m, ev.get("title") or "")
                    if entry:
                        found.setdefault(entry["id"], entry)
            if len(events) < 50:
                break
    return list(found.values())


def poly_prices(ids: Sequence[str], get: Callable = http_get, chunk: int = 20) -> Dict[str, dict]:
    """Current Yes probability and volume per market id, batched through gamma."""
    out: Dict[str, dict] = {}
    ids = list(ids)
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        r = get(f"{GAMMA}/markets", params={"id": part, "limit": len(part)})
        data = r.json() if r.ok else None
        if not isinstance(data, list):
            continue
        for m in data:
            outcomes = _json_list(m.get("outcomes"))
            prices = [to_float(x) for x in _json_list(m.get("outcomePrices"))]
            idx = yes_index(outcomes) if outcomes else 0
            if idx < len(prices) and prices[idx] is not None:
                out[str(m.get("id"))] = {"prob": prices[idx], "volume": to_float(m.get("volumeNum")) or to_float(m.get("volume")),
                                         "closed": bool(m.get("closed"))}
    return out


def parse_poly_history(payload) -> List[Tuple[datetime, float]]:
    """Accept {"history":[{"t":..,"p":..}]}, a bare list of such dicts, or a list of [t, p] pairs."""
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("history") or payload.get("data") or payload.get("prices") or []
    out: List[Tuple[datetime, float]] = []
    for item in rows if isinstance(rows, list) else []:
        t = p = None
        if isinstance(item, dict):
            t, p = item.get("t", item.get("timestamp")), item.get("p", item.get("price"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            t, p = item[0], item[1]
        p = to_float(p)
        try:
            t = float(t)
        except (TypeError, ValueError):
            continue
        if p is None:
            continue
        if t > 1e12:
            t /= 1000.0
        out.append((from_unix(t), p))
    return sorted(out)


HISTORY_VARIANTS = [
    # documented 2026-12 spelling: token_id, start, end (unix seconds), bucket_seconds; answer {"data":[{"timestamp","price"}]}
    lambda tok, a, b, fid: (f"{DATA_API}/v2/prices-history", {"token_id": tok, "start": a, "end": b, "bucket_seconds": fid * 60}),
    lambda tok, a, b, fid: (f"{DATA_API}/v2/prices-history", {"token_id": tok, "interval": "max", "bucket_seconds": fid * 60}),
]


def poly_history(token: str, start: datetime, end: datetime, get: Callable = http_get, fidelity: int = 60,
                 variant: Optional[List[int]] = None, log: Optional[List[str]] = None) -> List[Tuple[datetime, float]]:
    """Hourly points for one token. Tries the request spellings in order and remembers the one that worked
    in `variant` (a one element list the caller keeps across markets)."""
    order = list(range(len(HISTORY_VARIANTS)))
    if variant and variant[0] is not None:
        order = [variant[0]]
    for i in order:
        url, params = HISTORY_VARIANTS[i](token, int(start.timestamp()), int(end.timestamp()), fidelity)
        r = get(url, params=params)
        if log is not None:
            log.append(f"variant {i} status={r.status} bytes={len(r.text)} {r.text[:120]!r}" if not r.ok else f"variant {i} status={r.status} bytes={len(r.text)}")
        data = r.json() if r.ok else None
        pts = parse_poly_history(data) if data is not None else []
        if pts:
            if variant is not None:
                variant[:] = [i]
            return [(t, p) for t, p in pts if start <= t <= end]
    return []


# --------------------------------------------------------------- kalshi --

def _dollars(d: Optional[dict], *names) -> Optional[float]:
    if not isinstance(d, dict):
        return None
    for n in names:
        v = to_float(d.get(n))
        if v is not None:
            return v
    return None


def kalshi_prob(m: dict) -> Optional[float]:
    """Yes probability from a market dict: last trade, else the bid/ask midpoint. Handles the
    dollar string fields (0.12) and the older cent integers (12)."""
    last = to_float(m.get("last_price_dollars"))
    if last is None and to_float(m.get("last_price")) is not None:
        last = to_float(m.get("last_price")) / 100.0
    bid = to_float(m.get("yes_bid_dollars"))
    ask = to_float(m.get("yes_ask_dollars"))
    if bid is None and to_float(m.get("yes_bid")) is not None:
        bid = to_float(m.get("yes_bid")) / 100.0
    if ask is None and to_float(m.get("yes_ask")) is not None:
        ask = to_float(m.get("yes_ask")) / 100.0
    if bid is not None and ask is not None and ask > 0:
        mid = (bid + ask) / 2.0
        return mid if last is None or abs(ask - bid) < 0.5 else last
    return last


def parse_kalshi_event(ev: dict) -> List[dict]:
    out = []
    title = ev.get("title") or ""
    for m in ev.get("markets") or []:
        text = " ".join(str(x) for x in (title, m.get("title"), m.get("yes_sub_title"), ev.get("event_ticker")) if x)
        theme = classify(text)
        if theme is None:
            continue
        out.append({"src": "kalshi", "id": m.get("ticker"), "series": ev.get("series_ticker") or "",
                    "event": ev.get("event_ticker") or "", "question": (m.get("title") or title)[:200] +
                    (f" [{m.get('yes_sub_title')}]" if m.get("yes_sub_title") else ""),
                    "theme": theme, "volume": to_float(m.get("volume_fp") or m.get("volume")) or 0.0,
                    "end": m.get("close_time") or "", "active": m.get("status") in ("active", "open"),
                    "prob": kalshi_prob(m)})
    return out


SHORT_LIVED = re.compile(r"15 ?min|\bminutes?\b|hourly|every hour|intraday|\b(daily|weekly)\b", re.I)


def kalshi_series_candidates(series: Sequence[dict]) -> List[dict]:
    """Series whose title, ticker or tags name an oil driver, minus the 15 minute / hourly price series
    (they settle before an hourly signal could use them)."""
    out = []
    for sr in series:
        ticker = str(sr.get("ticker") or "")
        text = " ".join([str(sr.get("title") or ""), ticker, " ".join(str(t) for t in (sr.get("tags") or []))])
        if SHORT_LIVED.search(text) or re.search(r"(15M|MIN|HOUR|HOURLY)$", ticker) or str(sr.get("frequency", "")).lower() in ("fifteen_min", "hourly", "daily"):
            continue
        if classify(text):
            out.append(sr)
    return out


def discover_kalshi(get: Callable = http_get, counter: Optional[common.RequestCounter] = None,
                    max_series: int = 90) -> Tuple[List[dict], int]:
    """Find oil driver markets through the series listing (one 12 MB request), then each matching series' events
    with nested markets (open and settled together). Returns (markets, series scanned)."""
    if counter is not None and not counter.consume("kalshi"):
        return [], 0
    r = get(f"{KALSHI}/series", max_bytes=30_000_000, timeout=90)
    data = r.json() if r.ok else None
    series = data.get("series") if isinstance(data, dict) else None
    if not isinstance(series, list):
        return [], 0
    cands = kalshi_series_candidates(series)[:max_series]
    found: Dict[str, dict] = {}
    for sr in cands:
        if counter is not None and not counter.consume("kalshi"):
            break
        r = get(f"{KALSHI}/events", params={"series_ticker": sr.get("ticker"), "with_nested_markets": "true", "limit": 200})
        d = r.json() if r.ok else None
        for ev in (d or {}).get("events", []) if isinstance(d, dict) else []:
            ev.setdefault("series_ticker", sr.get("ticker"))
            for entry in parse_kalshi_event(ev):
                found.setdefault(entry["id"], entry)
    return list(found.values()), len(series)


def kalshi_prices(tickers: Sequence[str], get: Callable = http_get, chunk: int = 50) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    tickers = list(tickers)
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        r = get(f"{KALSHI}/markets", params={"tickers": ",".join(part), "limit": len(part)})
        data = r.json() if r.ok else None
        if not isinstance(data, dict):
            continue
        for m in data.get("markets") or []:
            p = kalshi_prob(m)
            if p is not None:
                out[m.get("ticker")] = {"prob": p, "volume": to_float(m.get("volume_fp") or m.get("volume")),
                                        "closed": m.get("status") not in ("active", "open")}
    return out


def parse_kalshi_candles(payload) -> List[Tuple[datetime, float]]:
    """Hourly (period end time, Yes probability). A period with no trade has a null price: fall back to the bid/ask midpoint."""
    out = []
    for c in (payload or {}).get("candlesticks", []) if isinstance(payload, dict) else []:
        t = to_float(c.get("end_period_ts"))
        if t is None:
            continue
        p = _dollars(c.get("price"), "close_dollars")
        if p is None and isinstance(c.get("price"), dict) and to_float(c["price"].get("close")) is not None:
            p = to_float(c["price"]["close"]) / 100.0
        if p is None:
            bid = _dollars(c.get("yes_bid"), "close_dollars")
            ask = _dollars(c.get("yes_ask"), "close_dollars")
            if bid is not None and ask is not None:
                p = (bid + ask) / 2.0
        if p is not None:
            out.append((from_unix(t), p))
    return sorted(out)


def kalshi_history(series: str, ticker: str, start: datetime, end: datetime, get: Callable = http_get,
                   log: Optional[List[str]] = None) -> List[Tuple[datetime, float]]:
    params = {"start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()), "period_interval": 60}
    r = get(f"{KALSHI}/series/{series}/markets/{ticker}/candlesticks", params=params)
    if log is not None:
        log.append(f"{ticker} status={r.status} bytes={len(r.text)}")
    pts = parse_kalshi_candles(r.json()) if r.ok else []
    if not pts:
        r = get(f"{KALSHI}/historical/markets/{ticker}/candlesticks", params=params)
        if log is not None:
            log.append(f"{ticker} historical status={r.status} bytes={len(r.text)}")
        pts = parse_kalshi_candles(r.json()) if r.ok else []
    return pts


# -------------------------------------------------------- tracked list --

def load_tracked(path: Path = MARKETS_PATH) -> List[dict]:
    out = []
    for rec in common.read_csv(Path(path)):
        rec["volume"] = to_float(rec.get("volume")) or 0.0
        rec["active"] = str(rec.get("active")).strip().lower() in ("1", "true", "yes")
        out.append(rec)
    return out


def tracked_updated(path: Path = MARKETS_PATH) -> Optional[datetime]:
    stamps = [parse_utc(r.get("updated_utc")) for r in common.read_csv(Path(path))]
    stamps = [s for s in stamps if s]
    return max(stamps) if stamps else None


def save_tracked(markets: List[dict], path: Path = MARKETS_PATH, now: Optional[datetime] = None) -> None:
    stamp = iso(now or datetime.now(timezone.utc))
    common.write_csv(Path(path), MARKET_COLUMNS,
                     ({**m, "active": "yes" if m.get("active") else "no", "updated_utc": stamp} for m in markets))


def merge_tracked(old: List[dict], new: List[dict], min_volume: float = 5000.0) -> List[dict]:
    """The list only grows. Existing markets are refreshed; a NEW market is added when it is liquid
    enough (or already closed, for history) and its (source, theme) is under its cap, highest volume first."""
    by_key = {(m["src"], m["id"]): dict(m) for m in old}
    counts: Dict[Tuple[str, str], int] = {}
    for m in by_key.values():
        counts[(m["src"], m["theme"])] = counts.get((m["src"], m["theme"]), 0) + 1
    fresh = []
    for m in new:
        key = (m["src"], m["id"])
        if key in by_key:
            by_key[key].update({k: m[k] for k in ("volume", "active", "end", "question", "theme") if k in m})
        else:
            fresh.append(m)
    for m in sorted(fresh, key=lambda m: -(m.get("volume") or 0)):
        key, tk = (m["src"], m["id"]), (m["src"], m["theme"])
        if m.get("active") and (m.get("volume") or 0) < min_volume:
            continue
        if counts.get(tk, 0) >= THEME_CAP.get(m["theme"], DEFAULT_CAP):
            continue
        by_key[key] = dict(m)
        counts[tk] = counts.get(tk, 0) + 1
    return [m for _, m in sorted(by_key.items())]


def rediscover(now: datetime, get: Callable = http_get, path: Path = MARKETS_PATH, max_age_hours: float = 24.0) -> List[dict]:
    """Refresh the tracked list at most once per `max_age_hours`; always returns the list in force."""
    old = load_tracked(path)
    last = tracked_updated(path)
    if last is not None and (now - last) < timedelta(hours=max_age_hours):
        return old
    counter = common.RequestCounter(cap=10_000)
    new = discover_polymarket(get, counter)
    k, _ = discover_kalshi(get, counter)
    if not new and not k:
        return old
    merged = merge_tracked(old, new + k)
    save_tracked(merged, path, now)
    return merged


# -------------------------------------------------------------- hourly --

def collect(now: datetime, get: Callable = http_get, tracked: Optional[List[dict]] = None) -> List[dict]:
    """Log rows for every tracked market that is still live (or just closed)."""
    tracked = tracked if tracked is not None else load_tracked()
    rows: List[dict] = []
    poly = [m for m in tracked if m["src"] == "polymarket" and m.get("active")]
    kal = [m for m in tracked if m["src"] == "kalshi" and m.get("active")]
    for m_id, d in poly_prices([m["id"] for m in poly], get).items():
        rows.append(common.row(now, f"pm:poly:{m_id}", round(d["prob"], 4), now, "polymarket",
                               f"vol={d['volume']}" if d.get("volume") is not None else ""))
    for t, d in kalshi_prices([m["id"] for m in kal], get).items():
        rows.append(common.row(now, f"pm:kalshi:{t}", round(d["prob"], 4), now, "kalshi",
                               f"vol={d['volume']}" if d.get("volume") is not None else ""))
    return rows
