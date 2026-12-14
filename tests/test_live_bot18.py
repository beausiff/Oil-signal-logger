"""Bot 18 in the hourly run: its columns and tab, and proof that it can only ever fail soft and cannot
touch Bot 1, Bot 17 or the OANDA mirror."""
import json

import pytest

from src import anticipation, config, edge18, main
from src.sheets import BOT17_EVENTS, BOT18_EVENTS, SIGNALS
from tests.test_anticipation import FakeClient
from tests.test_live_bot17 import EXTRACT, FORECAST, TITLE, run_hour
from tests.test_main import _FrozenDatetime, fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401

B18_FORECAST = dict(FORECAST, score=-3, driver_event="Odds of a ceasefire jumped")


@pytest.fixture
def b18_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)
    client = FakeClient([json.dumps(EXTRACT), json.dumps(B18_FORECAST)])
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: client)
    # no real committed edge files in a unit test
    real = edge18.live_inputs
    monkeypatch.setattr(edge18, "live_inputs", lambda now, rows, price, a, c, root=None: real(now, rows, price, a, c, tmp_path))
    return client


def test_a_live_run_logs_the_b18_columns_and_its_own_events_tab(wired, monkeypatch, b18_on):
    row = run_hour(wired, monkeypatch)
    assert row["score_b18"] == -3 and row["driver_event_b18"] == "Odds of a ceasefire jumped" and row["horizon_b18"] == 24
    assert row["scorer_b18_version"] == edge18.prompt_label()
    assert "cost_usd=" in row["b18_notes"] and "events_open=1" in row["b18_notes"] and "usni_none" in row["b18_notes"]
    assert b18_on.calls == 2
    table = wired.tables[BOT18_EVENTS]
    assert table[0][0] == "id" and "UN Security Council votes" in table[1][3]
    assert BOT17_EVENTS not in wired.tables                      # Bot 17 is off in this test and Bot 18 never writes its tab
    assert row["score_b17"] == ""


def test_bot_18_cannot_change_what_bot_1_does(wired, monkeypatch, b18_on):
    with_b18 = run_hour(wired, monkeypatch, score=8)
    wired2 = type(wired)()
    monkeypatch.setattr(main.sheets, "open_client", lambda dry_run=False: wired2)
    monkeypatch.setattr(config, "BOT18_ENABLED", False)
    without = run_hour(wired2, monkeypatch, score=8)
    for col in ("action", "position_after", "score", "confidence", "brent_price", "score_b2"):
        assert with_b18[col] == without[col], col
    assert wired.get_state()["entry_price"] == wired2.get_state()["entry_price"]
    assert without["score_b18"] == "" and without["b18_notes"] == ""


def test_the_scorer_a_score_of_the_hour_reaches_the_room_to_run_block(wired, monkeypatch, b18_on):
    run_hour(wired, monkeypatch, score=3)
    sent = b18_on.last["messages"][0]["content"]
    assert "<room_to_run_vs_already_priced>" in sent and "<prediction_markets>" in sent and "no fresh prediction market" in sent


def test_a_model_that_cannot_be_reached_leaves_blank_columns_and_a_healthy_run(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)

    def no_client(timeout=None):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    monkeypatch.setattr(anticipation, "make_client", no_client)
    row = run_hour(wired, monkeypatch)
    assert row["score_b18"] == "" and row["b18_notes"].startswith("failed:RuntimeError")
    assert row["action"] == "flat" and row["score"] == 2


def test_invalid_model_output_leaves_a_blank_score_but_keeps_the_note(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: FakeClient(["nope"] * 4))
    row = run_hour(wired, monkeypatch)
    assert row["score_b18"] == "" and "extract_failed" in row["b18_notes"] and "forecast_failed" in row["b18_notes"]


def test_a_crash_inside_bot_18_does_not_fail_the_run(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT18_ENABLED", True)

    def boom(*a, **k):
        raise ValueError("bug")
    monkeypatch.setattr(edge18, "live_inputs", boom)
    monkeypatch.setattr(anticipation, "make_client", lambda timeout=None: FakeClient([json.dumps(EXTRACT)]))
    row = run_hour(wired, monkeypatch)
    assert row["score_b18"] == "" and row["b18_notes"].startswith("failed:ValueError") and row["score"] == 2


def test_bot_17_and_bot_18_run_side_by_side_and_keep_their_own_columns(wired, monkeypatch, b18_on):
    import requests
    from tests.test_live_bot17 import Get
    monkeypatch.setattr(config, "BOT17_ENABLED", True)
    monkeypatch.setattr(requests, "get", Get())
    b18_on.answers[:0] = [json.dumps(EXTRACT), json.dumps(FORECAST)]        # Bot 17 asks first
    row = run_hour(wired, monkeypatch)
    assert row["score_b17"] == 5 and row["score_b18"] == -3
    assert BOT17_EVENTS in wired.tables and BOT18_EVENTS in wired.tables


def test_the_signals_layout_keeps_every_earlier_column_in_place():
    from src.sheets import SCHEMAS
    cols = SCHEMAS[SIGNALS]
    assert cols[41] == "b17_notes" and cols[42] == "score_b18" and cols[50] == "b18_notes"      # Bot 19 columns follow, see test_live_bot19
    from src import feed_b
    assert feed_b.SIGNALS_B_SCHEMA == cols[:25] + ["feed"]                      # signals_b is pinned to the first 25 columns
