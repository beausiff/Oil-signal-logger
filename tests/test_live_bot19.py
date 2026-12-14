"""Bot 19 in the hourly run and on the leaderboard: its columns, its late cohort, and proof that it can only ever fail soft and
cannot touch Bot 1, the other bots or the OANDA mirror."""
import json

import pytest

from scripts import bot19, leaderboard
from src import config, edge18, main, panel19
from src.sheets import SCHEMAS, SIGNALS
from tests.test_audit_fixes import chi_row
from tests.test_main import _FrozenDatetime, fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401

T1 = {"score": 3, "confidence": "medium", "direction": "escalation", "horizon_hours": 24, "driver_event": "Hormuz talks",
      "expected_timing": "none", "escalate": True, "escalate_reason": "news_break", "urgency": 4, "key_headlines": [], "reasoning": "r"}
CASE = {"side": "bull", "case": "c", "evidence": ["e"], "already_priced": "p", "main_counterargument": "m", "would_prove_me_wrong": "w",
        "expected_move_pct_24h": 1.0, "probability_right_pct": 60, "strength": 3, "credible": True}
JUDGE = {"score": -4, "confidence": "medium", "direction": "de_escalation", "horizon_hours": 24, "driver_event": "talks", "expected_timing": "none",
         "already_priced": "half of it", "bull_credible": False, "bear_credible": True, "winner": "bear", "key_headlines": [], "reasoning": "r"}


class Router:
    """A client that answers by which system prompt it is sent."""
    def __init__(self, t1=T1):
        self.t1, self.calls, self.kinds = t1, 0, []
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        system = kw["system"][0]["text"]
        if system == panel19.load_tier1_prompt():
            body, kind = self.t1, "tier1"
        elif system == panel19.load_debater_prompt():
            body, kind = dict(CASE, side="bear" if "<your_side>BEAR" in kw["messages"][0]["content"] else "bull"), "debater"
        else:
            body, kind = JUDGE, "judge"
        self.kinds.append(kind)

        class R:
            usage = type("U", (), {"input_tokens": 3000, "output_tokens": 400, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})()
            content = [type("B", (), {"type": "text", "text": json.dumps(body)})()]
        return R()


@pytest.fixture
def b19_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BOT19_ENABLED", True)
    router = Router()
    monkeypatch.setattr(panel19, "make_client", lambda timeout, retries=0: router)
    real = edge18.live_inputs
    monkeypatch.setattr(edge18, "live_inputs", lambda now, rows, price, a, c, root=None: real(now, rows, price, a, c, tmp_path))
    monkeypatch.setattr(edge18, "load_pm_live", lambda now, log=None, markets_path=None, root=None: None)
    return router


def run_hour(wired, monkeypatch, score=2):
    wire_news(monkeypatch, [fake_headline("Tanker struck in the Red Sea")])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, score)
    assert main.run() == 0
    return wired.records(SIGNALS)[-1]


def test_a_live_run_logs_the_b19_columns_with_the_panel_view(wired, monkeypatch, b19_on):
    row = run_hour(wired, monkeypatch)
    assert row["tier_b19"] == 2 or str(row["tier_b19"]) == "2"
    assert row["score_b19"] == -4 and row["tier1_score_b19"] == 3 and row["priced_b19"] == "half of it" and row["credible_b19"] in ("01", 1, "1")
    assert row["escalate_reason_b19"] == "news_break" and row["scorer_b19_version"] == panel19.prompt_label()
    assert "cost_usd=" in row["b19_notes"] and "bull_in=3000" in row["b19_notes"] and float(row["cost_b19"]) > 0.05
    assert b19_on.kinds[0] == "tier1" and b19_on.kinds.count("debater") == 2 and b19_on.kinds[-1] == "judge"


def test_bot_19_cannot_change_what_bot_1_does(wired, monkeypatch, b19_on):
    with_b19 = run_hour(wired, monkeypatch, score=8)
    wired2 = type(wired)()
    monkeypatch.setattr(main.sheets, "open_client", lambda dry_run=False: wired2)
    monkeypatch.setattr(config, "BOT19_ENABLED", False)
    without = run_hour(wired2, monkeypatch, score=8)
    for col in ("action", "position_after", "score", "confidence", "brent_price", "score_b2"):
        assert with_b19[col] == without[col], col
    assert wired.get_state()["entry_price"] == wired2.get_state()["entry_price"]
    assert without["score_b19"] == "" and without["b19_notes"] == ""


def test_the_daily_cap_stops_the_panel_and_the_screen_decides_alone(wired, monkeypatch, b19_on):
    monkeypatch.setattr(config, "BOT19_ESCALATIONS_PER_DAY", 0)
    row = run_hour(wired, monkeypatch)
    assert str(row["tier_b19"]) == "1" and row["score_b19"] == 3 and "tier1_decides_alone:cap_daily_escalations" in row["b19_notes"]
    assert b19_on.kinds == ["tier1"]


def test_a_model_that_cannot_be_reached_leaves_blank_columns_and_a_healthy_run(wired, monkeypatch):
    monkeypatch.setattr(config, "BOT19_ENABLED", True)

    def no_client(timeout, retries=0):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    monkeypatch.setattr(panel19, "make_client", no_client)
    row = run_hour(wired, monkeypatch)
    assert row["score_b19"] == "" and row["b19_notes"].startswith("failed:RuntimeError")
    assert row["action"] == "flat" and row["score"] == 2


def test_a_crash_inside_bot_19_does_not_fail_the_run(wired, monkeypatch, b19_on):
    def boom(*a, **k):
        raise ValueError("bug")
    monkeypatch.setattr(edge18, "live_inputs", boom)
    row = run_hour(wired, monkeypatch)
    assert row["score_b19"] == "" and row["b19_notes"].startswith("failed:ValueError") and row["score"] == 2


def test_invalid_model_output_leaves_a_blank_view_with_the_reason(wired, monkeypatch, b19_on):
    b19_on.t1 = {"score": 99}
    row = run_hour(wired, monkeypatch)
    assert row["score_b19"] == "" and "tier1_failed" in row["b19_notes"]


def test_the_signals_layout_keeps_every_earlier_column_in_place_and_b19_is_at_the_end():
    cols = SCHEMAS[SIGNALS]
    assert cols[41] == "b17_notes" and cols[42] == "score_b18" and cols[50] == "b18_notes" and cols[51] == "score_b19"
    assert cols[51:] == list(panel19.BLANK) and all("b19" in c for c in cols[51:])
    assert len(cols) == 51 + len(panel19.BLANK)
    from src import feed_b
    assert feed_b.SIGNALS_B_SCHEMA == cols[:25] + ["feed"]


def test_bot_19_is_not_in_the_race_and_never_mirrored():
    assert "panel" not in [b["key"] for b in leaderboard.ALL_BOTS] and len(leaderboard.ALL_BOTS) == 16
    assert "panel" not in leaderboard.SCORER_B_BOTS and leaderboard.BOT19["cohort"] == 5
    import src.broker as broker
    assert "b19" not in open(broker.__file__).read().lower() and "panel19" not in open(broker.__file__).read()


# ------------------------------------------------------------ leaderboard --

def r19(day, hour, price, score=None, conf="high", tier="1", urgency="", month=9, **extra):
    row = chi_row(2026, month, day, hour, price)
    row["rules_version"] = "v2"
    row.update({"score": "", "confidence": "", "score_b2": "", "context_version": "c1", "score_b17": "", "score_b18": "",
                "score_b19": "" if score is None else str(score), "confidence_b19": conf if score is not None else "",
                "tier_b19": tier if score is not None else "", "urgency_b19": str(urgency), "tier1_score_b19": "" if score is None else str(score),
                "tier1_conf_b19": conf if score is not None else "", "horizon_b19": "3" if score is not None else "",
                "driver_event_b19": "talks" if score is not None else "", "priced_b19": "half" if tier == "2" else "",
                "reasoning_b19": "x"})
    row.update(extra)
    return row


def race19(n_before=6, n_after=6):
    rows = [r19(14, 8 + i, 100.0 + i * 0.1) for i in range(n_before)]
    rows += [r19(15, 8 + i, 101.0 + i * 0.1, score=(5 if i == 1 else 1), tier="2", urgency=3, credible_b19="10") for i in range(n_after)]
    return rows


def test_cohort_5_starts_at_the_first_row_with_a_bot_19_score():
    rows = race19()
    c5 = leaderboard.cohort5_rows(rows)
    assert c5[0]["run_utc"] == rows[6]["run_utc"] and len(c5) == 6 and leaderboard.cohort5_rows(rows[:6]) == []


def test_standings_carry_a_cohort_5_section_against_bot_1_17_18_and_buy_and_hold():
    table = leaderboard.standings(race19(), with_luck=False)
    c5 = table["cohort5"]
    assert c5["started"] and c5["rows"] == 6 and "not part of the race result" in c5["note"]
    assert c5["bot"]["label"] == "Bot 19: Panel" and c5["bot"]["cohort"] == 5
    assert [c5[k]["label"] for k in ("bot1", "bot17", "bot18")] == ["Bot 1 over the same window", "Bot 17 over the same window", "Bot 18 over the same window"]
    assert c5["benchmark"]["first_price"] == 101.0
    assert [b["key"] for b in table["bots"]] == [b["key"] for b in leaderboard.BOTS]
    assert not leaderboard.standings(race19()[:6], with_luck=False)["cohort5"]["started"]


def test_the_tab_the_printout_and_the_trades_report_show_bot_19_as_late(capsys):
    from tests.fakes import FakeSheets
    client = FakeSheets()
    table = leaderboard.standings(race19(), with_luck=False)
    leaderboard.write_tab(client, table, updated_utc="x")
    flat = [" ".join(str(c) for c in row) for row in client.tables["leaderboard"]]
    assert any("cohort 5" in line and "Bot 19: Panel (late entry, not part of the race)" in line for line in flat)
    assert any("Bot 18 over the same window" in line for line in flat)
    leaderboard.print_table(table)
    out = capsys.readouterr().out
    assert "cohort 5 (Bot 19: Panel (late entry, not part of the race), NOT part of the race result)" in out
    report = leaderboard.bot_trades_report(race19())
    assert report["cohort5_state"] == "running"


def test_the_race_page_shows_bot_19():
    from scripts import cohort5_page, build_page
    html = cohort5_page.section_html(race19())
    assert 'id="bot19"' in html and "late entry, not part of the race" in html and "Bot 1 over the same hours" in html
    assert "Bot 17 over the same hours" in html and "Bot 18 over the same hours" in html and "Just holding oil" in html
    assert "has not started" in cohort5_page.section_html(race19()[:6])
    assert 'id="bot19"' in build_page.build(race19()) and 'id="bot19"' in build_page.build(race19()[:6])


def test_a_judge_trade_shows_what_was_already_priced_on_the_page(monkeypatch):
    from scripts import cohort5_page
    monkeypatch.setitem(bot19.CHOSEN, "bar", 3)
    monkeypatch.setitem(bot19.CHOSEN, "urgency", 2)
    rows = race19()
    rows += [r19(15, 15 + i, 100.0 - i) for i in range(3)]
    html = cohort5_page.section_html(rows)
    assert "Already priced, said the judge: half" in html


def test_the_live_escalation_floor_is_the_one_select_chose_and_bot_19_is_switched_on():
    import re
    assert config.BOT19_MIN_URGENCY == bot19.CHOSEN["urgency"] == 4
    text = open(config.__file__, encoding="utf-8").read()
    assert re.search(r"^BOT19_ENABLED = True$", text, re.M)          # the shipped value (tests force it off in conftest)
