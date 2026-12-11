"""Bot 17 in the hourly run: its columns and tabs, and proof that it can only ever fail soft."""
import json

import pytest
import requests

from src import anticipation, config, main, military
from src.sheets import BOT17_EVENTS, BOT17_MILITARY, SIGNALS
from tests.test_anticipation import FakeClient
from tests.test_main import _FrozenDatetime, fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401
from tests.test_military import PAGE, post

TITLE = "Tanker struck in the Red Sea"
EXTRACT = {"events": [{"event": "UN Security Council votes on a Red Sea shipping resolution", "category": "vote",
                       "start_utc": "2026-09-17T15:00:00Z", "end_utc": "2026-09-17T20:00:00Z", "timing_text": "Thursday",
                       "direction": "down", "probability": 0.7, "source_headline": TITLE, "existing_id": None}], "updates": []}
FORECAST = {"score": 5, "confidence": "medium", "direction": "escalation", "horizon_hours": 24,
            "driver_event": "UN Security Council vote", "expected_timing": "2026-09-17T15:00:00Z",
            "key_headlines": [TITLE], "new_information": True, "reasoning": "test"}


class Get:
    """requests.get stand in for the USNI WordPress API."""
    def __init__(self, status=200):
        self.status, self.calls = status, 0

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls += 1

        class R:
            status_code = self.status

            def json(_):
                return [post("2026-09-14T14:00:00", "2026-09-14T19:00:00", slug="usni-news-fleet-and-marine-tracker-sep-14-2026")]
        return R()


@pytest.fixture
def b17_on(monkeypatch):
    monkeypatch.setattr(config, "BOT17_ENABLED", True)
    client = FakeClient([json.dumps(EXTRACT), json.dumps(FORECAST)])
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: client)
    get = Get()
    monkeypatch.setattr(requests, "get", get)
    return client, get


def run_hour(wired, monkeypatch, score=2):
    wire_news(monkeypatch, [fake_headline(TITLE)])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, score)
    assert main.run() == 0
    return wired.records(SIGNALS)[-1]


def test_a_live_run_logs_the_forecast_the_events_and_the_usni_state(wired, monkeypatch, b17_on):
    client, get = b17_on
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == 5 and row["driver_event_b17"] == "UN Security Council vote" and row["horizon_b17"] == 24
    assert row["expected_timing_b17"] == "2026-09-17T15:00:00+00:00" and row["scorer_b17_version"] == anticipation.prompt_label()
    assert "cost_usd=" in row["b17_notes"] and "usni:2026-09-14" in row["b17_notes"] and "events_open=1" in row["b17_notes"]
    assert client.calls == 2 and get.calls == 1
    table = wired.tables[BOT17_EVENTS]
    assert table[0][0] == "id" and "UN Security Council votes" in table[1][3]
    mil = wired.records(BOT17_MILITARY)
    assert len(mil) == 1 and mil[0]["source"] == "usni_wp_json" and "George Washington" in mil[0]["state_json"]


def test_bot_17_cannot_change_what_bot_1_does(wired, monkeypatch, b17_on):
    with_b17 = run_hour(wired, monkeypatch, score=8)
    wired2 = type(wired)()
    monkeypatch.setattr(main.sheets, "open_client", lambda dry_run=False: wired2)
    monkeypatch.setattr(config, "BOT17_ENABLED", False)
    without = run_hour(wired2, monkeypatch, score=8)
    for col in ("action", "position_after", "score", "confidence", "brent_price", "score_b2"):
        assert with_b17[col] == without[col], col
    assert wired.get_state()["entry_price"] == wired2.get_state()["entry_price"]
    assert without["score_b17"] == "" and without["b17_notes"] == ""


def test_a_model_that_cannot_be_reached_leaves_blank_columns_and_a_healthy_run(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT17_ENABLED", True)
    monkeypatch.setattr(requests, "get", Get())

    def no_client(timeout=None):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    monkeypatch.setattr(anticipation, "make_client", no_client)
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == "" and row["b17_notes"].startswith("failed:RuntimeError")
    assert row["action"] == "flat" and row["score"] == 2


def test_invalid_model_output_leaves_a_blank_score_but_keeps_the_note(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT17_ENABLED", True)
    monkeypatch.setattr(requests, "get", Get())
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: FakeClient(["nope"] * 4))
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == "" and "extract_failed" in row["b17_notes"] and "forecast_failed" in row["b17_notes"]


def test_a_blocked_usni_falls_back_to_headlines_and_says_so(wired, monkeypatch, b17_on):
    monkeypatch.setattr(requests, "get", Get(status=403))
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == 5 and "usni_failed(RuntimeError:usni_http_403),headlines_only" in row["b17_notes"]
    assert wired.records(BOT17_MILITARY) == []


def test_usni_is_fetched_at_most_every_six_hours(wired, monkeypatch, b17_on):
    client, get = b17_on
    client.answers += [json.dumps(EXTRACT), json.dumps(FORECAST)]
    run_hour(wired, monkeypatch)
    from datetime import timedelta
    _FrozenDatetime.now_value += timedelta(hours=2)
    run_hour(wired, monkeypatch)
    assert get.calls == 1
    _FrozenDatetime.now_value += timedelta(hours=5)
    client.answers += [json.dumps(EXTRACT), json.dumps(FORECAST)]
    run_hour(wired, monkeypatch)
    assert get.calls == 2
    assert [r["source"] for r in wired.records(BOT17_MILITARY)] == ["usni_wp_json", "usni_unchanged"]


def test_the_budget_stops_the_calls_not_the_run(wired, monkeypatch, b17_on):
    import time
    monkeypatch.setattr(config, "BOT17_BUDGET_SECONDS", -1)
    client, _ = b17_on
    row = run_hour(wired, monkeypatch)
    assert client.calls == 0 and row["score_b17"] == "" and "budget_exhausted" in row["b17_notes"]


def test_no_new_headlines_and_no_events_carries_the_last_forecast(wired, monkeypatch, b17_on):
    client, _ = b17_on
    wired.append(SIGNALS, [{"run_utc": "2026-09-16T16:05:00+00:00", "score": 4, "confidence": "medium", "direction": "escalation",
                            "reasoning": "earlier", "score_b17": 3, "confidence_b17": "low", "direction_b17": "neutral",
                            "driver_event_b17": "none"}])
    wire_news(monkeypatch, [])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 0)
    assert main.run() == 0
    row = wired.records(SIGNALS)[-1]
    assert row["score_b17"] == 3 and row["reasoning_b17"].startswith("carried") and client.calls == 0


def test_the_switch_turns_it_all_off(wired, monkeypatch, b17_on):
    monkeypatch.setattr(config, "BOT17_ENABLED", False)
    client, get = b17_on
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == "" and client.calls == 0 and get.calls == 0


def test_a_dry_run_makes_the_calls_but_writes_no_usni_row(wired, monkeypatch, b17_on):
    client, get = b17_on
    wire_news(monkeypatch, [fake_headline(TITLE)])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 2)
    assert main.run(dry_run=True) == 0
    assert wired.records(BOT17_MILITARY) == []
