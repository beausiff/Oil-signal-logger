"""Bot 17's prompts, parsing, the two step run and the model call plumbing. No network."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import anticipation, events, scorer

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, 5, tzinfo=UTC)

FORECAST = {"score": -4, "confidence": "medium", "direction": "de_escalation", "horizon_hours": 30,
            "driver_event": "House war powers vote", "expected_timing": "2026-12-10T15:00:00Z",
            "key_headlines": ["House to vote on war powers Thursday"], "new_information": True,
            "reasoning": "Vote likely to pass; price has not moved yet."}
EXTRACT = {"events": [{"event": "House votes on the war powers resolution", "category": "vote",
                       "start_utc": "2026-12-10T15:00:00Z", "end_utc": "2026-12-10T22:00:00Z", "timing_text": "Thursday",
                       "direction": "down", "probability": 0.8, "source_headline": "House to vote on war powers Thursday",
                       "existing_id": None},
                      {"event": "Invented thing", "category": "vote", "start_utc": "2026-12-10T15:00:00Z",
                       "end_utc": "2026-12-10T22:00:00Z", "direction": "up", "probability": 0.5,
                       "source_headline": "A headline that was never given", "existing_id": None}],
           "updates": []}
HEADLINES = [{"title": "House to vote on war powers Thursday", "source": "Reuters", "published_utc": "2026-12-09T11:50:00+00:00"}]


def scripted(extract=EXTRACT, forecast=FORECAST, fail=()):
    seen = []

    def ask(kind, system, user, parse):
        seen.append((kind, system, user))
        if kind in fail:
            return None, scorer.Usage(error="invalid_json", attempts=2), "garbage"
        text = json.dumps(extract if kind == "extract" else forecast)
        return parse(text), scorer.Usage(input_tokens=2000, output_tokens=150, attempts=1), text

    ask.seen = seen
    return ask


def rows(n=30):
    return [{"run_utc": (NOW - timedelta(hours=n - i)).isoformat(), "brent_price": str(90 + i * 0.1), "score": "2",
             "key_headlines": "x | y"} for i in range(n)]


# ------------------------------------------------------------- the prompts --

def test_the_two_prompts_exist_and_are_not_prompt_a_or_b():
    a, b = scorer.load_system_prompt(), scorer.load_system_prompt_b()
    ext, fc = anticipation.load_extract_prompt(), anticipation.load_forecast_prompt()
    assert ext not in (a, b) and fc not in (a, b)
    assert hashlib.sha256(a.encode()).hexdigest().startswith("391f907a")     # untouched, see test_scorer_b


def test_the_forecast_prompt_is_symmetric_and_asks_for_the_new_fields():
    p = anticipation.load_forecast_prompt()
    for must in ("no long bias", "Be symmetric", "Fade a move that is already priced", "horizon_hours", "driver_event",
                 "expected_timing", "scheduled catalyst is worth positioning for", "-10 to +10"):
        assert must in p, must
    assert "11 December" not in p and "Netanyahu" not in p          # no hindsight from the case that motivated it


def test_the_extraction_prompt_demands_a_quoted_source_and_logs_both_directions():
    p = anticipation.load_extract_prompt()
    assert "source_headline" in p and "character for character" in p and "existing_id" in p
    assert "ceasefire vote or a production increase is as loggable" in p


def test_the_version_label_changes_with_either_prompt():
    assert anticipation.prompt_label().startswith("b17v1:") and len(anticipation.prompt_label()) == len("b17v1:") + 12


# ------------------------------------------------------------------ parsing --

def test_a_valid_forecast_parses_and_the_timing_is_normalised():
    f = anticipation.parse_forecast("noise " + json.dumps(FORECAST))
    assert f.score == -4 and f.horizon_hours == 30 and f.expected_timing == "2026-12-10T15:00:00+00:00"
    assert anticipation.parse_forecast(json.dumps(dict(FORECAST, expected_timing="none"))).expected_timing == ""
    assert anticipation.parse_forecast(json.dumps(dict(FORECAST, expected_timing="sometime"))).expected_timing == ""
    assert anticipation.parse_forecast(json.dumps(dict(FORECAST, driver_event=""))).driver_event == "none"


@pytest.mark.parametrize("change", [
    {"score": 11}, {"score": "5"}, {"score": True}, {"confidence": "sure"}, {"direction": "up"},
    {"horizon_hours": 0}, {"horizon_hours": 100}, {"horizon_hours": "24"}, {"new_information": "yes"}, {"key_headlines": "x"},
])
def test_invalid_forecasts_are_rejected(change):
    with pytest.raises(ValueError):
        anticipation.parse_forecast(json.dumps(dict(FORECAST, **change)))


def test_no_json_is_rejected():
    for text in ("", "no braces", "[1, 2]"):
        with pytest.raises(ValueError):
            anticipation.parse_forecast(text)


def test_extraction_needs_an_events_list():
    items, updates = anticipation.parse_extraction(json.dumps({"events": []}))
    assert items == [] and updates == []
    with pytest.raises(ValueError):
        anticipation.parse_extraction(json.dumps({"updates": []}))


# -------------------------------------------------------------------- steps --

def test_a_step_logs_the_good_event_drops_the_invented_one_and_forecasts():
    ask = scripted()
    res = anticipation.run_step(NOW, HEADLINES, [], rows(), "(military)", 93.0, [], ask)
    assert [e.text for e in res.log] == ["House votes on the war powers resolution"]
    assert res.counts["added"] == 1 and res.counts["dropped"] == 1
    assert res.forecast.score == -4
    kinds = [k for k, _, _ in ask.seen]
    assert kinds == ["extract", "forecast"]
    forecast_message = ask.seen[1][2]
    for section in ("<new_headlines>", "<event_log>", "House votes on the war powers resolution", "<seven_day_trend>",
                    "<military_positioning>", "<price_path>", "<your_last_forecasts>", "Wednesday"):
        assert section in forecast_message, section
    assert "in 26.9h" in forecast_message                      # the catalyst is on the clock the model reads
    assert res.cost_usd == pytest.approx(2 * (2000 * 2.0 + 150 * 10.0) / 1_000_000)


def test_the_extraction_call_sees_the_open_log_with_ids():
    ask = scripted()
    first = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], ask)
    ask2 = scripted(extract={"events": []})
    anticipation.run_step(NOW + timedelta(hours=1), HEADLINES, first.log, rows(), "", 93.0, [], ask2)
    assert "id=%s" % first.log[0].id in ask2.seen[0][2]


def test_a_failed_extraction_keeps_the_log_and_still_forecasts():
    ask = scripted(fail=("extract",))
    res = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], ask)
    assert res.log == [] and res.forecast is not None
    assert any(n.startswith("extract_failed") for n in res.notes)


def test_a_failed_forecast_leaves_no_forecast_but_keeps_the_events():
    ask = scripted(fail=("forecast",))
    res = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], ask)
    assert res.forecast is None and len(res.log) == 1
    cols = anticipation.forecast_columns(res, "usni:2026-12-07")
    assert cols["score_b17"] == "" and "forecast_failed" in cols["b17_notes"] and "events_open=1" in cols["b17_notes"]


def test_no_news_and_nothing_coming_makes_no_call():
    ask = scripted()
    res = anticipation.run_step(NOW, [], [], rows(), "", 93.0, [], ask)
    assert ask.seen == [] and res.forecast is None and "no_news_no_events" in res.notes


def test_no_news_with_a_logged_event_ahead_still_forecasts_without_extracting():
    first = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], scripted())
    ask = scripted()
    res = anticipation.run_step(NOW + timedelta(hours=1), [], first.log, rows(), "", 93.0, [], ask)
    assert [k for k, _, _ in ask.seen] == ["forecast"] and res.forecast is not None


def test_events_that_have_passed_leave_the_log_before_the_forecast_reads_it():
    first = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], scripted())
    later = NOW + timedelta(days=3)
    ask = scripted(extract={"events": []})
    res = anticipation.run_step(later, HEADLINES, first.log, rows(), "", 93.0, [], ask)
    assert res.log[0].status == "expired"
    assert "nothing logged" in ask.seen[1][2]


def test_forecast_columns_carry_the_new_fields_and_the_cost():
    res = anticipation.run_step(NOW, HEADLINES, [], rows(), "", 93.0, [], scripted())
    cols = anticipation.forecast_columns(res, "usni:2026-12-07")
    assert cols["score_b17"] == -4 and cols["horizon_b17"] == 30 and cols["driver_event_b17"] == "House war powers vote"
    assert cols["expected_timing_b17"] == "2026-12-10T15:00:00+00:00" and cols["scorer_b17_version"] == anticipation.prompt_label()
    assert "cost_usd=0.0" in cols["b17_notes"] and "military=usni:2026-12-07" in cols["b17_notes"]
    assert set(cols) == set(anticipation.BLANK)


def test_carry_forward_reuses_the_last_forecast_and_says_so():
    prior = [{"run_utc": "2026-12-09T11:05:00+00:00", "score_b17": "-4", "confidence_b17": "medium", "direction_b17": "de_escalation",
              "horizon_b17": "30", "driver_event_b17": "vote", "expected_timing_b17": "2026-12-10T15:00:00+00:00", "scorer_b17_version": "v"}]
    cols = anticipation.carry_forward(prior)
    assert cols["score_b17"] == -4 and cols["reasoning_b17"].startswith("carried from") and cols["b17_notes"] == "carried"
    assert anticipation.carry_forward([]) == anticipation.BLANK


# ------------------------------------------------------------- call plumbing --

class FakeClient:
    """A client whose answers are scripted per call."""
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        self.last = kw
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a

        class R:
            usage = type("U", (), {"input_tokens": 100, "output_tokens": 20})()
            content = [type("B", (), {"type": "text", "text": a})()]
        return R()


def test_call_json_uses_the_scorer_model_and_effort_and_returns_text():
    c = FakeClient([json.dumps(FORECAST)])
    parsed, usage, text = anticipation.call_json(c, "sys", "user", anticipation.parse_forecast)
    assert parsed.score == -4 and usage.input_tokens == 100 and text.startswith("{")
    from src import config
    assert c.last["model"] == config.ANTHROPIC_MODEL and c.last["output_config"] == {"effort": config.ANTHROPIC_EFFORT}
    assert c.last["max_tokens"] == config.BOT17_MAX_TOKENS


def test_call_json_retries_once_on_bad_json_then_gives_up():
    c = FakeClient(["not json", json.dumps(FORECAST)])
    assert anticipation.call_json(c, "s", "u", anticipation.parse_forecast)[0].score == -4 and c.calls == 2
    c = FakeClient(["not json", "still not"])
    parsed, usage, _ = anticipation.call_json(c, "s", "u", anticipation.parse_forecast)
    assert parsed is None and usage.error == "invalid_json" and c.calls == 2


def test_call_json_survives_api_errors():
    c = FakeClient([RuntimeError("boom"), RuntimeError("boom again")])
    parsed, usage, _ = anticipation.call_json(c, "s", "u", anticipation.parse_forecast)
    assert parsed is None and usage.error.startswith("api_error:RuntimeError")
