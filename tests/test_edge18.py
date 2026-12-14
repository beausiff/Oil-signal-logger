"""Bot 18's prompts, the blocks it builds, the strict extraction and the step. No network."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import anticipation, config, edge18, events, scorer
from src.signals import common
from tests.test_anticipation import EXTRACT, FORECAST, HEADLINES, FakeClient, rows, scripted

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, 5, tzinfo=UTC)


def t(h):
    return NOW - timedelta(hours=h)


# ------------------------------------------------------------- the prompts --

def test_the_prompts_are_bot_18s_own_and_leave_the_others_alone():
    a, b = scorer.load_system_prompt(), scorer.load_system_prompt_b()
    ext, fc = edge18.load_extract_prompt(), edge18.load_forecast_prompt()
    for other in (a, b, anticipation.load_extract_prompt(), anticipation.load_forecast_prompt()):
        assert ext != other and fc != other
    assert hashlib.sha256(a.encode()).hexdigest().startswith("391f907a")        # prompt A untouched
    assert edge18.prompt_label().startswith("b18v1:") and edge18.prompt_label() != anticipation.prompt_label()


def test_the_forecast_prompt_asks_for_the_leads_the_contrarian_view_and_symmetry():
    p = edge18.load_forecast_prompt()
    for must in ("prediction market", "LEAD", "Already priced, and fading", "room to run", "Be symmetric", "There is no long bias",
                 "OVX", "track record", "horizon_hours", "driver_event", "expected_timing", "-10 to +10", "Return JSON only"):
        assert must in p, must
    assert "FALLING" not in p            # no outcome of the backtest month is written into the prompt


def test_the_extraction_prompt_is_strict_about_dated_catalysts():
    p = edge18.load_extract_prompt()
    for must in ("CONCRETE, DATED or SCHEDULED", "generic threats", "Iran warns", "BOTH ARE REQUIRED", "at most 3 days", "zero is normal"):
        assert must in p, must
    assert "| ultimatum |" not in p and "ultimatum" in p            # the category is gone from the list, the word only appears as a thing not to log


# ------------------------------------------------------ strict extraction --

def item(**kw):
    base = {"event": "House votes on the war powers resolution", "category": "vote", "start_utc": "2026-12-10T15:00:00Z",
            "end_utc": "2026-12-10T22:00:00Z", "timing_text": "Thursday", "direction": "down", "probability": 0.8,
            "source_headline": HEADLINES[0]["title"], "existing_id": None}
    base.update(kw)
    return base


def test_undated_items_and_week_long_windows_are_dropped_in_code():
    ok, why = edge18.check_item_strict(item(), HEADLINES, NOW)
    assert ok is not None and why == ""
    assert edge18.check_item_strict(item(start_utc="", end_utc=""), HEADLINES, NOW) == (None, "undated")
    assert edge18.check_item_strict(item(start_utc="2026-12-10T00:00:00Z", end_utc="2026-12-17T00:00:00Z"), HEADLINES, NOW) == (None, "window_too_long")
    assert edge18.check_item_strict(item(source_headline="never given"), HEADLINES, NOW)[1] == "source_not_in_headlines"


def test_extract_step_keeps_only_dated_items_and_counts_the_vague_ones():
    payload = {"events": [item(), item(event="Iran warns of a response", start_utc="", end_utc="")], "updates": []}
    ask = scripted(extract=payload)
    log, counts, notes, usages, raw, msgs = edge18.extract_step(NOW, HEADLINES, [], ask)
    assert len(log) == 1 and counts["added"] == 1 and counts["dropped"] == 1 and counts["undated"] == 1
    assert "<open_events_in_the_log>" in msgs["extract"]


def test_a_failed_extraction_leaves_the_log_alone():
    ask = scripted(fail=("extract",))
    log, counts, notes, usages, raw, msgs = edge18.extract_step(NOW, HEADLINES, [], ask)
    assert log == [] and notes and notes[0].startswith("extract_failed")


# ----------------------------------------------------------- the PM block --

def store(points, meta=None):
    s = edge18.PMStore(meta=meta or {})
    for key, pts in points.items():
        for when, p in pts:
            s.add(key, when, p)
    return s.finish()


def meta(theme="iran_war_end", question="US x Iran ceasefire by December 31?", volume=1e6, end=None):
    return {"theme": theme, "question": question, "volume": volume, "end": end or NOW + timedelta(days=20)}


def test_prediction_market_points_use_only_what_was_known_by_the_hour():
    s = store({"poly:1": [(t(30), 0.40), (t(5), 0.42), (t(1), 0.50), (NOW + timedelta(hours=1), 0.99)]}, {"poly:1": meta()})
    pts = edge18.pm_points(s, NOW)
    assert len(pts) == 1 and pts[0]["level"] == 0.50 and pts[0]["as_of"] == t(1)
    assert pts[0]["d4h"] == pytest.approx(0.50 - 0.42) and pts[0]["d24h"] is None or pts[0]["d24h"] == pytest.approx(0.50 - 0.40)
    text, trace = edge18.render_pm(pts)
    assert "Iran war ending" in text and trace["pm_n"] == 1 and trace["pm_max_asof"] == events.iso(t(1))
    assert "99" not in text


def test_stale_ended_irrelevant_and_ladder_markets_are_left_out():
    s = store({"poly:1": [(t(10), 0.4)], "poly:2": [(t(1), 0.4)], "poly:3": [(t(1), 0.4)], "poly:4": [(t(1), 0.4)], "poly:5": [(t(1), 0.4)]},
              {"poly:1": meta(), "poly:2": meta(end=t(2)), "poly:3": meta(theme="oil_price"), "poly:4": meta(question="Will November 2 be the day with the most transit calls through the Strait of Hormuz?", theme="hormuz"),
               "poly:5": meta(theme="hormuz", question="Strait of Hormuz traffic returns to normal by December 31?")})
    pts = edge18.pm_points(s, NOW)
    assert [p["key"] for p in pts] == ["poly:5"]


def test_the_biggest_movers_need_volume_and_a_real_move():
    s = store({"poly:1": [(t(5), 0.20), (t(1), 0.40)], "poly:2": [(t(5), 0.20), (t(1), 0.205)], "poly:3": [(t(5), 0.2), (t(1), 0.5)]},
              {"poly:1": meta(), "poly:2": meta(), "poly:3": meta(volume=100.0)})
    text, _ = edge18.render_pm(edge18.pm_points(s, NOW))
    movers = text.split("Biggest movers:")[1]
    assert "US x Iran ceasefire" in movers and movers.count("\n- ") == 1          # poly:1 only: poly:2 barely moved, poly:3 is dust
    assert edge18.render_pm([], True)[0].startswith("(no fresh prediction market")
    assert edge18.render_pm([], False)[0] == "(not provided this hour)"


def test_ovx_is_known_only_after_its_bar_or_its_publication_lag():
    s = edge18.OvxSeries([(t(1), t(1), 60.0), (t(26), t(26), 55.0), (NOW + timedelta(hours=2), NOW + timedelta(hours=2), 99.0)]).finish()
    text, trace = edge18.render_ovx(s, NOW)
    assert "OVX 60.0" in text and "+5.0" in text and "99" not in text and trace["ovx_asof"] == events.iso(t(1))
    assert "unavailable" in edge18.render_ovx(edge18.OvxSeries(), NOW)[0]
    assert "unavailable" in edge18.render_ovx(edge18.OvxSeries([(t(500), t(500), 50.0)]).finish(), NOW)[0]


def test_the_history_loaders_apply_the_conservative_lags(tmp_path):
    h = tmp_path
    (h / "polymarket_hourly.csv").write_text("ts_utc,market_id,prob\n2026-11-10T10:00:00+00:00,7,0.3\n")
    (h / "kalshi_hourly.csv").write_text("ts_utc,market_id,prob\n2026-11-10T10:00:00+00:00,K1,0.6\n")
    (h / "yahoo_hourly.csv").write_text("bar_start_utc,symbol,close\n2026-11-10T14:30:00+00:00,^OVX,50.0\n2026-11-10T14:30:00+00:00,CL=F,70\n")
    (h / "fred_daily.csv").write_text("date,series,value\n2026-11-09,OVXCLS,48.0\n")
    pm = edge18.load_pm_history(h, tmp_path / "none.csv")
    assert pm.series["poly:7"][0][0] == datetime(2026, 11, 10, 11, tzinfo=UTC)         # one hour after its stamp
    assert pm.series["kalshi:K1"][0][0] == datetime(2026, 11, 10, 10, tzinfo=UTC)
    ovx = edge18.load_ovx_history(h)
    assert datetime(2026, 11, 10, 15, 30, tzinfo=UTC) in [p[0] for p in ovx.pts]                # a bar is known when it ends
    assert (datetime(2026, 11, 9, tzinfo=UTC) + timedelta(hours=38)) in [p[0] for p in ovx.pts]      # FRED: D+1 14:00 UTC
    assert len([p for p in ovx.pts if p[2] == 50.0]) == 1                                 # only ^OVX, not CL=F


def test_room_to_run_reads_only_rows_before_the_hour():
    rs = rows(60)
    for r in rs:
        r["confidence"] = "medium"
    text, trace = edge18.render_priced(rs, NOW, 96.0, 3, "medium")
    assert "Brent prior moves" in text and "Room to run, 4h" in text
    assert trace["priced_rows_max"] == events.iso(NOW)
    later = rs + [{"run_utc": (NOW + timedelta(hours=1)).isoformat(), "brent_price": "1", "score": "9", "confidence": "high"}]
    assert edge18.render_priced(later, NOW, 96.0, 3, "medium")[0] == text           # a later row changes nothing
    assert "No news score" in edge18.render_priced(rs, NOW, 96.0, "", "")[0]


def test_the_track_record_is_point_in_time():
    recs = [{"graded_utc": events.iso(t(48 - i)), "run_utc": events.iso(t(72 - i)), "source": "live_A", "topics": "hormuz_shipping",
             "score": "3", "confidence": "high", "move_24h_pct": "1.0", "hit": 1, "edge_pct": "1.0"} for i in range(12)]
    recs.append({"graded_utc": events.iso(NOW + timedelta(hours=5)), "run_utc": events.iso(t(19)), "source": "live_A", "topics": "hormuz_shipping",
                 "score": "3", "confidence": "high", "move_24h_pct": "-9.0", "hit": 0, "edge_pct": "-9.0"})
    from src.signals import selfgrade
    for g in recs:
        g["_t"] = selfgrade.parse_utc(g["graded_utc"])
    text, trace = edge18.render_track(recs, NOW)
    assert "hormuz_shipping: 12 calls graded" in text and "100% right" in text
    assert trace["track_max_graded"] <= events.iso(NOW)
    assert "no graded history" in edge18.render_track(None, NOW)[0]


def test_the_context_block_shows_only_fresh_inputs_and_may_be_empty():
    snap = {"inputs": {"mil:gulf:total": {"value": 4, "age_min": 10.0}, "mil:levant:total": {"value": 0, "age_min": 10.0},
                       "mil:red_sea:total": {"value": 3, "age_min": 9000.0},
                       "ship:gnews:ukmto_24h": {"value": 12, "age_min": 20.0}, "airspace:easa_czib_gulf_region": {"value": 8, "age_min": 30.0}},
            "fast": {"sources": {"irna_en": {"new_1h": 2, "newest_title": "A headline"}, "mehr_en": {"new_1h": 0}}}}
    text = edge18.render_context(snap)
    assert "gulf: 4" in text and "levant" not in text and "red_sea" not in text and "(ukmto): 12" in text and "irna_en" in text and "mehr_en" not in text
    assert edge18.render_context(None) == "" and edge18.render_context({"inputs": {}}) == ""


def test_every_block_fails_alone():
    inp = edge18.build_inputs(NOW, rows(5), 90.0, 1, "low", pm="broken", ovx=None, track=None)
    assert "failed" in inp.pm and "unavailable" in inp.ovx and inp.priced and "no graded" in inp.track


# ----------------------------------------------------------- the forecast --

def test_the_forecast_message_carries_every_block_and_the_context_only_when_present():
    inputs = edge18.Inputs(pm="PMTEXT", ovx="OVXTEXT", priced="PRICEDTEXT", track="TRACKTEXT", context="")
    msg = edge18.build_forecast_message(NOW, HEADLINES, [], inputs, "TREND", "MIL", "PATH", [], 60)
    for tag in ("prediction_markets", "ovx", "room_to_run_vs_already_priced", "your_track_record", "seven_day_trend",
                "military_positioning", "price_path", "your_last_forecasts", "event_log"):
        assert "<%s>" % tag in msg
    assert "<context>" not in msg and "PMTEXT" in msg
    assert "<context>\nAVIATION" in edge18.build_forecast_message(NOW, HEADLINES, [], edge18.Inputs(context="AVIATION"), "T", "M", "P", [], None)


def test_forecast_step_asks_with_bots_18_prompt_and_logs_the_kind():
    ask = scripted()
    f, usages, notes, raw, msgs = edge18.forecast_step(NOW, HEADLINES, [], rows(), "MIL", 91.0, [], ask, edge18.Inputs())
    assert f.score == -4 and "forecast" in usages and ask.seen[-1][1] == edge18.load_forecast_prompt()
    f2, u2, *_ = edge18.forecast_step(NOW, HEADLINES, [], rows(), "MIL", 91.0, [], ask, edge18.Inputs(), kind="forecast_nopm")
    assert "forecast_nopm" in u2 and ask.seen[-1][0] == "forecast_nopm"
    none = edge18.forecast_step(NOW, [], [], rows(), "MIL", 91.0, [], ask, edge18.Inputs())
    assert none[0] is None and "no_news_no_events" in none[2]


def test_the_columns_are_the_b18_columns_and_blank_when_there_is_no_forecast():
    result = anticipation.StepResult([], anticipation.parse_forecast(json.dumps(FORECAST)), {"added": 1, "merged": 0, "updated": 0, "dropped": 2, "undated": 1},
                                     {"forecast": scorer.Usage(input_tokens=1000, output_tokens=100)}, [])
    cols = edge18.forecast_columns(result, "usni:x", {"pm_n": 3, "ovx_asof": "x"})
    assert set(cols) == set(edge18.BLANK) and cols["score_b18"] == -4 and cols["scorer_b18_version"] == edge18.prompt_label()
    assert "undated=1" in cols["b18_notes"] and "pm_n=3 ovx=yes" in cols["b18_notes"] and "cost_usd=" in cols["b18_notes"]
    empty = edge18.forecast_columns(anticipation.StepResult([], None, {"added": 0, "merged": 0, "updated": 0, "dropped": 0}, {}, ["forecast_failed:x"]), "none")
    assert empty["score_b18"] == "" and "forecast_failed" in empty["b18_notes"]


def test_the_carry_forward_reuses_the_last_b18_forecast():
    assert edge18.carry_forward([]) == edge18.BLANK
    c = edge18.carry_forward([{"run_utc": "r1", "score_b18": "3", "confidence_b18": "high", "direction_b18": "escalation"}])
    assert c["score_b18"] == 3 and c["b18_notes"] == "carried" and "r1" in c["reasoning_b18"]


# -------------------------------------------------------------- live step --

class Store:
    """A minimal client: records(tab), write_table(tab, rows)."""
    def __init__(self):
        self.tabs, self.written = {}, {}

    def records(self, tab):
        header, *body = self.tabs.get(tab, [[]])
        return [dict(zip(header, r)) for r in body]

    def write_table(self, tab, table):
        self.tabs[tab] = table
        self.written[tab] = table


def test_live_fields_never_raise_and_write_only_bot_18s_events_tab(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)
    client = Store()
    fake = FakeClient([json.dumps({"events": [item(start_utc="2026-12-10T15:00:00Z", end_utc="2026-12-10T22:00:00Z")], "updates": []}), json.dumps(FORECAST)])
    cols = edge18.live_fields(client, NOW, HEADLINES, rows(), 91.0, 60, False, score_a=2, conf_a="medium", ask_client=fake, edge_root=tmp_path)
    assert cols["score_b18"] == -4 and fake.calls == 2 and cols["driver_event_b18"] == "House war powers vote"
    assert list(client.written) == ["bot18_events"] and client.tabs["bot18_events"][1][3].startswith("House votes")
    # a model that cannot be built, and a client that explodes: blank columns, a reason, no exception
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: (_ for _ in ()).throw(RuntimeError("no key")))
    bad = edge18.live_fields(client, NOW, HEADLINES, rows(), 91.0, 60, False, edge_root=tmp_path)
    assert bad["score_b18"] == "" and bad["b18_notes"].startswith("failed:RuntimeError")
    monkeypatch.setattr(config, "BOT18_ENABLED", False)
    assert edge18.live_fields(None, NOW, HEADLINES, [], None, 60, False) == edge18.BLANK
    monkeypatch.setattr(config, "BOT18_ENABLED", True)
    assert edge18.live_fields(object(), None, None, None, None, 0, False)["b18_notes"].startswith("failed:")


def test_the_live_budget_stops_the_calls_not_the_run(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)
    monkeypatch.setattr(config, "BOT18_BUDGET_SECONDS", -1)
    fake = FakeClient([])
    cols = edge18.live_fields(Store(), NOW, HEADLINES, rows(), 91.0, 60, False, ask_client=fake, edge_root=tmp_path)
    assert fake.calls == 0 and cols["score_b18"] == "" and "budget_exhausted" in cols["b18_notes"]


def test_missing_edge_files_only_blank_their_own_blocks(tmp_path):
    inp = edge18.live_inputs(NOW, rows(30), 91.0, 2, "medium", tmp_path)
    assert "no fresh prediction market" in inp.pm and "unavailable" in inp.ovx and "no graded" in inp.track and inp.context == ""


def test_the_military_state_is_read_never_fetched_or_written():
    c = Store()
    c.tabs["bot17_military"] = [["fetched_utc", "published_utc", "page_url", "source", "state_json"],
                                ["a", "2026-12-07T12:00:00+00:00", "u", "usni_wp_json", json.dumps({"carriers": []})]]
    state, pub, src = edge18.load_military_readonly(c)
    assert state == {"carriers": []} and pub.startswith("2026-12-07") and src == "usni_stored:2026-12-07"
    assert edge18.load_military_readonly(Store())[2] == "usni_none" and c.written == {}
