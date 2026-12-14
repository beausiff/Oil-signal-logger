"""The Bot 19 backtest harness: the call cache and caps, no lookahead checks, the selection discipline and a small end to end
run on the real banked headlines with a scripted model (no network, no key)."""
import json

import pytest

from scripts import backtest_bot17 as b17
from scripts import backtest_bot19 as bb
from scripts import backtest_feedb as bf
from src import config, panel19
from src.panel19 import Usage


def scripted_factory():
    state = {"n": 0}

    def factory(run_utc):
        def ask(kind, system, user, parse):
            state["n"] += 1
            if kind == "tier1":
                esc = state["n"] % 5 == 0
                p = {"score": 4 if state["n"] % 7 == 0 else -4 if state["n"] % 11 == 0 else 1, "confidence": "medium", "direction": "neutral",
                     "horizon_hours": 24, "driver_event": "talks", "expected_timing": "none", "escalate": esc,
                     "escalate_reason": "news_break" if esc else "none", "urgency": 3 if esc else 1, "key_headlines": [], "reasoning": "x"}
            elif kind in ("bull", "bear"):
                p = {"side": kind, "case": "c", "evidence": ["a"], "already_priced": "p", "main_counterargument": "m", "would_prove_me_wrong": "w",
                     "expected_move_pct_24h": 1, "probability_right_pct": 55, "strength": 3, "credible": True}
            elif kind == "judge":
                p = {"score": -4 if state["n"] % 2 else 5, "confidence": "medium", "direction": "neutral", "horizon_hours": 24, "driver_event": "d",
                     "expected_timing": "none", "already_priced": "some", "bull_credible": True, "bear_credible": state["n"] % 3 == 0, "winner": "bull",
                     "key_headlines": [], "reasoning": "r"}
            else:
                p = {"events": [], "updates": []}
            text = json.dumps(p)
            model = "claude-opus-5-5" if kind in ("bull", "bear", "judge") else config.ANTHROPIC_MODEL
            return parse(text), Usage(model=model, input_tokens=3000, output_tokens=500, attempts=1), text
        return ask
    return factory


@pytest.fixture(scope="module")
def replayed():
    rows, by_run, states = bb.load_all()
    rows = rows[:140]
    res = bb.replay(rows, by_run, states, scripted_factory(), bb.Bot17Answers(), bb.load_stores())
    return rows, res


def test_a_small_replay_on_the_banked_month_builds_the_report(replayed, tmp_path):
    rows, res = replayed
    assert res.done == 140 and len(res.rows_out) == 140 and not res.stopped
    assert any(r["tier_b19"] == "2" for r in res.rows_out) and any(r["tier_b19"] == "1" for r in res.rows_out)
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    text = bb.build_report(res, rows, cache, 0, [])
    for section in ("COST AND CAPS", "1. ESCALATIONS", "2. SCORE DISTRIBUTIONS", "3. THE RULES AND THE CHOICE", "4. IN SAMPLE AND OUT OF SAMPLE",
                    "5. EVERY TRADE", "6. DOES THE SCORE PREDICT", "7. ABLATION", "8. NO LOOKAHEAD CHECK", "9. WHAT THIS ADDS UP TO",
                    "FAR TOO LITTLE TO PROVE ANYTHING", "PROMPTS AS RUN"):
        assert section in text, section
    for line in ("hours whose newest prediction market point was logged after the hour: 0", "hours whose OVX value was dated or known after the hour: 0",
                 "hours whose self grading track record used a grade completed after the hour: 0",
                 "hours whose own desk record used a call graded after the hour: 0",
                 "hours that showed a playbook episode whose outcome was not complete by the hour: 0"):
        assert line in text, line


def test_the_daily_cap_of_six_holds_in_the_replay(replayed):
    _rows, res = replayed
    per_day = {}
    for r in res.rows_out:
        if "bull_in=" in r["b19_notes"]:
            per_day[r["run_utc"][:10]] = per_day.get(r["run_utc"][:10], 0) + 1
    assert per_day and max(per_day.values()) <= config.BOT19_ESCALATIONS_PER_DAY


def test_a_screen_only_run_is_available_from_the_same_rows(replayed):
    from scripts import bot19
    _rows, res = replayed
    part = b17.race_view(res.rows_out)
    full = bot19.run_config(part, dict(bot19.DEFAULT, urgency=2))
    only = bot19.run_config(part, dict(bot19.DEFAULT, urgency=99))
    assert full["balance_now"] > 0 and only["balance_now"] > 0


class Counter:
    def __init__(self, cap):
        self.used, self.cap = 0, cap

    @property
    def remaining(self):
        return self.cap - self.used

    def consume(self):
        self.used += 1


def test_the_cache_reuses_an_answer_only_for_the_same_message_and_counts_before_each_call(tmp_path):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    counter = Counter(10)
    judge = {"score": 1, "confidence": "low", "direction": "neutral", "horizon_hours": 24, "driver_event": "d", "expected_timing": "none",
             "already_priced": "p", "bull_credible": True, "bear_credible": True, "winner": "neither", "key_headlines": [], "reasoning": "r"}

    class Client:
        def __init__(self):
            self.n = 0
            self.messages = self

        def create(self, **kw):
            counter.consume()
            self.n += 1
            return type("R", (), {"usage": type("U", (), {"input_tokens": 100, "output_tokens": 50})(),
                                  "content": [type("B", (), {"type": "text", "text": json.dumps(judge)})()]})()
    c = Client()
    clients = {"tier1": c, "bull": c, "bear": c, "judge": c}
    ask_for = bb.make_ask_for(cache, clients, counter)
    run = "2026-11-03T10:05:00+00:00"
    assert ask_for(run)("judge", "sys", "msg one", panel19.parse_judge)[0].score == 1 and counter.used == 1
    assert ask_for(run)("judge", "sys", "msg one", panel19.parse_judge)[0].score == 1 and counter.used == 1       # replayed, no call
    ask_for(run)("judge", "sys", "msg two", panel19.parse_judge)
    assert counter.used == 2                                                                                    # a different message asks again
    again = bb.CallCache(str(tmp_path / "c.jsonl"))
    assert (run, "judge") in again.hits and again.spend_usd() > 0                                               # resumable from the file


def test_offline_the_ask_stops_the_simulation_instead_of_inventing_an_answer(tmp_path):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    with pytest.raises(bf.StopSimulation):
        bb.make_ask_for(cache, None, None)("2026-11-03T10:05:00+00:00")("tier1", "s", "u", panel19.parse_tier1)


def test_the_call_cap_and_the_spend_cap_stop_the_run(tmp_path, monkeypatch):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    counter = Counter(2)
    with pytest.raises(bf.StopSimulation, match="cap"):
        bb.make_ask_for(cache, {"tier1": object()}, counter)("2026-11-03T10:05:00+00:00")("tier1", "s", "u", panel19.parse_tier1)
    monkeypatch.setattr(bb, "MAX_SPEND_USD", 0.0)
    with pytest.raises(bf.StopSimulation, match="spend cap"):
        bb.make_ask_for(cache, {"tier1": object()}, Counter(100))("2026-11-03T10:05:00+00:00")("tier1", "s", "u", panel19.parse_tier1)


def test_the_hard_caps_are_the_ones_the_owner_set():
    assert bb.MAX_CALLS == 2500 and bb.MAX_SPEND_USD == 40.0
    assert config.BOT19_ESCALATIONS_PER_DAY == 6 and config.BOT19_TIER2_BUDGET_USD_PER_DAY == 1.50
