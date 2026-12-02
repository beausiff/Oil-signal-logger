"""The scorer B backtest wiring: A's cached answer is what the simulation sees, B is asked
only on the wanted hours, once, under the cap."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from scripts import backtest_feedb as bf
from scripts import backtest_scorer_b as bsb
from src import scorer


def a_entry(run, score=2):
    return {"run_utc": run, "ok": True,
            "score": {"score": score, "confidence": "low", "direction": "neutral", "key_headlines": [],
                      "new_information": False, "reasoning": "a"},
            "usage": {"in": 1000, "out": 100, "attempts": 1, "error": ""}}


class FakeClient:
    def __init__(self, counter):
        self.messages = bf._CountedMessages(self, counter)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs["system"][:20])

        class Block:
            type = "text"
            text = json.dumps({"score": 6, "confidence": "high", "direction": "escalation", "key_headlines": [],
                               "new_information": True, "reasoning": "b"})

        class Usage:
            input_tokens, output_tokens = 1200, 90

        class Response:
            content = [Block()]
            usage = Usage()
            stop_reason = "end_turn"
        return Response()


def setup(tmp_path, runs, cap=750):
    a_path = tmp_path / "a.jsonl"
    a_path.write_text("".join(json.dumps(a_entry(r)) + "\n" for r in runs))
    a_cache, b_cache = bf.ScoreCache(str(a_path)), bf.ScoreCache(str(tmp_path / "b.jsonl"))
    calls = bf.RequestCounter(str(tmp_path / "calls.txt"), cap, "model call")
    return a_cache, b_cache, calls, FakeClient(calls)


def test_stride_picks_every_nth_hour():
    start = datetime(2026, 11, 2, 2, 5, tzinfo=timezone.utc)
    times = [start + timedelta(hours=i) for i in range(10)]
    assert bsb.wanted_runs(times, 4) == {times[0].isoformat(), times[4].isoformat(), times[8].isoformat()}
    assert len(bsb.wanted_runs(times, 1)) == 10


def test_b_is_asked_only_on_wanted_hours_once_and_a_is_what_the_simulation_sees(tmp_path):
    runs = ["r1", "r2", "r3"]
    a_cache, b_cache, calls, client = setup(tmp_path, runs)
    current = {"run_utc": ""}
    fn = bsb.make_dual_score_fn(a_cache, b_cache, current, client, calls, {"r1", "r3"}, "PROMPT B TEXT")
    seen = []
    for r in runs + ["r1"]:
        current["run_utc"] = r
        score, usage = fn([{"title": "t"}], [], window_minutes=60)
        seen.append(score.score)
    assert seen == [2, 2, 2, 2]                       # always scorer A's cached answer
    assert sorted(b_cache.hits) == ["r1", "r3"]       # B on the wanted hours only, r1 not asked twice
    assert calls.used == 2 and client.calls == ["PROMPT B TEXT"] * 2
    assert b_cache.hits["r1"]["score"]["score"] == 6


def test_the_call_cap_stops_the_simulation_before_the_call(tmp_path):
    a_cache, b_cache, calls, client = setup(tmp_path, ["r1", "r2"], cap=3)
    calls.used = 2                                       # one left: not enough for a scoring that may retry
    current = {"run_utc": "r1"}
    fn = bsb.make_dual_score_fn(a_cache, b_cache, current, client, calls, {"r1"}, "P")
    with pytest.raises(bf.StopSimulation):
        fn([{"title": "t"}], [], window_minutes=60)
    assert client.calls == []


def test_with_no_client_it_only_replays_a(tmp_path):
    a_cache, b_cache, calls, _ = setup(tmp_path, ["r1"])
    current = {"run_utc": "r1"}
    fn = bsb.make_dual_score_fn(a_cache, b_cache, current, None, calls, {"r1"}, "P")
    assert fn([], [], window_minutes=60)[0].score == 2 and not b_cache.hits


def test_b_world_replaces_the_scores_only_where_b_answered(tmp_path):
    a_cache, b_cache, calls, client = setup(tmp_path, ["r1", "r2"])
    b_cache.record("r1", scorer.Score(score=7, confidence="high", direction="escalation", reasoning="b"),
                   scorer.Usage(input_tokens=1, output_tokens=1))
    rows = [{"run_utc": "r1", "score": "2", "confidence": "low", "direction": "neutral"},
            {"run_utc": "r2", "score": "3", "confidence": "low", "direction": "neutral"}]
    out = bsb.b_world(rows, b_cache)
    assert (out[0]["score"], out[0]["confidence"]) == ("7", "high")
    assert out[1]["score"] == ""                          # no B answer: no signal, never A's score
    assert rows[0]["score"] == "2"                        # inputs not modified
