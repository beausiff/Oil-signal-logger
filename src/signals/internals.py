"""Input 2 and 4b: market internals and the free tanker freight proxy.

Sources, all keyless, all reachable from GitHub Actions on 2026-12-11:
* FRED fredgraph.csv  (OVXCLS, DCOILBRENTEU, DCOILWTICO, VIXCLS): daily, free. A value dated D
  is published on D+1, so it is treated as known from D+1 14:00 UTC (see KNOWN_LAG_HOURS).
  FRED is also reachable from the dev sandbox.
* Yahoo Finance chart API (query1.finance.yahoo.com/v8/finance/chart/<sym>): free, no key,
  unofficial and can change or rate limit without notice. Hourly bars back 730 days: ^OVX
  (hourly OVX), BZ=F and CL=F front month, tanker equities FRO DHT STNG TNK (a free proxy
  for tanker rates), ^VIX, DX-Y.NYB, GC=F. A bar is known when it ends (bar start + 1h).
  Equity bars exist only while the US market is open (13:30 to 20:00 UTC).
* CFTC Commitments of Traders, Socrata API publicreporting.cftc.gov dataset 72hh-3qpy
  (disaggregated futures only): NYMEX Brent last day (06765T) and WTI (067651) managed money.
  Positions are as of Tuesday and published Friday 15:30 ET (about 20:30 UTC): known from then.
* ICE Futures Europe Brent COT: https://www.ice.com/publicdocs/futures/COTHist2026.csv, same
  timing, the exchange where Brent actually trades.
* Brent front vs second month: no free official curve. Proxy from Yahoo single contract
  tickers (BZ=F minus the next contract) when they exist, see SPREAD_TICKERS. Otherwise
  marked unavailable. OilPriceAPI lists BRENT_FUTURES and BRENT_FUTURES_CONTINUOUS but the
  hourly logger deliberately does not spend that key's quota.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import common
from .common import from_unix, http_get, iso, parse_utc, to_float

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_SERIES = ["OVXCLS", "DCOILBRENTEU", "DCOILWTICO", "VIXCLS"]
KNOWN_LAG_HOURS = 38.0        # value dated D (00:00) is usable from D+1 14:00 UTC

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
YAHOO_SYMBOLS = {
    "^OVX": "ovx_intraday", "BZ=F": "brent_front", "CL=F": "wti_front", "^VIX": "vix",
    "DX-Y.NYB": "dollar", "GC=F": "gold",
    "FRO": "tanker_FRO", "DHT": "tanker_DHT", "STNG": "tanker_STNG", "TNK": "tanker_TNK",
}
# Brent single contract tickers for the curve proxy; checked at run time, absent ones are skipped.
SPREAD_TICKERS = ["BZG27.NYM", "BZH27.NYM", "BZJ27.NYM"]

CFTC_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
CFTC_CODES = {"06765T": "brent_nymex", "067651": "wti_nymex"}
ICE_COT_URL = "https://www.ice.com/publicdocs/futures/COTHist{year}.csv"


# ------------------------------------------------------------------ fred --

def parse_fred_csv(text: str) -> List[Tuple[datetime, float]]:
    out = []
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    for rec in reader:
        if len(rec) < 2:
            continue
        d = parse_utc(rec[0])
        v = to_float(rec[1])
        if d is not None and v is not None:
            out.append((d, v))
    return out


def fetch_fred(series: str, start: str = "2026-09-01", get: Callable = http_get) -> List[Tuple[datetime, float]]:
    r = get(FRED_URL, params={"id": series, "cosd": start}, timeout=40)
    return parse_fred_csv(r.text) if r.ok else []


def fred_known_at(obs_date: datetime) -> datetime:
    return obs_date + timedelta(hours=KNOWN_LAG_HOURS)


# ----------------------------------------------------------------- yahoo --

def parse_yahoo_chart(payload) -> List[Tuple[datetime, float]]:
    """(bar start, close) pairs; None closes (no trade) are dropped."""
    try:
        res = payload["chart"]["result"][0]
        stamps = res["timestamp"]
        closes = res["indicators"]["quote"][0]["close"]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for t, c in zip(stamps, closes):
        if c is None:
            continue
        out.append((from_unix(t), float(c)))
    return out


def fetch_yahoo(symbol: str, start: datetime, end: datetime, interval: str = "60m",
                get: Callable = http_get) -> List[Tuple[datetime, float]]:
    r = get(YAHOO_URL.format(sym=symbol.replace("^", "%5E")),
            params={"interval": interval, "period1": int(start.timestamp()), "period2": int(end.timestamp())})
    return parse_yahoo_chart(r.json()) if r.ok else []


def bar_known_at(bar_start: datetime, interval_minutes: int = 60) -> datetime:
    return bar_start + timedelta(minutes=interval_minutes)


def latest_yahoo(symbol: str, now: datetime, get: Callable = http_get) -> Optional[Tuple[datetime, float]]:
    """Latest COMPLETED hourly bar at `now`."""
    pts = fetch_yahoo(symbol, now - timedelta(days=5), now, get=get)
    done = [(t, v) for t, v in pts if bar_known_at(t) <= now]
    return done[-1] if done else None


# ------------------------------------------------------------------ cftc --

def parse_cftc_json(payload) -> List[dict]:
    out = []
    for r in payload if isinstance(payload, list) else []:
        d = parse_utc(r.get("report_date_as_yyyy_mm_dd"))
        lo, sh = to_float(r.get("m_money_positions_long_all")), to_float(r.get("m_money_positions_short_all"))
        if d is None or lo is None or sh is None:
            continue
        out.append({"report_date": d, "market": r.get("market_and_exchange_names", ""), "code": (r.get("cftc_contract_market_code") or "").strip(),
                    "mm_long": lo, "mm_short": sh, "mm_net": lo - sh, "oi": to_float(r.get("open_interest_all"))})
    return sorted(out, key=lambda x: x["report_date"])


def cot_known_at(report_date: datetime) -> datetime:
    """Tuesday positions, published Friday 15:30 US Eastern: 20:30 UTC covers both EST and EDT."""
    return report_date + timedelta(days=3, hours=20, minutes=30)


def fetch_cftc(code: str, start: str = "2026-08-01", get: Callable = http_get) -> List[dict]:
    r = get(CFTC_URL, params={"$where": f"cftc_contract_market_code='{code}' AND report_date_as_yyyy_mm_dd >= '{start}'",
                              "$order": "report_date_as_yyyy_mm_dd", "$limit": 200})
    return parse_cftc_json(r.json()) if r.ok else []


def parse_ice_cot(text: str, name_filter: Tuple[str, ...] = ("BRENT",)) -> List[dict]:
    """Rows of the ICE Europe COT history whose market name mentions a filter word; managed money columns."""
    out = []
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿").lstrip("ï»¿")))
    for rec in reader:
        name = (rec.get("Market_and_Exchange_Names") or "").upper()
        if not any(w in name for w in name_filter):
            continue
        d = parse_utc(rec.get("As_of_Date_Form_MM/DD/YYYY") and _mdy(rec["As_of_Date_Form_MM/DD/YYYY"]))
        lo, sh = to_float(rec.get("M_Money_Positions_Long_All")), to_float(rec.get("M_Money_Positions_Short_All"))
        if d is None or lo is None or sh is None:
            continue
        out.append({"report_date": d, "market": rec.get("Market_and_Exchange_Names", ""), "code": (rec.get("CFTC_Contract_Market_Code") or "").strip(),
                    "mm_long": lo, "mm_short": sh, "mm_net": lo - sh, "oi": to_float(rec.get("Open_Interest_All"))})
    return sorted(out, key=lambda x: x["report_date"])


def _mdy(text: str) -> Optional[str]:
    try:
        m, d, y = text.strip().split("/")
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    except ValueError:
        return None


def fetch_ice_cot(year: int, get: Callable = http_get) -> List[dict]:
    r = get(ICE_COT_URL.format(year=year), max_bytes=6_000_000, timeout=40)
    return parse_ice_cot(r.text) if r.ok else []


# ---------------------------------------------------------------- hourly --

def collect(now: datetime, get: Callable = http_get) -> List[dict]:
    """Latest known value of each internal. Rows carry as_of (the time the value pertains to)."""
    rows: List[dict] = []
    # Daily FRED: the newest observation that would already be published.
    for series in FRED_SERIES:
        pts = fetch_fred(series, (now - timedelta(days=20)).strftime("%Y-%m-%d"), get)
        known = [(d, v) for d, v in pts if fred_known_at(d) <= now]
        if known:
            d, v = known[-1]
            rows.append(common.row(now, f"fred:{series}", v, d, "fred", "daily, published next day"))
    # Spread from FRED: WTI minus Brent (spot), both published with the same lag.
    wti = {d: v for d, v in fetch_fred("DCOILWTICO", (now - timedelta(days=10)).strftime("%Y-%m-%d"), get)}
    brt = {d: v for d, v in fetch_fred("DCOILBRENTEU", (now - timedelta(days=10)).strftime("%Y-%m-%d"), get)}
    both = sorted(d for d in wti if d in brt and fred_known_at(d) <= now)
    if both:
        d = both[-1]
        rows.append(common.row(now, "spread:wti_minus_brent_spot", round(wti[d] - brt[d], 4), d, "fred", "EIA daily spot via FRED"))
    # Hourly Yahoo bars.
    bars: Dict[str, Tuple[datetime, float]] = {}
    for sym, name in YAHOO_SYMBOLS.items():
        last = latest_yahoo(sym, now, get)
        if last:
            bars[sym] = last
            rows.append(common.row(now, f"yf:{name}", round(last[1], 4), bar_known_at(last[0]), "yahoo", sym))
    # Curve proxy: front continuous minus the first contract ticker that answers.
    if "BZ=F" in bars:
        for sym in SPREAD_TICKERS:
            nxt = latest_yahoo(sym, now, get)
            if nxt and abs((nxt[0] - bars["BZ=F"][0]).total_seconds()) <= 3 * 3600:
                rows.append(common.row(now, "spread:brent_front_minus_" + sym.split(".")[0], round(bars["BZ=F"][1] - nxt[1], 4),
                                       bar_known_at(nxt[0]), "yahoo", "BZ=F minus " + sym + " (continuous roll can distort)"))
                break
    # Weekly COT: only the newest report already published.
    for code, name in CFTC_CODES.items():
        reps = [r for r in fetch_cftc(code, (now - timedelta(days=45)).strftime("%Y-%m-%d"), get) if cot_known_at(r["report_date"]) <= now]
        if reps:
            r = reps[-1]
            rows.append(common.row(now, f"cot:{name}:mm_net", r["mm_net"], r["report_date"], "cftc", f"long={r['mm_long']:.0f} short={r['mm_short']:.0f}"))
    ice = [r for r in fetch_ice_cot(now.year, get) if "BRENT" in r["market"].upper() and cot_known_at(r["report_date"]) <= now]
    if ice:
        top = max(ice, key=lambda r: (r["report_date"], r["oi"] or 0))
        rows.append(common.row(now, "cot:ice_brent:mm_net", top["mm_net"], top["report_date"], "ice", top["market"][:60]))
    return rows


# ---------------------------------------------------------- OilPriceAPI --

OILPRICE_LATEST = "https://api.oilpriceapi.com/v1/prices/latest"
OILPRICE_MIN_REMAINING = 3000       # never spend the key's monthly quota below this (the hourly bot shares it)


def next_contract_code(code: str) -> Optional[str]:
    """BRENT_FUTURES_2027_02 -> BRENT_FUTURES_2027_03 (rolls the year after month 12)."""
    import re
    m = re.match(r"^(.*_)(\d{4})_(\d{2})$", code or "")
    if not m:
        return None
    y, mo = int(m.group(2)), int(m.group(3))
    mo += 1
    if mo > 12:
        y, mo = y + 1, 1
    return f"{m.group(1)}{y:04d}_{mo:02d}"


def oilprice_curve(now: datetime, get: Callable = http_get) -> List[dict]:
    """Brent front and second contract from OilPriceAPI with the existing key (two requests an hour, skipped
    when the key's remaining monthly calls fall below OILPRICE_MIN_REMAINING). No key, no rows."""
    import os
    key = os.environ.get("OILPRICE_API_KEY", "")
    if not key:
        return []
    hdr = {"Authorization": f"Token {key}"}
    r1 = get(OILPRICE_LATEST, params={"by_code": "BRENT_FUTURES"}, headers=hdr)
    d1 = (r1.json() or {}).get("data") if r1.ok else None
    if not isinstance(d1, dict) or to_float(d1.get("price")) is None:
        return []
    try:
        remaining = float(r1.headers.get("x-ratelimit-remaining", r1.headers.get("X-RateLimit-Remaining", "nan")))
    except ValueError:
        remaining = float("nan")
    front = to_float(d1["price"])
    when = parse_utc(d1.get("updated_at") or d1.get("created_at")) or now
    rows = [common.row(now, "oilprice:brent_front", front, when, "oilpriceapi", str(d1.get("code", "")))]
    nxt = next_contract_code(str(d1.get("code", "")))
    if nxt and not (remaining == remaining and remaining < OILPRICE_MIN_REMAINING):
        r2 = get(OILPRICE_LATEST, params={"by_code": nxt}, headers=hdr)
        d2 = (r2.json() or {}).get("data") if r2.ok else None
        if isinstance(d2, dict) and to_float(d2.get("price")) is not None:
            second = to_float(d2["price"])
            rows.append(common.row(now, "oilprice:brent_second", second, parse_utc(d2.get("updated_at")) or now, "oilpriceapi", nxt))
            rows.append(common.row(now, "spread:brent_front_minus_second_oilprice", round(front - second, 4), when, "oilpriceapi", f"{d1.get('code')} minus {nxt}"))
    if remaining == remaining:
        rows.append(common.row(now, "oilprice:quota_remaining", remaining, now, "oilpriceapi", "monthly calls left on the shared key"))
    return rows
