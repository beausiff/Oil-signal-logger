"""Bot 18 Edge inputs (src/signals): parsers, the log, snapshot(), the collector and the statistics.
No test touches the network: every fetch takes an injected `get`."""

import csv
import json
import random
from datetime import datetime, timedelta, timezone

import pytest

from src import signals
from src.signals import (aviation, brent, collect, common, evaluate, fastfeeds, internals, predmarkets as pm,
                         selfgrade, shipping, stats, surprise)

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 10, 5, tzinfo=UTC)


def resp(payload=None, text=None, status=200, headers=None):
    return common.Resp(status=status, text=text if text is not None else json.dumps(payload), headers=headers or {}, url="x")


def fake_get(routes):
    """routes: list of (substring, Resp or callable(params)->Resp). First substring found in the url wins."""
    calls = []

    def get(url, params=None, **kw):
        calls.append((url, params))
        for sub, r in routes:
            if sub in url:
                return r(params) if callable(r) else r
        return common.Resp(error="no route in test: " + url, url=url)
    get.calls = calls
    return get


# ------------------------------------------------------------------ common --

def test_parse_utc_and_float():
    assert common.parse_utc("2026-12-11T10:05:00Z") == NOW
    assert common.parse_utc("Fri, 11 Dec 2026 09:09:10 GMT") == datetime(2026, 12, 11, 9, 9, 10, tzinfo=UTC)
    assert common.parse_utc("") is None and common.parse_utc("nonsense") is None
    assert common.to_float(".") is None and common.to_float("3.5") == 3.5 and common.to_float("nan") is None


def test_http_get_never_raises(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "get", boom)
    r = common.http_get("https://example.invalid")
    assert not r.ok and "ConnectionError" in r.error


def test_request_counter_persists_and_caps(tmp_path):
    c = common.RequestCounter(tmp_path / "used.csv", cap=2)
    assert c.consume("a") and c.consume("a") and not c.consume("a")
    again = common.RequestCounter(tmp_path / "used.csv", cap=2)
    assert again.counts == {"a": 2} and not again.allow("a") and again.allow("b")


def test_log_roundtrip_and_no_future_rows(tmp_path):
    common.append_rows([common.row(NOW, "k", 1.5, NOW, "t")], NOW, tmp_path)
    common.append_rows([common.row(NOW + timedelta(hours=1), "k", 9, NOW, "t")], NOW, tmp_path)
    rows = common.read_log(NOW, 1, tmp_path)
    assert [r["value"] for r in rows] == ["1.5"]


# ------------------------------------------------------------ prediction markets --

POLY_EVENT = {"events": [{"title": "Iran ceasefire", "markets": [
    {"id": "1", "question": "Will the US and Iran agree a ceasefire by Dec 31?", "outcomes": '["Yes","No"]', "outcomePrices": '["0.31","0.69"]',
     "clobTokenIds": '["tokYes","tokNo"]', "volumeNum": 120000, "endDate": "2026-12-31T00:00:00Z", "active": True, "closed": False},
    {"id": "2", "question": "Lakers vs Kings O/U 220", "outcomes": '["Over","Under"]', "clobTokenIds": '["a","b"]'},
    {"id": "3", "question": "Will Saudi Arabia win Eurovision?", "outcomes": '["Yes","No"]', "clobTokenIds": '["c","d"]'}]}]}


def test_classify_themes_and_noise():
    assert pm.classify("Will the US strike Iran by December 31?") == "us_strikes_iran"
    assert pm.classify("Strait of Hormuz reopened by Jan 1?") == "hormuz"
    assert pm.classify("Will Brent crude hit $100?") == "oil_price"
    assert pm.classify("OPEC+ production cut in December") == "opec"
    assert pm.classify("Will Netanyahu be PM on Jan 1?") == "israel_leadership"
    assert pm.classify("Bitcoin above 100k") is None
    assert pm.classify("Kings vs Mavericks o/u Iran") is None          # noise word wins


def test_parse_poly_market_picks_the_yes_token():
    e = pm.parse_poly_market(POLY_EVENT["events"][0]["markets"][0], "Iran ceasefire")
    assert e["token"] == "tokYes" and e["prob"] == 0.31 and e["active"] and e["theme"] == "iran_war_end"
    assert pm.parse_poly_market(POLY_EVENT["events"][0]["markets"][1]) is None


def test_discover_polymarket_filters_irrelevant(tmp_path):
    get = fake_get([("public-search", resp(POLY_EVENT))])
    found = pm.discover_polymarket(get, None, queries=["iran"], pages=1)
    assert [m["id"] for m in found] == ["1"]


def test_parse_poly_history_both_shapes():
    new = {"data": [{"timestamp": 1788354000, "price": 0.25, "resolution_seconds": 3600}, {"timestamp": 1788357600, "price": "0.3"}]}
    old = {"history": [{"t": 1788354000, "p": 0.4}]}
    assert [round(p, 2) for _, p in pm.parse_poly_history(new)] == [0.25, 0.3]
    assert pm.parse_poly_history(old)[0][1] == 0.4
    assert pm.parse_poly_history({"error": "x"}) == [] and pm.parse_poly_history(None) == []


def test_poly_history_windows_a_long_range():
    seen = []

    def get(url, params=None, **kw):
        seen.append(dict(params))
        if params["end"] - params["start"] > 15 * 86400:
            return common.Resp(status=400, text="{}", url=url)
        return resp({"data": [{"timestamp": params["start"] + 3600, "price": 0.5}]})
    pts = pm.poly_history("tok", NOW - timedelta(days=40), NOW, get)
    assert len(seen) == 3 and all(s["end"] - s["start"] <= 14 * 86400 for s in seen)
    assert len(pts) == 3 and pts == sorted(pts)


def test_kalshi_prob_and_candles():
    assert pm.kalshi_prob({"last_price_dollars": "0.12", "yes_bid_dollars": "0.10", "yes_ask_dollars": "0.14"}) == pytest.approx(0.12)
    assert pm.kalshi_prob({"last_price": 40}) == pytest.approx(0.4)
    payload = {"candlesticks": [
        {"end_period_ts": 1788357600, "price": {"close_dollars": "0.2500"}},
        {"end_period_ts": 1788361200, "price": {"close_dollars": None}, "yes_bid": {"close_dollars": "0.30"}, "yes_ask": {"close_dollars": "0.34"}}]}
    pts = pm.parse_kalshi_candles(payload)
    assert [round(p, 2) for _, p in pts] == [0.25, 0.32]


def test_kalshi_series_filter_drops_short_lived_and_noise():
    series = [{"ticker": "KXWTIMAX", "title": "WTI maximum oil price in 2026"}, {"ticker": "KXBRENT15M", "title": "Brent price in 15 minutes"},
              {"ticker": "KXNBA", "title": "NBA finals"}, {"ticker": "KXIRANUS", "title": "US strikes Iran?"}]
    assert [s["ticker"] for s in pm.kalshi_series_candidates(series)] == ["KXWTIMAX", "KXIRANUS"]


def test_merge_tracked_only_grows_and_caps_new_additions():
    old = [{"src": "polymarket", "id": "old", "theme": "hormuz", "volume": 1.0, "active": False}]
    new = [{"src": "polymarket", "id": str(i), "theme": "other_mideast", "volume": 10000.0 + i, "active": True} for i in range(20)]
    merged = pm.merge_tracked(old, new)
    ids = {m["id"] for m in merged}
    assert "old" in ids                                   # nothing ever dropped
    assert len([m for m in merged if m["theme"] == "other_mideast"]) == pm.THEME_CAP["other_mideast"]
    assert "19" in ids and "0" not in ids                 # highest volume first


def test_collect_logs_live_markets_only(tmp_path):
    tracked = [{"src": "polymarket", "id": "1", "active": True}, {"src": "polymarket", "id": "9", "active": False},
               {"src": "kalshi", "id": "KX-1", "active": True}]
    get = fake_get([("gamma-api", resp([{"id": "1", "outcomes": '["Yes","No"]', "outcomePrices": '["0.4","0.6"]', "volumeNum": 5}])),
                    ("kalshi.com/trade-api/v2/markets", resp({"markets": [{"ticker": "KX-1", "last_price_dollars": "0.2", "status": "active"}]}))])
    rows = pm.collect(NOW, get, tracked)
    assert {r["key"]: r["value"] for r in rows} == {"pm:poly:1": 0.4, "pm:kalshi:KX-1": 0.2}


# --------------------------------------------------------------- internals --

def test_fred_parse_and_known_lag():
    pts = internals.parse_fred_csv("observation_date,OVXCLS\n2026-12-08,38.65\n2026-12-09,.\n2026-12-10,37.04\n")
    assert [v for _, v in pts] == [38.65, 37.04]
    d = pts[1][0]
    assert internals.fred_known_at(d) == d + timedelta(hours=38)       # dated 12-10 00:00, usable from 12-11 14:00


def test_yahoo_parse_drops_null_closes_and_bar_end():
    payload = {"chart": {"result": [{"timestamp": [1788354000, 1788357600, 1788361200], "indicators": {"quote": [{"close": [1.0, None, 3.0]}]}}]}}
    pts = internals.parse_yahoo_chart(payload)
    assert [v for _, v in pts] == [1.0, 3.0]
    assert internals.bar_known_at(pts[0][0]) == pts[0][0] + timedelta(hours=1)
    assert internals.parse_yahoo_chart({"chart": {"result": None}}) == []


def test_cftc_and_ice_parsers_and_publication_time():
    rows = internals.parse_cftc_json([{"report_date_as_yyyy_mm_dd": "2026-12-01T00:00:00.000", "market_and_exchange_names": "BRENT LAST DAY",
                                      "cftc_contract_market_code": "06765T", "m_money_positions_long_all": "3858", "m_money_positions_short_all": "383",
                                      "open_interest_all": "220159"}])
    assert rows[0]["mm_net"] == 3475 and internals.cot_known_at(rows[0]["report_date"]) == datetime(2026, 12, 4, 20, 30, tzinfo=UTC)
    ice = internals.parse_ice_cot("﻿Market_and_Exchange_Names,As_of_Date_Form_MM/DD/YYYY,CFTC_Contract_Market_Code,Open_Interest_All,M_Money_Positions_Long_All,M_Money_Positions_Short_All\n"
                                  "ICE Brent Crude Futures - ICE Futures Europe,12/01/2026,B,500000,10,4\nGAS OIL,12/01/2026,G,1,1,1\n")
    assert len(ice) == 1 and ice[0]["mm_net"] == 6 and ice[0]["report_date"] == datetime(2026, 12, 1, tzinfo=UTC)


def test_next_contract_code():
    assert internals.next_contract_code("BRENT_FUTURES_2027_02") == "BRENT_FUTURES_2027_03"
    assert internals.next_contract_code("BRENT_FUTURES_2026_12") == "BRENT_FUTURES_2027_01"
    assert internals.next_contract_code("BRENT_FUTURES_CONTINUOUS") is None


def test_oilprice_curve_respects_quota_and_missing_key(monkeypatch):
    monkeypatch.delenv("OILPRICE_API_KEY", raising=False)
    assert internals.oilprice_curve(NOW, fake_get([])) == []
    monkeypatch.setenv("OILPRICE_API_KEY", "dummy")

    def route(remaining):
        return fake_get([("oilpriceapi", lambda p: resp({"data": {"price": 85.0 if p["by_code"] == "BRENT_FUTURES" else 83.0, "code": "BRENT_FUTURES_2027_02",
                                                               "updated_at": "2026-12-11T10:00:00Z"}}, headers={"x-ratelimit-remaining": str(remaining)}))])
    rows = internals.oilprice_curve(NOW, route(7000))
    assert "spread:brent_front_minus_second_oilprice" in {r["key"] for r in rows}
    low = internals.oilprice_curve(NOW, route(100))
    assert "oilprice:brent_second" not in {r["key"] for r in low}       # the shared key is protected


# ---------------------------------------------------------------- aviation --

def test_aviation_regions_and_categories():
    ac = [{"lat": 26, "lon": 52, "t": "K35R"}, {"lat": 26, "lon": 52, "t": "F16"}, {"lat": 32, "lon": 35, "t": "E3TF"}, {"lat": 60, "lon": 10, "t": "C17"}, {"t": "C17"}]
    s = aviation.summarize(ac)
    assert s["gulf"]["total"] == 2 and s["gulf"]["tanker"] == 1 and s["gulf"]["fighter"] == 1
    assert s["levant"]["aew_isr"] == 1
    rows = aviation.collect_aviation(NOW, fake_get([("adsb.lol", resp({"ac": ac}))]))
    assert {r["key"]: r["value"] for r in rows}["mil:gulf:tanker"] == 1
    assert aviation.collect_aviation(NOW, fake_get([("adsb.lol", resp(text="<html>blocked</html>"))])) == []


def test_czib_parse_and_collect():
    html = ('<div class="cz-title">Airspace of Saudi Arabia</div><div class="czib_number">CZIB-2026-09-R2</div><div class="cz-status cz-status-Active">Active</div>'
            '<div class="cz-title">Airspace of Norway</div><div class="czib_number">CZIB-2025-01</div><div class="cz-status cz-status-Expired">Expired</div>')
    items = aviation.parse_czib(html)
    assert [i["active"] for i in items] == [True, False]
    rows = aviation.collect_airspace(NOW, fake_get([("easa.europa.eu", resp(text=html))]))
    assert {r["key"]: r["value"] for r in rows} == {"airspace:easa_czib_active_total": 1, "airspace:easa_czib_gulf_region": 1}
    assert aviation.collect_airspace(NOW, fake_get([("easa.europa.eu", resp(text="<html>new layout</html>"))])) == []


# -------------------------------------------------------------- fast feeds --

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Iran FM Araghchi reaffirms support for Iraq unity</title><guid>g1</guid><pubDate>Fri, 11 Dec 2026 09:09:10 GMT</pubDate></item>
<item><title>Tourism villages named by UN</title><guid>g2</guid><pubDate>Fri, 11 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>Old Iran story from last year</title><guid>g3</guid><pubDate>Sun, 08 Jun 2025 05:21:23 GMT</pubDate></item></channel></rss>"""


def test_fast_feed_dedupes_filters_and_drops_stale(tmp_path):
    path = tmp_path / "fast.csv"
    get = fake_get([("en.irna.ir", resp(text=RSS))])
    feeds = [("irna_en", "https://en.irna.ir/rss", True)]
    new, status = fastfeeds.collect_items(NOW, get, path, feeds)
    assert [i["guid"] for i in new] == ["g1"]               # g2 not oil relevant, g3 older than 3 days
    assert status["irna_en"]["ok"] and status["irna_en"]["age_hours"] == pytest.approx(0.93, abs=0.05)
    again, _ = fastfeeds.collect_items(NOW + timedelta(hours=1), get, path, feeds)
    assert again == []
    dead = fastfeeds.collect_items(NOW, fake_get([]), path, [("x", "https://x", False)])[1]
    assert dead["x"]["ok"] is False


def test_lead_time_matching():
    items = [{"source": "irna_en", "published_utc": "2026-12-11T09:00:00+00:00", "title": "Araghchi reaffirms Iran support for Iraq unity", "first_seen_utc": "x"},
             {"source": "irna_en", "published_utc": "2026-12-11T09:00:00+00:00", "title": "Completely unrelated cooking recipe", "first_seen_utc": "x"}]
    heads = [{"feed": "main", "published": datetime(2026, 12, 11, 9, 40, tzinfo=UTC), "first_logged": None, "title": "Araghchi reaffirms Iran support for Iraq",
              "tokens": fastfeeds.significant_tokens("Araghchi reaffirms Iran support for Iraq")}]
    rec = fastfeeds.match_lead_times(items, heads)
    assert rec[0]["lead_min_main"] == 40.0 and rec[1]["lead_min_main"] is None and rec[0]["lead_min_feedB"] is None
    # the same outlet republishing the story is not an independent confirmation
    heads[0]["source"] = "IRNA English"
    assert fastfeeds.match_lead_times(items, heads)[0]["lead_min_main"] is None
    s = fastfeeds.summarise_lead(rec, "lead_min_main")
    assert s["matched"] == 1 and s["median_min"] == 40.0 and s["fast_first_pct"] == 100.0


def test_shipping_counts_recent_items():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    rss = ('<rss><channel>' + "".join(f'<item><title>UKMTO report {i}</title><guid>{i}</guid><pubDate>{d}</pubDate></item>'
           for i, d in enumerate(["Fri, 11 Dec 2026 10:00:00 GMT", "Fri, 11 Dec 2026 02:00:00 GMT", "Wed, 09 Dec 2026 02:00:00 GMT"])) + '</channel></rss>')
    rows = shipping.collect(now, fake_get([("news.google.com", resp(text=rss))]))
    assert {r["key"]: r["value"] for r in rows}["ship:gnews:ukmto_24h"] == 2


# ------------------------------------------------------------------ stats --

def test_circular_shift_finds_real_signal_and_not_noise():
    rng = random.Random(3)
    x = [rng.gauss(0, 1) for _ in range(500)]
    y = [0.4 * a + rng.gauss(0, 1) for a in x]
    real = stats.circular_shift_test(x, y, max_shifts=200)
    assert real["stat"] > 0.2 and real["p"] < 0.02
    noise = stats.circular_shift_test(x, [rng.gauss(0, 1) for _ in x], max_shifts=200)
    assert noise["p"] > 0.02
    assert stats.circular_shift_test([None] * 50, [1.0] * 50)["stat"] is None


def test_circular_shift_survives_autocorrelation_better_than_naive():
    """A slow random walk correlates with another one by luck; the shift test must not call that a discovery as readily as chance."""
    rng = random.Random(11)
    def walk():
        v, out = 0.0, []
        for _ in range(400):
            v += rng.gauss(0, 1)
            out.append(v)
        return out
    hits = 0
    for _ in range(12):
        r = stats.circular_shift_test(walk(), walk(), max_shifts=80)
        hits += r["p"] is not None and r["p"] < 0.05
    assert hits <= 6        # naive correlation tests would flag most of these pairs


def test_partial_correlation_removes_a_common_driver():
    rng = random.Random(5)
    z = [rng.gauss(0, 1) for _ in range(400)]
    x = [a + 0.3 * rng.gauss(0, 1) for a in z]
    y = [a + 0.3 * rng.gauss(0, 1) for a in z]
    assert stats.pearson(x, y) > 0.8
    assert abs(stats.partial_corr(x, y, [z])) < 0.2


def test_ranks_ties_and_hit_rate():
    assert stats.ranks([3, 1, 1, None, 5]) == [3.0, 1.5, 1.5, None, 4.0]
    assert stats.sign_hit_rate([1, -1, 0, 2], [1, 1, 5, -3]) == (pytest.approx(1 / 3), 3)


# -------------------------------------------------------- brent and surprise --

def brent_series(hours=80, start=NOW - timedelta(hours=80)):
    pts, p = [], 100.0
    for i in range(hours * 6):
        p += 0.02 * ((i % 7) - 3)
        pts.append((start + timedelta(minutes=10 * i), p))
    return brent.BrentSeries(pts, rolls=[])


def test_brent_move_uses_roll_gap(tmp_path):
    from src import rolls
    t0 = datetime(2026, 11, 30, 12, tzinfo=UTC)
    roll = rolls.Roll(expiry_date="2026-11-30", t0=t0 + timedelta(hours=9), old_price=95.0, new_price=90.0, gap=5.0,
                      stale_until=t0 + timedelta(hours=10), how="test", applied=True)
    series = brent.BrentSeries([(t0, 95.0), (t0 + timedelta(hours=12), 90.5)], rolls=[roll])
    assert series.move_pct(t0, t0 + timedelta(hours=12)) == pytest.approx((95.5 / 95.0 - 1) * 100, abs=1e-6)   # the roll is neither profit nor loss
    assert series.price_at(t0 + timedelta(hours=3)) is None                                                    # stale quote, not guessed


def test_surprise_scales_with_earlier_rows_only_and_labels():
    series = brent_series()
    rows = []
    for i in range(60):
        rows.append({"run_utc": (NOW - timedelta(hours=60 - i)).isoformat(), "score": str((i % 5) - 2 or 1), "confidence": "medium", "new_headline_count": "10"})
    tab = surprise.surprise_table(rows, series)
    assert tab[5]["news_z"] is None and tab[40]["news_z"] is not None          # not enough history yet, no peeking ahead
    last = tab[-1]
    assert last["label"] in ("room", "priced", "balanced")
    shuffled_future = [dict(r) for r in rows]
    shuffled_future[-1]["score"] = "5"
    assert surprise.surprise_table(shuffled_future, series)[30]["news_z"] == tab[30]["news_z"]   # a later row cannot change an earlier value


# -------------------------------------------------------------- self grading --

def test_selfgrade_grades_and_is_point_in_time():
    rows = [{"run_utc": "2026-11-10T10:00:00+00:00", "score": "3", "confidence": "high", "move_24h_pct": "1.5", "key_headlines": "Hormuz tanker struck", "reasoning": ""},
            {"run_utc": "2026-11-10T11:00:00+00:00", "score": "-2", "confidence": "low", "move_24h_pct": "1.0", "key_headlines": "Ceasefire talks resume", "reasoning": ""},
            {"run_utc": "2026-11-10T12:00:00+00:00", "score": "0", "confidence": "low", "move_24h_pct": "1.0", "key_headlines": "", "reasoning": ""},
            {"run_utc": "2026-11-10T13:00:00+00:00", "score": "2", "confidence": "low", "move_24h_pct": "", "key_headlines": "", "reasoning": ""}]
    g = selfgrade.grade_rows(rows, "t", apply_rolls=False)
    assert len(g) == 2 and g[0]["hit"] == 1 and g[1]["hit"] == 0 and g[1]["edge_pct"] == -1.0
    assert "hormuz_shipping" in g[0]["topics"] and "ceasefire_talks" in g[1]["topics"]
    early = selfgrade.track_record(g, datetime(2026, 11, 11, 9, tzinfo=UTC))
    late = selfgrade.track_record(g, datetime(2026, 11, 12, tzinfo=UTC))
    assert early["n"] == 0 and late["n"] == 2 and late["hit_rate"] == 0.5          # a forecast counts only once its 24h grade is complete
    assert selfgrade.prompt_block(g, datetime(2026, 11, 12, tzinfo=UTC), min_n=5) == ""
    assert "hormuz_shipping" in selfgrade.prompt_block(g, datetime(2026, 11, 12, tzinfo=UTC), min_n=1)


# --------------------------------------------------------------- evaluate --

def test_asof_respects_known_time_and_age():
    a = evaluate.AsOf([(NOW - timedelta(hours=5), 1.0), (NOW - timedelta(hours=1), 3.0)])
    assert a.at(NOW) == 3.0 and a.at(NOW - timedelta(hours=2)) == 1.0 and a.at(NOW - timedelta(hours=9)) is None
    assert a.at(NOW, max_age_hours=0.5) is None
    assert a.change(NOW, 4, "diff") == 2.0 and a.last_two(NOW) == (1.0, 3.0)


def test_run_one_reports_partial_and_hit_rate():
    series = brent_series(400, NOW - timedelta(hours=400))
    rows = [{"run_utc": (NOW - timedelta(hours=380 - i)).isoformat(), "score": str((i % 3) - 1)} for i in range(300)]
    grid = evaluate.Grid(rows, series)
    x = [(i % 11) - 5.0 for i in range(len(grid))]
    res = evaluate.run_one("f", x, grid, shifts=60, partial_shifts=40)
    assert [r["horizon"] for r in res] == [4, 24] and all(r["n"] > 100 for r in res)


# --------------------------------------------------------------- snapshot --

def log(tmp_path, entries):
    for ts, key, val, as_of, src in entries:
        common.append_rows([{"ts_utc": ts, "key": key, "value": val, "as_of_utc": as_of, "source": src, "note": ""}], NOW, tmp_path)


def test_snapshot_latest_deltas_missing_and_no_lookahead(tmp_path):
    h = lambda n: (NOW - timedelta(hours=n)).isoformat()
    log(tmp_path, [(h(25), "pm:poly:1", 0.30, h(25), "polymarket"), (h(4.2), "pm:poly:1", 0.35, h(4.2), "polymarket"),
                   (h(1.1), "pm:poly:1", 0.40, h(1.1), "polymarket"), (h(0), "pm:poly:1", 0.45, h(0), "polymarket"),
                   ((NOW + timedelta(hours=1)).isoformat(), "pm:poly:1", 0.99, NOW.isoformat(), "polymarket"),          # logged in the future
                   (h(2), "fred:OVXCLS", 40.0, (NOW + timedelta(days=1)).isoformat(), "fred"),                           # pertains to the future
                   (h(2), "mil:gulf:total", 3, h(30), "adsb.lol")])                                                       # stale
    snap = signals.snapshot(NOW, tmp_path)
    e = snap["inputs"]["pm:poly:1"]
    assert e["value"] == 0.45 and e["d1h"] == pytest.approx(0.05) and e["d4h"] == pytest.approx(0.10) and e["d24h"] == pytest.approx(0.15)
    assert "fred:OVXCLS" not in snap["inputs"] and "fred:OVXCLS" in snap["missing"]
    assert "mil:gulf:total" in snap["missing"]                     # 30h old, allowed 3h
    assert "pm:poly:1" not in snap["missing"] and snap["groups"]["prediction_markets"] == ["pm:poly:1"]
    assert snap["schema"] == signals.SCHEMA_VERSION and snap["errors"] == []


def test_snapshot_fails_soft(tmp_path):
    assert signals.snapshot("not a time")["errors"] and signals.snapshot("not a time")["missing"]
    snap = signals.snapshot(NOW, tmp_path / "does_not_exist")
    assert snap["inputs"] == {} and set(signals.CORE_KEYS) <= set(snap["missing"])
    (tmp_path / "live_2026-12.csv").write_text("garbage\nnot,a,log\n")
    assert isinstance(signals.snapshot(NOW, tmp_path), dict)


# --------------------------------------------------------------- collector --

def test_collector_never_raises_and_isolates_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "MARKETS_PATH", tmp_path / "markets.csv")
    monkeypatch.setattr(collect, "update_selfgrade", lambda: 0)
    get = fake_get([("adsb.lol", resp({"ac": [{"lat": 26, "lon": 52, "t": "K35R"}]}))])   # everything else errors out
    summary = collect.run(NOW, tmp_path, get)
    assert summary["aviation"]["rows"] > 0 and summary["aviation"]["error"] == ""
    assert set(summary) >= {"predmarkets", "internals", "aviation", "airspace", "shipping", "fastfeeds"}
    rows = common.read_log(NOW + timedelta(minutes=1), 1, tmp_path)
    assert any(r["key"] == "mil:gulf:tanker" for r in rows)
    assert collect.run(NOW + timedelta(minutes=5), tmp_path, get, min_gap_minutes=25) == {
        "skipped": {"rows": 0, "error": summary_skip_text(tmp_path)}}


def summary_skip_text(root):
    last = collect.last_run_time(root)
    return f"previous pass at {common.iso(last)} is under 25 minutes old"


def test_collector_survives_a_step_that_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "update_selfgrade", lambda: 0)
    monkeypatch.setattr(aviation, "collect_aviation", lambda now, get: (_ for _ in ()).throw(RuntimeError("boom")))
    summary = collect.run(NOW, tmp_path, fake_get([]), only=["aviation", "airspace"])
    assert "boom" in summary["aviation"]["error"] and summary["airspace"]["error"] == ""
