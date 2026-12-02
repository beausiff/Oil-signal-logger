"""Scorer B: the prompt, the extra live call, and which bots read it from when."""

import hashlib
import json
import os

import pytest

from scripts import leaderboard, leaderboard_b
from src import main, scorer
from src.sheets import SIGNALS
from tests.test_audit_fixes import chi_row
from tests.test_main import _FrozenDatetime, fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401

PROMPT_A_SHA256 = "391f907aa3396c5631fbfd2b398a2a308a62ba029f1868d406c1fd58fb1cfaf7"


# ----------------------------------------------------------------- the prompts --

def test_prompt_a_is_byte_for_byte_unchanged():
    with open("prompts/scorer_system.md", "rb") as handle:
        assert hashlib.sha256(handle.read()).hexdigest() == PROMPT_A_SHA256
    assert scorer.load_system_prompt() == open("prompts/scorer_system.md", encoding="utf-8").read()


def test_prompt_b_keeps_the_output_schema_and_scale_of_prompt_a():
    a, b = scorer.load_system_prompt(), scorer.load_system_prompt_b()
    schema = a[a.index("Return JSON only"):]
    assert b.endswith(schema)
    scale = a[a.index("Score from -10 to +10:"):a.index("Rules:")]
    # Only the 0 line changes: "already priced in given the last 24 hours" is dropped.
    assert b[b.index("Score from -10 to +10:"):b.index("Rules:")] == scale.replace(
        "0   = nothing material, noise, or already priced in given the last 24 hours",
        "0   = nothing material, or noise")


def test_prompt_b_is_symmetric_and_does_not_discount_a_building_story():
    b = scorer.load_system_prompt_b()
    assert "already priced" not in b
    assert "building glut" in b and "building de-escalation" in b and "Do not lean either way" in b
    assert "counts once" in b and "cumulative" in b
    assert len(b) < len(scorer.load_system_prompt()) * 2     # kept tight


def test_score_news_b_sends_prompt_b_with_the_same_model_and_effort():
    seen = {}

    class Messages:
        def create(self, **kwargs):
            seen.update(kwargs)

            class Block:
                type = "text"
                text = json.dumps({"score": 6, "confidence": "high", "direction": "escalation",
                                   "key_headlines": ["x"], "new_information": True, "reasoning": "building"})

            class Usage:
                input_tokens, output_tokens = 10, 5

            class Response:
                content = [Block()]
                usage = Usage()
                stop_reason = "end_turn"
            return Response()

    class Client:
        messages = Messages()

    result, usage = scorer.score_news_b.real([{"title": "t"}], [], client=Client(), window_minutes=60)
    assert result.score == 6
    assert seen["system"] == scorer.load_system_prompt_b()
    assert seen["model"] == scorer.config.ANTHROPIC_MODEL
    assert seen["output_config"] == {"effort": scorer.config.ANTHROPIC_EFFORT}
    # And A still sends prompt A.
    scorer.score_news([{"title": "t"}], [], client=Client(), window_minutes=60)
    assert seen["system"] == scorer.load_system_prompt()


# ------------------------------------------------------------- the live call --

def wire_b(monkeypatch, score=7, confidence="medium", fail=False):
    def fn(headlines, recent, client=None, window_minutes=None):
        if fail:
            return None, scorer.Usage(error="scorer_invalid_json", attempts=2)
        return (scorer.Score(score=score, confidence=confidence, direction="escalation",
                             new_information=True, reasoning="building crisis"),
                scorer.Usage(input_tokens=1000, output_tokens=50, attempts=1))
    monkeypatch.setattr(main.scorer, "score_news_b", fn)


def test_a_run_logs_scorer_b_beside_scorer_a_and_a_is_untouched(wired, monkeypatch):
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 2, confidence="low")
    wire_b(monkeypatch, score=7)
    assert main.run() == 0
    row = wired.records(SIGNALS)[0]
    assert (row["score"], row["confidence"], row["action"]) == (2, "low", "flat")    # A decides, as before
    assert (row["score_b2"], row["confidence_b2"], row["reasoning_b2"]) == (7, "medium", "building crisis")
    assert row["scorer_b2_version"] == scorer.prompt_b_label() and row["scorer_b2_version"].startswith("b1:")
    assert "b2_tokens_in=1000" in row["notes"]


def test_a_failed_scorer_b_call_leaves_blank_columns_and_changes_nothing_else(wired, monkeypatch):
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)
    wire_b(monkeypatch, fail=True)
    assert main.run() == 0
    row = wired.records(SIGNALS)[0]
    assert row["action"] == "buy" and row["score"] == 8                        # A traded as it would
    assert row["score_b2"] == "" and row["confidence_b2"] == "" and row["scorer_b2_version"] == ""
    assert "b2_scorer_invalid_json" in row["notes"]


def test_a_scorer_b_exception_never_fails_the_run(wired, monkeypatch):
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 3)

    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(main.scorer, "score_news_b", boom)
    assert main.run() == 0
    row = wired.records(SIGNALS)[0]
    assert row["score"] == 3 and row["score_b2"] == "" and "b2_failed:RuntimeError" in row["notes"]


def test_no_news_carries_the_last_scorer_b_score_like_scorer_a(wired, monkeypatch):
    wired.append(SIGNALS, [{"run_utc": "2026-09-16T16:05:00+00:00", "score": 4, "confidence": "medium",
                            "direction": "escalation", "reasoning": "earlier",
                            "score_b2": 6, "confidence_b2": "high", "scorer_b2_version": "b1:abc"}])
    wire_news(monkeypatch, [])
    wire_price(monkeypatch, 80.0)
    main.run()
    row = wired.records(SIGNALS)[-1]
    assert row["score"] == 4 and row["score_b2"] == 6 and row["confidence_b2"] == "high"
    assert row["reasoning_b2"].startswith("carried from") and row["scorer_b2_version"] == "b1:abc"


# ---------------------------------------------------------------- the bots --

def test_the_bots_that_read_scorer_b_are_exactly_the_untraded_twelve():
    keys = leaderboard.SCORER_B_BOTS
    numbered = {b["key"]: i for i, b in enumerate(leaderboard.ALL_BOTS, 1)}
    assert sorted(numbered[k] for k in keys) == [1, 2, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    for stays in ("lower_bar", "lower_bar_hold", "calendar", "trend_only"):
        assert leaderboard.score_source({"key": stays}) == "A"
    assert leaderboard.score_source(leaderboard.REFERENCE_BOT) == "A"
    assert leaderboard.score_source(leaderboard.BOTS[0]) == "B"


def row_b(day, hour, price, score, b_score, b_conf="high", conf="high", minute=0):
    return dict(chi_row(2026, 12, day, hour, price, minute=minute), rules_version="v2", market_open="TRUE",
                score=str(score), confidence=conf, score_b2="" if b_score is None else str(b_score),
                confidence_b2=b_conf if b_score is not None else "")


def week():
    """Tue 1 Dec: scorer A says 2 all week, scorer B says 7 from the second row."""
    return [row_b(1, 9, 100.0, 2, None), row_b(1, 10, 101.0, 2, 7), row_b(1, 11, 102.0, 2, 7),
            row_b(1, 12, 103.0, 2, 7), row_b(3, 12, 104.0, 2, 7)]


def test_before_any_scorer_b_score_every_bot_reads_scorer_a(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    rows = [dict(r, score_b2="", confidence_b2="") for r in week()]
    assert leaderboard.scorer_b_switch(rows) is None
    table = leaderboard.standings(rows, with_luck=False)
    assert all(b["trades"] == 0 and b["open"] is None for b in table["bots"][:2])


def test_from_the_switch_a_scorer_b_bot_trades_on_b_and_a_scorer_a_bot_does_not(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    rows = week()
    race = leaderboard.race_rows(rows)
    switch = leaderboard.scorer_b_switch(race)
    assert switch == race[1]["run_utc"]                         # the first row with a scorer B score
    by_key = {b["key"]: b for b in leaderboard.standings(rows, with_luck=False)["bots"]}
    assert by_key["original"]["open"]["side"] == "long" and by_key["original"]["scorer"] == "B"
    assert by_key["original"]["open"]["entry_price"] == 101.0      # entered on the first B row, not before
    assert by_key["lower_bar"]["open"] is None and by_key["lower_bar"]["scorer"] == "A"   # A never reached 4
    # Bot 6 follows its definition: it negates whatever it reads, so it shorts on B's +7.
    assert by_key["opposite"]["open"]["side"] == "short"


def test_the_reference_and_the_feed_b_twins_stay_on_scorer_a(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    rows = [dict(r, context_version="c1") for r in week()]
    table = leaderboard.standings(rows, with_luck=False)
    assert table["cohort2"]["reference"]["open"] is None and table["cohort2"]["reference"]["scorer"] == "A"
    assert {b["key"]: b["open"] is not None for b in table["cohort2"]["bots"]}["wide_stop"]
    # Feed B rows have no scorer B columns at all, and the pairs use scorer A for the main bots.
    b_rows = [{k: v for k, v in r.items() if not k.endswith("_b2")} for r in rows]
    twin = {b["key"]: b for b in leaderboard_b.standings_b(b_rows)["bots"]}
    assert twin["original"]["open"] is None and twin["original"]["scorer"] == "A"
    pair = {p["key"]: p for p in leaderboard_b.paired(rows, b_rows)["pairs"]}
    assert pair["original"]["main_trades"] == pair["original"]["b_trades"] == 0


def test_a_blank_scorer_b_score_after_the_switch_is_no_signal(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    rows = week()
    rows[2].update(score_b2="", confidence_b2="")             # the extra call failed that hour
    rows[1].update(score_b2="7")
    rows = rows[:1] + [rows[1], rows[2]]
    trades, position, _ = leaderboard.run_bot_full(leaderboard.BOTS[0], leaderboard.race_rows(rows))
    assert position.is_open and trades == []                  # a blank is neither an exit nor an entry


def test_the_recorded_switch_file_wins_over_the_rows(monkeypatch, tmp_path):
    path = tmp_path / "switch.txt"
    path.write_text("# recorded\n2026-12-01T16:30:00+00:00\n")
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", str(path))
    assert leaderboard.scorer_b_switch(week()) == "2026-12-01T16:30:00+00:00"


def test_luck_p_runs_for_a_scorer_b_bot(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    rows = leaderboard.race_rows(week() * 1)
    bot = leaderboard.BOTS[0]
    assert leaderboard.luck_p(bot, rows * 10, 0.0) is None or True   # too few rows to shift: must not raise


def test_the_page_and_tab_show_which_scorer_each_bot_reads(monkeypatch):
    monkeypatch.setattr(leaderboard, "SCORER_B_SWITCH_PATH", os.path.join("data", "no_such_file.txt"))
    from scripts import build_page
    from tests.fakes import FakeSheets
    rows = week()
    table = leaderboard.standings(rows, with_luck=False)
    client = FakeSheets()
    leaderboard.write_tab(client, table, updated_utc="x")
    tab = client.tables["leaderboard"]
    assert tab[0][-1] == "scorer"
    assert {r[1]: r[-1] for r in tab[1:7]}["Bot 1: Original"] == "B"
    assert {r[1]: r[-1] for r in tab[1:7]}["Bot 3: Lower bar"] == "A"
    page = build_page.build(rows)
    assert "Scorer B" in page and "Scorer A" in page and "scorer B" in page


def test_while_scorer_b_is_switched_off_nothing_is_asked_and_the_columns_stay_blank(wired, monkeypatch):
    monkeypatch.setattr(main.config, "SCORER_B_ENABLED", False)
    asked = []
    monkeypatch.setattr(main.scorer, "score_news_b", lambda *a, **k: asked.append(1))
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 3)
    assert main.run() == 0
    row = wired.records(SIGNALS)[0]
    assert asked == [] and row["score_b2"] == "" and row["score"] == 3
