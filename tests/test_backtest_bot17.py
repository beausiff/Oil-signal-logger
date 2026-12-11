"""The Bot 17 backtest harness: caps, caching, the no lookahead audit, and a small end to end run on the
real banked headlines with a scripted model (no network, no key)."""
import json
import os

import pytest

from scripts import backtest_bot17 as bb
from scripts import backtest_feedb as bf
from src import anticipation, events, scorer
from tests.test_anticipation import FakeClient


def scripted_ask(counter=None):
    """A model that logs the first headline of each hour as an event two days ahead and forecasts +/-5 alternately."""
    state = {"n": 0}

    def ask(kind, system, user, parse):
        state["n"] += 1
        if kind == "extract":
            line = [l for l in user.splitlines() if l.startswith("- [")]
            title = line[0].split("] ", 1)[1] if line else ""
            now = user.split("<now_utc>")[1].split(" ")[0]
            day = now[:10]
            payload = {"events": [{"event": "Talks on %s" % title[:40], "category": "talks", "start_utc": "%sT23:00:00Z" % day,
                                   "end_utc": "%sT23:30:00Z" % day, "timing_text": "tonight", "direction": "down", "probability": 0.5,
                                   "source_headline": title, "existing_id": None}] if title else [], "updates": []}
        else:
            payload = {"score": 5 if state["n"] % 4 == 0 else -5 if state["n"] % 4 == 2 else 1, "confidence": "medium",
                       "direction": "neutral", "horizon_hours": 24, "driver_event": "talks", "expected_timing": "none",
                       "key_headlines": [], "new_information": True, "reasoning": "scripted"}
        text = json.dumps(payload)
        return parse(text), scorer.Usage(input_tokens=1000, output_tokens=100, attempts=1), text
    return ask


def test_a_small_replay_on_the_banked_month_builds_the_report(tmp_path):
    rows, heads = bb.load_rows()[:80], bb.load_headlines()
    res = bb.replay(rows, heads, [], scripted_ask(), {"run_utc": ""})
    assert res.done == 80 and len(res.rows_out) == 80 and res.history
    assert all(r["score_b17"] != "" for r in res.rows_out)
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    text = bb.build_report(res, rows, heads, [], cache, 0, 0)
    for section in ("COST AND CAPS", "1. SCORE DISTRIBUTION", "2. THE RULES AND THE BAR", "3. IN SAMPLE",
                    "4. EVERY TRADE", "5. DOES THE SCORE PREDICT", "6. NO LOOKAHEAD CHECK", "7. THE EVENT LOG",
                    "FAR TOO LITTLE TO PROVE ANYTHING", "PROMPTS AS RUN"):
        assert section in text, section
    assert "events whose source headline was published AFTER the hour the event was logged: 0" in text
    assert "hours that used a USNI page published after that hour: 0" in text


def test_the_audit_catches_an_event_logged_before_its_headline():
    rows, heads = bb.load_rows()[:3], bb.load_headlines()
    res = bb.replay(rows, heads, [], scripted_ask(), {"run_utc": ""})
    bad = list(res.history.values())[0]
    from dataclasses import replace
    res.history[bad.id] = replace(bad, first_seen_utc="2026-10-01T00:00Z")
    audit = bb.lookahead_audit(res, heads, [])
    assert not any(line.endswith(": 0") for line in audit[1:3])


def test_the_audit_catches_a_usni_page_used_too_early():
    rows, heads = bb.load_rows()[:3], bb.load_headlines()
    res = bb.replay(rows, heads, [], scripted_ask(), {"run_utc": ""})
    res.mil_by_run[rows[0]["run_utc"]] = "2026-12-31T00:00:00+00:00"
    assert bb.lookahead_audit(res, heads, [])[-1].endswith(": 1")


def test_a_cached_answer_is_replayed_and_a_missing_one_is_a_miss_when_offline(tmp_path):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    current = {"run_utc": "r1"}
    cache.record("r1", "forecast", True, json.dumps({"score": 3, "confidence": "low", "direction": "neutral", "horizon_hours": 24,
                                                     "driver_event": "none", "expected_timing": "none", "key_headlines": [],
                                                     "new_information": False, "reasoning": "x"}), scorer.Usage(input_tokens=10, output_tokens=5))
    ask = bb.make_ask(cache, current, None, None, {})
    assert ask("forecast", "s", "u", anticipation.parse_forecast)[0].score == 3
    assert ask("extract", "s", "u", anticipation.parse_extraction)[0] is None
    with pytest.raises(bf.StopSimulation):
        bb.make_ask(cache, current, None, None, {"strict": True})("extract", "s", "u", anticipation.parse_extraction)


def test_the_call_cap_is_counted_in_a_file_before_each_call_and_stops_the_run(tmp_path):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    calls = bf.RequestCounter(str(tmp_path / "n.txt"), 3, "model call")
    client = bf.CountedClient(FakeClient(['{"events": []}'] * 5), calls)
    ask = bb.make_ask(cache, {"run_utc": "r1"}, client, calls, {})
    ask("extract", "s", "u", anticipation.parse_extraction)
    assert int(open(tmp_path / "n.txt").read()) == 1
    with pytest.raises(bf.StopSimulation, match="cap"):
        for i in range(5):
            bb.make_ask(cache, {"run_utc": "r%d" % (i + 2)}, client, calls, {})("extract", "s", "u", anticipation.parse_extraction)
    assert calls.used <= 3


def test_the_spend_cap_stops_the_run(tmp_path, monkeypatch):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    cache.record("r0", "extract", True, "{}", scorer.Usage(input_tokens=10_000_000, output_tokens=0))      # $20 of usage
    cache.record("r0", "forecast", True, "{}", scorer.Usage(input_tokens=3_000_000, output_tokens=0))       # $6 more
    calls = bf.RequestCounter(str(tmp_path / "n.txt"), 100, "model call")
    ask = bb.make_ask(cache, {"run_utc": "r9"}, bf.CountedClient(FakeClient(["{}"]), calls), calls, {})
    with pytest.raises(bf.StopSimulation, match="spend cap"):
        ask("extract", "s", "u", anticipation.parse_extraction)


def test_the_bar_is_chosen_on_the_first_half_by_the_registered_rule():
    rows, heads = bb.load_rows()[:200], bb.load_headlines()
    res = bb.replay(rows, heads, [], scripted_ask(), {"run_utc": ""})
    bar, table, why = bb.choose_bar(bb.race_view(res.rows_out, None, bb.SPLIT))
    assert bar in bb.BAR_CANDIDATES and [t["bar"] for t in table] == list(bb.BAR_CANDIDATES)
    few = bb.choose_bar(bb.race_view(res.rows_out[:3]))
    assert few[0] == bb.DEFAULT_BAR and "default" in few[2]


def test_the_report_reads_only_the_hours_that_were_answered_and_never_calls_the_network(tmp_path, monkeypatch):
    import socket
    def refuse(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    rows, heads = bb.load_rows()[:10], bb.load_headlines()
    res = bb.replay(rows, heads, [], scripted_ask(), {"run_utc": ""})
    assert res.done == 10


def test_an_answer_from_another_prompt_version_is_not_reused_but_still_counts_as_spend(tmp_path):
    path = str(tmp_path / "c.jsonl")
    cache = bb.CallCache(path)
    cache.record("r1", "extract", True, '{"events": []}', scorer.Usage(input_tokens=1000, output_tokens=100))
    assert ("r1", "extract") in bb.CallCache(path).hits
    lines = [json.loads(l) for l in open(path)]
    lines[0]["prompt"] = "b17v0:old"
    open(path, "w").write("\n".join(json.dumps(l) for l in lines) + "\n")
    again = bb.CallCache(path)
    assert again.hits == {} and again.spend_usd() > 0
