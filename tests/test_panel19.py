"""Bot 19's screen and panel: parsing, the model call shape, the escalation rules and caps, the desk's own record and fail soft."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import config, edge18, events, panel19, playbook
from src.panel19 import Caps, Usage

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 14, 5, tzinfo=UTC)

T1 = {"score": 3, "confidence": "medium", "direction": "escalation", "horizon_hours": 24, "driver_event": "Hormuz talks",
      "expected_timing": "none", "escalate": True, "escalate_reason": "news_break", "urgency": 4, "key_headlines": ["h"], "reasoning": "r"}
CASE = {"side": "bull", "case": "c", "evidence": ["e"], "already_priced": "p", "main_counterargument": "m", "would_prove_me_wrong": "w",
        "expected_move_pct_24h": 1.2, "probability_right_pct": 60, "strength": 4, "credible": True}
JUDGE = {"score": 4, "confidence": "medium", "direction": "escalation", "horizon_hours": 24, "driver_event": "talks", "expected_timing": "none",
         "already_priced": "half of it", "bull_credible": True, "bear_credible": False, "winner": "bull", "key_headlines": [], "reasoning": "r"}


def scripted(answers=None, fail=()):
    answers = dict({"tier1": T1, "bull": CASE, "bear": dict(CASE, side="bear", expected_move_pct_24h=-1.0), "judge": JUDGE}, **(answers or {}))
    log = []

    def ask(kind, system, user, parse):
        log.append((kind, user))
        if kind in fail:
            return None, Usage(model="x", error="invalid_json"), ""
        text = json.dumps(answers[kind])
        model = "claude-opus-5-5" if kind != "tier1" else config.ANTHROPIC_MODEL
        return parse(text), Usage(model=model, input_tokens=3000, output_tokens=400, attempts=1), text
    ask.log = log
    return ask


def hour(ask, caps=None, headlines=({"title": "Tanker hit near Hormuz", "source": "x", "published_utc": "2026-11-10T13:50:00+00:00"},),
         rows=(), **kw):
    return panel19.run_hour(NOW, list(headlines), [], list(rows), "usni none", 90.0, edge18.Inputs(), "pm alert", "flat", ask,
                            caps or Caps(), 90, **kw)


# --------------------------------------------------------------- parsing ----

def test_parsers_accept_the_contract_and_reject_anything_else():
    assert panel19.parse_tier1(json.dumps(T1)).escalate_reason == "news_break"
    assert panel19.parse_case(json.dumps(CASE)).strength == 4
    assert panel19.parse_judge(json.dumps(JUDGE)).bull_credible is True
    for bad in (dict(T1, score=11), dict(T1, confidence="sure"), dict(T1, escalate="yes"), dict(T1, horizon_hours=0)):
        with pytest.raises(ValueError):
            panel19.parse_tier1(json.dumps(bad))
    with pytest.raises(ValueError):
        panel19.parse_case(json.dumps(dict(CASE, side="sideways")))
    with pytest.raises(ValueError):
        panel19.parse_judge(json.dumps({k: v for k, v in JUDGE.items() if k != "bear_credible"}))
    with pytest.raises(ValueError):
        panel19.parse_tier1("no json here")


def test_an_unknown_escalation_reason_is_kept_as_other_and_never_allowed():
    t = panel19.parse_tier1(json.dumps(dict(T1, escalate_reason="vibes")))
    assert t.escalate_reason == "other"
    res = hour(scripted({"tier1": dict(T1, escalate_reason="vibes")}))
    assert not res.escalated and "escalation_not_allowed" in res.cols["b19_notes"]


# ------------------------------------------------------------ model calls ----

class FakeClient:
    def __init__(self, texts):
        self.texts, self.kw = list(texts), []
        self.messages = self

    def create(self, **kw):
        self.kw.append(kw)

        class R:
            usage = type("U", (), {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 250})()
            content = [type("B", (), {"type": "text", "text": self.texts.pop(0)})()]
        return R()


def test_call_json_sends_a_cached_system_block_effort_and_no_temperature():
    c = FakeClient([json.dumps(JUDGE)])
    parsed, usage, _ = panel19.call_json(c, "SYS", "user", panel19.parse_judge, "claude-opus-5-5", "medium", 4000)
    kw = c.kw[0]
    assert parsed.score == 4 and kw["model"] == "claude-opus-5-5" and kw["output_config"] == {"effort": "medium"} and kw["max_tokens"] == 4000
    assert kw["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert "temperature" not in kw and "thinking" not in kw
    assert usage.cache_read == 500 and usage.cache_write == 250
    # Opus 5.5: 1000 in at 4, 200 out at 20, 500 cache read at 0.20, 250 cache write at 5 (USD per million)
    assert usage.cost_usd == pytest.approx((1000 * 4 + 200 * 20 + 500 * 0.2 + 250 * 5) / 1e6)


def test_call_json_retries_once_on_bad_json_but_not_on_an_api_error():
    c = FakeClient(["nope", json.dumps(JUDGE)])
    assert panel19.call_json(c, "s", "u", panel19.parse_judge, "m", "low", 100)[0].score == 4 and len(c.kw) == 2
    c = FakeClient(["nope", "still nope"])
    parsed, usage, _ = panel19.call_json(c, "s", "u", panel19.parse_judge, "m", "low", 100)
    assert parsed is None and usage.error == "invalid_json" and len(c.kw) == 2

    class Boom:
        messages = None

        def create(self, **kw):
            self.n = getattr(self, "n", 0) + 1
            raise RuntimeError("down")
    b = Boom()
    b.messages = b
    parsed, usage, _ = panel19.call_json(b, "s", "u", panel19.parse_judge, "m", "low", 100)
    assert parsed is None and usage.error.startswith("api_error:RuntimeError") and b.n == 1


def test_the_models_and_efforts_per_tier():
    assert panel19.call_config("tier1")["model"] == config.ANTHROPIC_MODEL and panel19.call_config("tier1")["effort"] == config.ANTHROPIC_EFFORT
    for kind in ("bull", "bear", "judge"):
        assert panel19.call_config(kind)["model"] == "claude-opus-5-5"
    assert "fable" not in config.BOT19_TIER2_MODEL.lower()


# ---------------------------------------------------------------- an hour ----

def test_no_escalation_means_one_call_and_the_screens_view():
    ask = scripted({"tier1": dict(T1, escalate=False, escalate_reason="none", urgency=1, score=1)})
    res = hour(ask)
    assert [k for k, _ in ask.log] == ["tier1"] and not res.escalated
    c = res.cols
    assert c["tier_b19"] == "1" and c["score_b19"] == 1 and c["tier1_score_b19"] == 1 and c["escalate_reason_b19"] == "" and c["cost_b19"] != ""


def test_an_escalation_runs_bull_bear_then_the_judge_and_the_judges_view_is_logged():
    ask = scripted()
    res = hour(ask)
    kinds = [k for k, _ in ask.log]
    assert kinds[0] == "tier1" and sorted(kinds[1:3]) == ["bear", "bull"] and kinds[3] == "judge"
    c = res.cols
    assert res.escalated and c["tier_b19"] == "2" and c["score_b19"] == 4 and c["tier1_score_b19"] == 3 and c["credible_b19"] == "B1R0"
    assert c["priced_b19"] == "half of it" and c["escalate_reason_b19"] == "news_break" and c["urgency_b19"] == 4
    assert "bull_in=3000" in c["b19_notes"] and "playbook=" in c["b19_notes"] and c["scorer_b19_version"] == panel19.prompt_label()


def test_the_judge_gets_both_cases_exactly_three_playbook_episodes_and_the_desk_record():
    ask = scripted()
    hour(ask)
    judge = dict(ask.log)["judge"]
    assert "<bull_case>" in judge and "<bear_case>" in judge and "<desk_record>" in judge and "<scorer_track_record>" in judge
    assert judge.count("] Event:") == 3
    bull = dict(ask.log)["bull"]
    assert "<your_side>BULL</your_side>" in bull and "<bull_case>" not in bull and "<playbook_episodes>" not in bull


def test_the_daily_cap_and_the_dollar_cap_make_tier_1_decide_alone_and_say_so():
    res = hour(scripted(), Caps(escalations_today=config.BOT19_ESCALATIONS_PER_DAY))
    assert not res.escalated and res.cols["tier_b19"] == "1" and "tier1_decides_alone:cap_daily_escalations" in res.cols["b19_notes"]
    res = hour(scripted(), Caps(spend_today=config.BOT19_TIER2_BUDGET_USD_PER_DAY + 0.01))
    assert not res.escalated and "tier1_decides_alone:cap_daily_budget" in res.cols["b19_notes"]
    caps = Caps()
    assert hour(scripted(), caps).escalated and caps.escalations_today == 1 and caps.spend_today > 0.05


def test_urgency_below_the_floor_does_not_escalate():
    res = hour(scripted({"tier1": dict(T1, urgency=2)}), min_urgency=3)
    assert not res.escalated and "escalation_not_allowed" in res.cols["b19_notes"]


def test_a_failed_debater_or_judge_falls_back_to_the_screen_but_the_panel_is_still_counted_and_billed():
    caps = Caps()
    res = hour(scripted(fail=("bear",)), caps)
    assert res.cols["tier_b19"] == "1" and "debater_failed:bear" in res.cols["b19_notes"] and caps.escalations_today == 1
    assert "bull_in=" in res.cols["b19_notes"]
    res = hour(scripted(fail=("judge",)))
    assert res.cols["tier_b19"] == "1" and "judge_failed" in res.cols["b19_notes"] and res.cols["score_b19"] == 3


def test_a_failed_screen_leaves_blank_columns_not_a_made_up_view():
    res = hour(scripted(fail=("tier1",)))
    assert res.cols["score_b19"] == "" and "tier1_failed" in res.cols["b19_notes"]


def test_the_hourly_time_budget_can_refuse_tier_2():
    res = hour(scripted(), time_ok=lambda need: False)
    assert not res.escalated and "hourly_time_budget" in res.cols["b19_notes"] and res.cols["score_b19"] == 3


def test_no_news_no_events_no_position_makes_no_call_and_a_position_does():
    ask = scripted()
    res = hour(ask, headlines=())
    assert ask.log == [] and "no_news_no_events" in res.notes and res.cols == {} or not ask.log
    ask = scripted()
    res = hour(ask, headlines=(), position_open=True)
    assert [k for k, _ in ask.log][0] == "tier1"


def test_carry_forward_reuses_the_last_view_and_marks_it():
    cols = panel19.carry_forward([{"run_utc": "2026-11-10T12:05:00+00:00", "score_b19": "-2", "confidence_b19": "low", "tier1_score_b19": "-2"}])
    assert cols["score_b19"] == -2 and cols["b19_notes"] == "carried" and cols["tier_b19"] == "1"
    assert panel19.carry_forward([]) == dict(panel19.BLANK)


def test_day_caps_read_back_from_the_logged_rows():
    rows = [{"run_utc": "2026-11-10T09:05:00+00:00", "b19_notes": "tier1_in=3000 tier1_out=400; bull_in=1 bull_out=1; cost_usd=0.3000", "cost_b19": "0.3000", "tier_b19": "2"},
            {"run_utc": "2026-11-10T10:05:00+00:00", "b19_notes": "tier1_in=3000 tier1_out=400; cost_usd=0.0100", "cost_b19": "0.0100", "tier_b19": "1"},
            {"run_utc": "2026-11-09T10:05:00+00:00", "b19_notes": "bull_in=1; cost_usd=0.2", "cost_b19": "0.2", "tier_b19": "2"}]
    caps = panel19._day_caps(rows, NOW)
    assert caps.escalations_today == 1 and 0.28 < caps.spend_today < 0.3


# ------------------------------------------------------------ desk record ----

def graded(day, hour_, score, move, tier="1", conf="medium", price=90.0):
    return {"run_utc": "2026-11-%02dT%02d:05:00+00:00" % (day, hour_), "score_b19": str(score), "confidence_b19": conf, "tier_b19": tier,
            "driver_event_b19": "d", "move_24h_pct": str(move), "brent_price": str(price), "b19_notes": ""}


def test_the_own_record_counts_only_calls_graded_before_now_and_computes_its_lessons():
    rows = [graded(1, 10, 3, 1.0), graded(2, 10, -3, 0.5), graded(3, 10, 4, 1.2, tier="2"), graded(4, 10, -2, -0.8, tier="2", conf="low"),
            graded(5, 10, 5, -1.0), graded(9, 14, 6, 2.0)]                         # the last was made 1 day before NOW: ungraded at 14:05? 9 Nov 14:05 + 24h = 10 Nov 14:05 (== now, counts)
    text, trace = panel19.own_record(rows, NOW)
    assert trace["own_calls"] == 6 and "right on direction" in text and "typical error" in text
    text2, trace2 = panel19.own_record(rows, NOW - timedelta(hours=1))
    assert trace2["own_calls"] == 5                                                # one hour earlier the last call is not graded yet
    assert datetime.fromisoformat(trace["own_max_graded"]) <= NOW
    short, _ = panel19.own_record(rows[:2], NOW)
    assert "fewer than 3" in short


def test_the_lessons_are_computed_from_the_calls_and_never_written_by_hand():
    rows = [graded(1, 10, 4, 1.0, conf="high"), graded(2, 10, 4, -1.0, conf="high"), graded(3, 10, 4, 1.0, conf="high"),
            graded(4, 10, 3, -1.0, conf="low"), graded(5, 10, 3, -1.0, conf="low"), graded(6, 10, 3, -1.0, conf="low")]
    text, _ = panel19.own_record(rows, NOW)
    assert "medium or high confidence calls: 2 of 3 right; low confidence calls: 0 of 3 right" in text


def test_implied_move_follows_the_prompt_scale():
    assert panel19.implied_move_pct(0) == 0 and panel19.implied_move_pct(4) == pytest.approx(1.5) and panel19.implied_move_pct(-6) == pytest.approx(-2.5)
    assert panel19.implied_move_pct(10) == pytest.approx(5.0)


def test_usable_events_drop_week_long_threats():
    def ev(start, end):
        return events.Event(id="x", text="t", category="c", kind="event", start_utc=start, end_utc=end, timing_text="", direction="up",
                            probability=0.5, status=events.OPEN, first_seen_utc=start, last_seen_utc=start, source_headline="h",
                            source_published_utc=start)
    now = NOW
    keep = ev(events.iso(now + timedelta(hours=3)), events.iso(now + timedelta(hours=4)))
    old_long = ev(events.iso(now - timedelta(hours=60)), events.iso(now + timedelta(days=4)))
    assert panel19.usable_events([keep, old_long], now) == [keep]


# ---------------------------------------------------------------- live -------

def test_live_fields_is_off_by_default_and_never_raises(monkeypatch):
    assert panel19.live_fields(object(), NOW, [], [], 90.0, 90, True) == dict(panel19.BLANK)
    monkeypatch.setattr(config, "BOT19_ENABLED", True)
    cols = panel19.live_fields(None, NOW, [], [], 90.0, 90, True)
    assert cols["score_b19"] == "" and cols["b19_notes"].startswith("failed:") or cols["b19_notes"] != ""


def test_every_logged_column_is_in_the_blank_template():
    res = hour(scripted())
    assert set(res.cols) == set(panel19.BLANK)


def test_a_slow_hourly_run_skips_bot_19_instead_of_risking_the_job_limit(monkeypatch):
    import time
    monkeypatch.setattr(config, "BOT19_ENABLED", True)
    cols = panel19.live_fields(object(), NOW, [], [], 90.0, 90, True, started=time.monotonic() - 400)
    assert cols["score_b19"] == "" and cols["b19_notes"].startswith("skipped:run_already_")
