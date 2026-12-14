"""The Bot 18 backtest harness: caps, the message keyed cache, no lookahead checks, the selection discipline and a
small end to end run on the real banked headlines with a scripted model (no network, no key)."""
import json
import os

import pytest

from scripts import backtest_bot17 as b17
from scripts import backtest_bot18 as bb
from scripts import backtest_feedb as bf
from scripts import bot18
from src import anticipation, config, edge18, events, scorer


def scripted_ask():
    """Logs the first headline of each hour as a dated event (tonight), forecasts a rotating -5, +5, +1."""
    state = {"n": 0}

    def ask(kind, system, user, parse):
        state["n"] += 1
        if kind == "extract":
            line = [l for l in user.splitlines() if l.startswith("- [")]
            title = line[0].split("] ", 1)[1] if line else ""
            day = user.split("<now_utc>")[1].split(" ")[0][:10]
            payload = {"events": [{"event": "Talks on %s" % title[:40], "category": "talks", "start_utc": "%sT23:00:00Z" % day,
                                   "end_utc": "%sT23:30:00Z" % day, "timing_text": "tonight", "direction": "down", "probability": 0.5,
                                   "source_headline": title, "existing_id": None}] if title else [], "updates": []}
        else:
            payload = {"score": 5 if state["n"] % 6 == 1 else -5 if state["n"] % 6 == 3 else 1, "confidence": "medium",
                       "direction": "neutral", "horizon_hours": 24, "driver_event": "talks", "expected_timing": "none",
                       "key_headlines": [], "new_information": True, "reasoning": "scripted"}
        text = json.dumps(payload)
        return parse(text), scorer.Usage(input_tokens=1000, output_tokens=100, attempts=1), text
    return ask


@pytest.fixture(scope="module")
def replayed():
    rows, heads = bb.load_rows()[:120], b17.load_headlines()
    res = bb.replay_pipelined(rows, heads, [], scripted_ask(), b17.ThreadCurrent(), bb.load_stores())
    return rows, heads, res


def test_a_small_replay_on_the_banked_month_builds_the_report(replayed, tmp_path):
    rows, heads, res = replayed
    assert res.done == 120 and len(res.rows_out) == 120 and res.history
    assert all(r["score_b18"] != "" for r in res.rows_out)
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    text = bb.build_report(res, rows, heads, [], cache, 0, 1)
    for section in ("COST AND CAPS", "1. SCORE DISTRIBUTION AND UP / DOWN SYMMETRY", "2. THE THRESHOLDS: CHOSEN ON THE FIRST HALF ONLY",
                    "3. IN SAMPLE AND OUT OF SAMPLE", "4. EVERY TRADE", "5. DOES THE SCORE PREDICT", "6. THE PREDICTION MARKET BLOCK",
                    "7. NO LOOKAHEAD CHECKS", "8. THE EVENT LOG", "9. WHAT IS UNCERTAIN", "CANNOT PROVE AN EDGE", "VERDICT:",
                    "NOT DONE: the ablation"):
        assert section in text, section
    assert "events whose source headline was published AFTER the hour the event was logged: 0" in text
    assert "hours whose newest prediction market as of time is AFTER the hour: 0" in text
    assert "hours whose OVX as of time is AFTER the hour: 0" in text
    assert "hours whose newest graded forecast in the track record was graded AFTER the hour: 0" in text


def test_the_blocks_really_carried_data_and_never_looked_ahead(replayed):
    rows, heads, res = replayed
    assert any(int(t["pm_n"]) > 0 for t in res.trace) and any(t["ovx_asof"] for t in res.trace)
    from src.outcomes import parse_utc
    for t in res.trace:
        run = parse_utc(t["run_utc"])
        for col in ("pm_max_asof", "ovx_asof", "track_max_graded", "priced_rows_max"):
            assert not t[col] or parse_utc(t[col]) <= run, (t["run_utc"], col)


def test_the_lookahead_check_catches_a_future_timestamp():
    trace = [{"run_utc": "2026-11-05T10:05:00+00:00", "pm_n": 2, "pm_max_asof": "2026-11-05T11:00:00+00:00", "ovx_asof": "", "track_max_graded": "", "priced_rows_max": ""}]
    lines = bb.lookahead_checks(None, [], trace)
    assert "hours whose newest prediction market as of time is AFTER the hour: 1" in lines


def test_the_selection_sees_only_the_first_half(replayed):
    rows, heads, res = replayed
    first = res.rows_out
    a = bot18.select(first)[0]
    garbage = [dict(r, score_b18="9", confidence_b18="high", run_utc=r["run_utc"].replace("2026-11-0", "2026-11-2")) for r in first]
    bot18.replay(garbage, bar=2)                                       # running anything on other rows leaves no state behind
    assert bot18.select(first)[0] == a
    import inspect
    assert list(inspect.signature(bot18.select).parameters) == ["first_half"] and bb.SPLIT == "2026-11-17T00:00:00+00:00"


def test_the_cache_is_keyed_by_the_message_and_the_prompt_version(tmp_path):
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    cur = b17.ThreadCurrent()
    cur["run_utc"] = "2026-11-02T02:05:00+00:00"
    usage = scorer.Usage(input_tokens=100, output_tokens=10, attempts=1)
    text = json.dumps({"events": [], "updates": []})
    cache.record(cur["run_utc"], "extract", True, text, usage, bb.msg_hash("hello"))
    ask = bb.make_ask(bb.CallCache(str(tmp_path / "c.jsonl")), cur, None, None, strict=False)
    assert ask("extract", "s", "hello", anticipation.parse_extraction)[0] is not None         # same message: replayed
    assert ask("extract", "s", "different", anticipation.parse_extraction)[1].error == "not_cached"     # changed message: not reused
    strict = bb.make_ask(bb.CallCache(str(tmp_path / "c.jsonl")), cur, None, None, strict=True)
    with pytest.raises(bf.StopSimulation):
        strict("extract", "s", "different", anticipation.parse_extraction)


def test_the_spend_and_call_caps_stop_the_run(tmp_path, monkeypatch):
    from tests.test_anticipation import FakeClient
    cache = bb.CallCache(str(tmp_path / "c.jsonl"))
    calls = b17.LockedCounter(str(tmp_path / "calls.txt"), 3, "model call")
    cur = b17.ThreadCurrent()
    cur["run_utc"] = "r1"
    client = bf.CountedClient(FakeClient([json.dumps({"events": [], "updates": []})] * 5), calls)
    ask = bb.make_ask(cache, cur, client, calls)
    ask("extract", "s", "m1", anticipation.parse_extraction)
    ask("extract", "s", "m2", anticipation.parse_extraction)          # 2 of 3 used, one left
    with pytest.raises(bf.StopSimulation, match="call cap"):          # a call may need a retry, so it needs two left
        ask("extract", "s", "m3", anticipation.parse_extraction)
    monkeypatch.setattr(bb, "MAX_SPEND_USD", 0.0)
    calls2 = b17.LockedCounter(str(tmp_path / "calls2.txt"), 100, "model call")
    ask2 = bb.make_ask(bb.CallCache(str(tmp_path / "c.jsonl")), cur, bf.CountedClient(FakeClient(["x"]), calls2), calls2)
    with pytest.raises(bf.StopSimulation, match="spend cap"):
        ask2("extract", "s", "m4", anticipation.parse_extraction)


def test_the_published_caps():
    assert bb.MAX_CALLS == 2000 and bb.MAX_SPEND_USD == 40.0 and bb.EXTRACT_EVERY == 1


def test_extraction_can_be_thinned_to_every_second_hour(replayed):
    rows, heads, _ = replayed
    kinds = []
    inner = scripted_ask()

    def ask(kind, system, user, parse):
        kinds.append(kind)
        return inner(kind, system, user, parse)
    res = bb.replay_pipelined(rows[:20], heads, [], ask, b17.ThreadCurrent(), bb.load_stores(), extract_every=2)
    assert res.done == 20 and kinds.count("extract") == 10 and kinds.count("forecast") == 20


def test_the_workflow_runs_in_the_one_off_queue_and_never_the_hourly_group():
    text = open(".github/workflows/backtest_bot18.yml").read()
    assert "group: oil-pilot" in text and "oil-signal-logger" not in text.replace("(oil-signal-logger)", "")
    assert "workflow_dispatch" in text and "schedule" not in text and "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC }}" in text
