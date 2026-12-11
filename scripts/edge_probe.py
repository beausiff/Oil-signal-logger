"""Reachability probe for every Bot 18 "Edge" source, run from GitHub Actions (the sandbox
cannot reach most hosts). Writes backtest/edge_probe.txt (status, bytes, seconds, first
bytes) and a truncated copy of each answer under data/edge/probe/ so the parsers can be
written against what the sources really return. Keyless GETs only, about 60 requests in all.
The one keyed call (OilPriceAPI commodity list) sends the key in a header and never prints it.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.signals import common

OUT = common.ROOT / "backtest" / "edge_probe.txt"
SAMPLES = common.EDGE_DIR / "probe"
HEAD = 700


def targets(now: datetime):
    t1 = int((now - timedelta(days=45)).timestamp())
    t2 = int(now.timestamp())
    yield "polymarket", "gamma_markets", "https://gamma-api.polymarket.com/markets", {"limit": 3, "active": "true", "closed": "false", "order": "volume24hr", "ascending": "false"}, None
    yield "polymarket", "gamma_search_iran", "https://gamma-api.polymarket.com/public-search", {"q": "iran", "limit_per_type": 5, "keep_closed_markets": 1}, None
    yield "polymarket", "gamma_closed_nov", "https://gamma-api.polymarket.com/markets", {"limit": 3, "closed": "true", "end_date_min": "2026-11-01T00:00:00Z", "order": "volume", "ascending": "false"}, None
    yield "kalshi", "events_open", "https://api.elections.kalshi.com/trade-api/v2/events", {"status": "open", "with_nested_markets": "true", "limit": 3}, None
    yield "kalshi", "markets_open", "https://api.elections.kalshi.com/trade-api/v2/markets", {"status": "open", "limit": 3}, None
    yield "kalshi", "markets_settled_nov", "https://api.elections.kalshi.com/trade-api/v2/markets", {"status": "settled", "min_close_ts": 1793577600, "limit": 3}, None
    yield "fred", "ovx", "https://fred.stlouisfed.org/graph/fredgraph.csv", {"id": "OVXCLS", "cosd": "2026-11-20"}, None
    yield "cftc", "disagg_futures_brent", "https://publicreporting.cftc.gov/resource/72hh-3qpy.json", {"$limit": 3, "$where": "market_and_exchange_names like '%BRENT%'", "$order": "report_date_as_yyyy_mm_dd DESC"}, None
    yield "cftc", "disagg_futures_crude", "https://publicreporting.cftc.gov/resource/72hh-3qpy.json", {"$limit": 5, "$where": "market_and_exchange_names like '%CRUDE%' AND report_date_as_yyyy_mm_dd > '2026-11-15'", "$select": "report_date_as_yyyy_mm_dd,market_and_exchange_names,cftc_contract_market_code,m_money_positions_long_all,m_money_positions_short_all,open_interest_all"}, None
    yield "ice_cot", "ice_cot_hist_2026", "https://www.ice.com/publicdocs/futures/COTHist2026.csv", None, None
    yield "yahoo", "BZ=F", "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F", {"interval": "60m", "period1": t1, "period2": t2}, None
    yield "yahoo", "FRO", "https://query1.finance.yahoo.com/v8/finance/chart/FRO", {"interval": "60m", "period1": t1, "period2": t2}, None
    yield "yahoo", "OVX", "https://query1.finance.yahoo.com/v8/finance/chart/%5EOVX", {"interval": "60m", "period1": t1, "period2": t2}, None
    yield "yahoo", "BZ_second_month", "https://query1.finance.yahoo.com/v8/finance/chart/BZF27.NYM", {"interval": "1d", "range": "5d"}, None
    yield "stooq", "fro_daily", "https://stooq.com/q/d/l/", {"s": "fro.us", "i": "d"}, None
    yield "adsb", "adsb.lol_mil", "https://api.adsb.lol/v2/mil", None, None
    yield "adsb", "airplanes.live_mil", "https://api.airplanes.live/v2/mil", None, None
    yield "adsb", "opensky_gulf", "https://opensky-network.org/api/states/all", {"lamin": 22, "lomin": 44, "lamax": 31, "lomax": 60}, None
    yield "airspace", "easa_czib", "https://www.easa.europa.eu/en/domains/air-operations/czibs", None, None
    yield "airspace", "safeairspace", "https://safeairspace.net/", None, None
    yield "airspace", "faa_notam_api", "https://external-api.faa.gov/notamapi/v1/notams", {"icaoLocation": "OIIX"}, None
    yield "shipping", "jwc", "https://www.lmalloyds.com/LMA/Underwriting/Marine/Joint_War_Committee/LMA/Underwriting/Marine/Joint_War_Committee.aspx", None, None
    yield "shipping", "ukmto_incidents", "https://www.ukmto.org/recent-incidents", None, None
    yield "shipping", "jmic", "https://www.cusnc.navy.mil/Maritime-Security/JMIC/", None, None
    for name, url in FAST_FEEDS:
        yield "fast", name, url, None, None


FAST_FEEDS = [
    ("timesofisrael", "https://www.timesofisrael.com/feed/"),
    ("jpost_headlines", "https://www.jpost.com/rss/rssfeedsheadlines.aspx"),
    ("jpost_front", "https://www.jpost.com/rss/rssfeedsfrontpage.aspx"),
    ("presstv", "https://www.presstv.ir/rss.xml"),
    ("irna_en", "https://en.irna.ir/rss"),
    ("tasnim_en", "https://www.tasnimnews.com/en/rss/feed/0/7/0/all-stories"),
    ("mehr_en", "https://en.mehrnews.com/rss"),
    ("whitehouse_briefings", "https://www.whitehouse.gov/briefings-statements/feed/"),
    ("whitehouse_actions", "https://www.whitehouse.gov/presidential-actions/feed/"),
    ("truth_archive", "https://trumpstruth.org/feed"),
    ("centcom", "https://www.centcom.mil/RSS/"),
]


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text)[:HEAD]


def round3(lines: list, now: datetime) -> None:
    """Polymarket history request spelling and the Kalshi series listing."""
    lines += ["", "=== round 3 ==="]
    r = common.http_get("https://gamma-api.polymarket.com/public-search", params={"q": "iran", "limit_per_type": 5, "keep_closed_markets": 1})
    tok = None
    try:
        for ev in r.json()["events"]:
            for m in ev["markets"]:
                if m.get("clobTokenIds"):
                    tok = json.loads(m["clobTokenIds"])[0]
                    break
            if tok:
                break
    except Exception:  # noqa: BLE001
        pass
    base = "https://data-api.polymarket.com/v2/prices-history"
    a, b = int((now - timedelta(days=40)).timestamp()), int(now.timestamp())
    tries = [{}, {"market": tok}, {"token_id": tok}, {"token_id": tok, "startTs": a, "endTs": b, "fidelity": 60},
             {"token_id": tok, "start_ts": a, "end_ts": b, "fidelity": 60}, {"token_id": tok, "interval": "max", "fidelity": 60},
             {"token_id": tok, "interval": "1m", "fidelity": 60}, {"token_id": tok, "start": a, "end": b, "interval": "1h"}]
    for params in tries:
        r = common.http_get(base, params=params)
        shown = {k: ("<token>" if v == tok else v) for k, v in params.items()}
        lines.append(f"[poly data-api] {shown}: status={r.status} bytes={len(r.text)} {clean(r.text)[:500]}")
    r = common.http_get("https://api.elections.kalshi.com/trade-api/v2/series", max_bytes=12_000_000, timeout=60)
    lines.append(f"[kalshi series] status={r.status} bytes={len(r.text)} {clean(r.text)[:300]}")
    try:
        ser = r.json().get("series", [])
        lines.append(f"    series count={len(ser)} keys={sorted(ser[0].keys()) if ser else '-'}")
        hits = [x for x in ser if re.search(r"iran|hormuz|oil|brent|crude|opec|israel|netanyahu|war powers|ceasefire", json.dumps(x), re.I)]
        lines.append(f"    matching series={len(hits)}: " + "; ".join(f"{x.get('ticker')}:{(x.get('title') or '')[:40]}" for x in hits[:60]))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"    series parse failed {exc}")
    r = common.http_get("https://api.elections.kalshi.com/trade-api/v2/events", params={"series_ticker": "KXWTIMAX", "with_nested_markets": "true", "limit": 5})
    lines.append(f"[kalshi events by series, no status] status={r.status} bytes={len(r.text)} events={len((r.json() or {}).get('events', [])) if r.ok else '-'}")


def snippets(text: str, pattern: str, width: int = 400, limit: int = 4) -> list:
    out = []
    for m in re.finditer(pattern, text, flags=re.I):
        a = max(0, m.start() - width // 4)
        out.append(re.sub(r"\s+", " ", text[a:a + width]))
        if len(out) >= limit:
            break
    return out


def round2(lines: list, now: datetime) -> None:
    """Second look: what the pages and feeds look like inside, so the parsers can be written."""
    import feedparser
    from src.signals import aviation

    lines += ["", "=== round 2 ==="]
    for url in ("https://docs.polymarket.com/market-data/prices-order-books", "https://docs.polymarket.com/market-data/prices-order-books.md"):
        r = common.http_get(url, max_bytes=200_000)
        lines.append(f"[polymarket docs] {url}: status={r.status} bytes={len(r.text)}")
        for sn in snippets(r.text, r"prices-history|startTs|fidelity", 700, 3):
            lines.append("    " + sn)
    key = os.environ.get("OILPRICE_API_KEY", "")
    if key:
        hdr = {"Authorization": f"Token {key}"}
        r = common.http_get("https://api.oilpriceapi.com/v1/commodities", headers=hdr)
        codes = sorted(set(re.findall(r'"code"\s*:\s*"([A-Z0-9_]+)"', r.text)))
        (SAMPLES / "oilpriceapi_codes.txt").write_text("\n".join(codes))
        lines.append("[oilpriceapi] codes matching tanker/freight/war/spread/curve: " + ", ".join(c for c in codes if re.search(r"TANKER|VLCC|FREIGHT|WAR|SPREAD|CURVE|M2|SECOND|BALTIC|BDTI|BCTI|HORMUZ|INSUR", c))[:1500])
        for code in ("BRENT_FUTURES", "BRENT_FUTURES_CONTINUOUS", "WTI_FUTURES"):
            r = common.http_get("https://api.oilpriceapi.com/v1/prices/latest", params={"by_code": code}, headers=hdr)
            rl = {k: v for k, v in r.headers.items() if "limit" in k.lower() or "remaining" in k.lower() or "quota" in k.lower()}
            lines.append(f"[oilpriceapi] latest {code}: status={r.status} {clean(r.text)[:350]} ratelimit_headers={rl}")
    r = common.http_get("https://www.ice.com/publicdocs/futures/COTHist2026.csv", max_bytes=6_000_000)
    names = sorted({m.group(1) for m in re.finditer(r"^[^\n,]*?([A-Za-z][^,\n]*(?:BRENT|WTI|CRUDE)[^,\n]*),", r.text, flags=re.I | re.M)})
    lines.append(f"[ice cot] bytes={len(r.text)} brent/wti/crude market names: " + "; ".join(n.strip('"')[:70] for n in names[:25]))
    for name, url, pat in (("easa_czib", "https://www.easa.europa.eu/en/domains/air-operations/czibs", r"CZIB[ -]*20"),
                           ("safeairspace", "https://safeairspace.net/", r"iran|api|json|ajax"),
                           ("ukmto", "https://www.ukmto.org/recent-incidents", r"__NEXT_DATA__|/api/|incidentId|\"incidents\""),
                           ("jwc", "https://www.lmalloyds.com/LMA/Underwriting/Marine/Joint_War_Committee/LMA/Underwriting/Marine/Joint_War_Committee.aspx", r"JWLA|listed areas|circular")):
        r = common.http_get(url, max_bytes=900_000)
        lines.append(f"[{name}] status={r.status} bytes={len(r.text)}")
        sn = snippets(r.text, pat, 600, 4)
        (SAMPLES / f"round2_{name}.txt").write_text("\n\n".join(snippets(r.text, pat, 1500, 8)))
        for x in sn:
            lines.append("    " + x[:600])
    # ADS-B: coverage over the Gulf from the military feed and a point query
    r = common.http_get("https://api.adsb.lol/v2/mil", max_bytes=3_000_000)
    ac = (r.json() or {}).get("ac", []) if r.ok else []
    summary = aviation.summarize(ac)
    lines.append(f"[adsb.lol /v2/mil] status={r.status} aircraft worldwide={len(ac)} regions={summary}")
    types = {}
    for a in ac:
        types[a.get("t")] = types.get(a.get("t"), 0) + 1
    lines.append("    type counts: " + ", ".join(f"{k}={v}" for k, v in sorted(types.items(), key=lambda kv: -kv[1])[:40]))
    for lat, lon, name in ((26.0, 52.0, "gulf"), (32.0, 35.0, "levant"), (33.0, 44.0, "iraq")):
        r = common.http_get(f"https://api.adsb.lol/v2/point/{lat}/{lon}/250")
        d = r.json() or {} if r.ok else {}
        lines.append(f"[adsb.lol point {name}] status={r.status} total={d.get('total')} mil_flagged={sum(1 for a in d.get('ac', []) if (a.get('dbFlags') or 0) & 1)}")
    # Fast feeds: how fresh, how many items
    for name, url in FAST_FEEDS + [("presstv_nowww", "https://presstv.ir/rss.xml"), ("aljazeera", "https://www.aljazeera.com/xml/rss/all.xml")]:
        r = common.http_get(url, max_bytes=2_000_000)
        if not r.ok:
            lines.append(f"[feed {name}] status={r.status} error={r.error[:100]}")
            continue
        fp = feedparser.parse(r.text)
        dates = [common.parse_utc(e.get("published") or e.get("updated")) for e in fp.entries]
        dates = [d for d in dates if d]
        newest = max(dates) if dates else None
        lines.append(f"[feed {name}] items={len(fp.entries)} with dates={len(dates)} newest={common.iso(newest) if newest else '-'} age_h={((now - newest).total_seconds() / 3600 if newest else float('nan')):.1f} oldest={common.iso(min(dates)) if dates else '-'}")


def round4(lines: list, now: datetime) -> None:
    """UKMTO, JWC, Safe Airspace feeds, and OilPriceAPI per contract codes."""
    lines += ["", "=== round 4 ==="]
    r = common.http_get("https://www.ukmto.org/recent-incidents", max_bytes=900_000)
    html = r.text
    chunks = sorted(set(re.findall(r'/_next/static/[A-Za-z0-9_/.\-]+\.js', html)))
    lines.append(f"[ukmto] page status={r.status} bytes={len(html)} next chunks={len(chunks)}")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    nd = m.group(1) if m else ""
    lines.append(f"    __NEXT_DATA__ bytes={len(nd)}; strings with incident/api/warning: " + "; ".join(sorted(set(re.findall(r'"([^"]{3,80}(?:ncident|/api|arning|dvisor)[^"]{0,60})"', nd)))[:25]))
    apis = set()
    for ch in chunks[:14]:
        c = common.http_get("https://www.ukmto.org" + ch, max_bytes=1_500_000)
        for a in re.findall(r'["\'`](/?(?:api|graphql|sitecore/api)[A-Za-z0-9_/.\-?=&{}$]{2,80})["\'`]', c.text):
            apis.add(a)
        for a in re.findall(r'https://[A-Za-z0-9.\-]*ukmto[A-Za-z0-9./_\-?=&]{0,100}', c.text):
            if "api" in a.lower() or "incident" in a.lower():
                apis.add(a)
    lines.append("    api like strings in chunks: " + "; ".join(sorted(apis)[:40]))
    for url in ("https://www.ukmto.org/api/incidents", "https://www.ukmto.org/api/recent-incidents", "https://www.ukmto.org/feed", "https://www.ukmto.org/rss"):
        c = common.http_get(url)
        lines.append(f"[ukmto try] {url}: status={c.status} bytes={len(c.text)} {clean(c.text)[:200]}")
    r = common.http_get("https://www.lmalloyds.com/LMA/Underwriting/Marine/Joint_War_Committee/LMA/Underwriting/Marine/Joint_War_Committee.aspx", max_bytes=900_000)
    links = re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([^<]{4,120})</a>', r.text)
    keep = [(h, t.strip()) for h, t in links if re.search(r"JWLA|listed|circular|war risk|JWC|Joint War", h + t, re.I)]
    lines.append(f"[jwc] status={r.status} links={len(links)} matching={len(keep)}: " + "; ".join(f"{t[:60]} -> {h[:90]}" for h, t in keep[:25]))
    lines.append("    title: " + (re.search(r"<title>(.*?)</title>", r.text, re.S).group(1).strip()[:100] if re.search(r"<title>", r.text) else "-"))
    for url in ("https://safeairspace.net/feed/", "https://safeairspace.net/wp-json/wp/v2/posts?per_page=5", "https://www.lmalloyds.com/LMA/Underwriting/Marine/Joint_War_Committee/LMA/Underwriting/Marine/Joint_War_Committee.aspx?rss=1"):
        c = common.http_get(url, max_bytes=400_000)
        lines.append(f"[feed try] {url}: status={c.status} bytes={len(c.text)} {clean(c.text)[:400]}")
    key = os.environ.get("OILPRICE_API_KEY", "")
    if key:
        hdr = {"Authorization": f"Token {key}"}
        for code in ("BRENT_FUTURES_2027_02", "BRENT_FUTURES_2027_03", "BRENT_FUTURES_2027_04", "WTI_FUTURES_2027_02"):
            c = common.http_get("https://api.oilpriceapi.com/v1/prices/latest", params={"by_code": code}, headers=hdr)
            lines.append(f"[oilpriceapi] {code}: status={c.status} {clean(c.text)[:260]}")
        c = common.http_get("https://api.oilpriceapi.com/v1/prices/past_week", params={"by_code": "BRENT_FUTURES_CONTINUOUS", "interval": "1h"}, headers=hdr)
        lines.append(f"[oilpriceapi] past_week continuous: status={c.status} bytes={len(c.text)} {clean(c.text)[:260]}")
        rl = {k: v for k, v in c.headers.items() if "remaining" in k.lower()}
        lines.append(f"    remaining: {rl}")


def main() -> int:
    global OUT
    now = datetime.now(timezone.utc)
    SAMPLES.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["4"]:
        OUT = common.ROOT / "backtest" / "edge_probe_4.txt"
        lines = [f"edge probe round 4 at {common.iso(now)} from GitHub Actions"]
        round4(lines, now)
        OUT.write_text("\n".join(lines) + "\n")
        print("\n".join(l[:200] for l in lines))
        return 0
    lines = [f"edge probe at {common.iso(now)} from GitHub Actions", ""]
    first_poly_token = None
    kalshi_pick = None
    for source, name, url, params, _ in targets(now):
        r = common.http_get(url, params=params, max_bytes=300_000 if source != "ice_cot" else 400_000)
        lines.append(f"[{source}] {name}: status={r.status or '-'} bytes={len(r.text)} sec={r.seconds:.1f} error={r.error or '-'}")
        lines.append("    " + clean(r.text))
        (SAMPLES / f"{source}_{re.sub('[^A-Za-z0-9]+', '_', name)}.txt").write_text(r.text[:6000])
        if name == "gamma_markets" and r.ok:
            try:
                m = r.json()[0]
                toks = json.loads(m["clobTokenIds"]) if isinstance(m.get("clobTokenIds"), str) else m.get("clobTokenIds")
                first_poly_token = toks[0]
            except Exception:  # noqa: BLE001
                pass
        if name == "events_open" and r.ok:
            try:
                ev = r.json()["events"][0]
                kalshi_pick = (ev["series_ticker"], ev["markets"][0]["ticker"])
            except Exception:  # noqa: BLE001
                pass
    if first_poly_token:
        r = common.http_get("https://clob.polymarket.com/prices-history",
                            params={"market": first_poly_token, "startTs": int((now - timedelta(days=10)).timestamp()),
                                    "endTs": int(now.timestamp()), "fidelity": 60})
        lines.append(f"[polymarket] clob_prices_history: status={r.status or '-'} bytes={len(r.text)} error={r.error or '-'}")
        lines.append("    " + clean(r.text))
        (SAMPLES / "polymarket_clob_history.txt").write_text(r.text[:6000])
    if kalshi_pick:
        series, ticker = kalshi_pick
        r = common.http_get(f"https://api.elections.kalshi.com/trade-api/v2/series/{series}/markets/{ticker}/candlesticks",
                            params={"start_ts": int((now - timedelta(days=5)).timestamp()), "end_ts": int(now.timestamp()), "period_interval": 60})
        lines.append(f"[kalshi] candlesticks {series}/{ticker}: status={r.status or '-'} bytes={len(r.text)} error={r.error or '-'}")
        lines.append("    " + clean(r.text))
        (SAMPLES / "kalshi_candles.txt").write_text(r.text[:6000])
    key = os.environ.get("OILPRICE_API_KEY", "")
    if key:
        r = common.http_get("https://api.oilpriceapi.com/v1/commodities", headers={"Authorization": f"Token {key}"})
        codes = sorted(set(re.findall(r'"code"\s*:\s*"([A-Z0-9_]+)"', r.text)))
        lines.append(f"[oilpriceapi] commodities: status={r.status or '-'} error={r.error or '-'} codes={len(codes)}")
        lines.append("    brent/wti related codes: " + ", ".join(c for c in codes if re.search(r"BRENT|WTI|SPREAD|M[0-9]|FUT", c)))
        lines.append("    all codes: " + ", ".join(codes)[:1500])
    else:
        lines.append("[oilpriceapi] OILPRICE_API_KEY not set in this run; skipped")
    try:
        round2(lines, now)
        round3(lines, now)
    except Exception as exc:  # noqa: BLE001
        lines.append(f"round2 failed: {type(exc).__name__}: {str(exc)[:200]}")
    OUT.write_text("\n".join(lines) + "\n")
    print("\n".join(l[:200] for l in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
