"""Bot 17's rules by replay, and its place on the leaderboard as a late, separate cohort."""
from datetime import datetime, timedelta, timezone

import pytest

from scripts import bot17, leaderboard
from src import config
from tests.test_audit_fixes import chi_row

UTC = timezone.utc


@pytest.fixture(autouse=True)
def flat_costs(monkeypatch):
    monkeypatch.setattr(config, "NIGHT_SPREAD_MULT", 1.0)
    monkeypatch.setattr(config, "FINANCING_PCT_PER_NIGHT", 0.0)


def r(day, hour, price, score=None, conf="high", timing="", horizon="", driver="", minute=0, **extra):
    row = chi_row(2026, 9, day, hour, price, minute=minute)
    row["rules_version"] = "v2"
    row["score_b17"] = "" if score is None else str(score)
    row["confidence_b17"] = conf if score is not None else ""
    row["expected_timing_b17"], row["horizon_b17"], row["driver_event_b17"] = timing, horizon, driver
    row.update(extra)
    return row


def utc_of(row):
    return row["run_utc"]


def test_it_enters_at_the_bar_and_leaves_at_the_catalyst_time_plus_two_hours():
    first = r(15, 8, 100.0)          # Tuesday 08:00 Chicago = 13:00 UTC
    catalyst = (datetime.fromisoformat(first["run_utc"]) + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%MZ")
    rows = [r(15, 8, 100.0, score=-5, timing=catalyst, driver="House vote"),
            r(15, 10, 99.0), r(15, 12, 98.0), r(15, 14, 97.0, minute=30), r(15, 15, 96.5), r(15, 16, 96.0, minute=30), r(15, 17, 95.0)]
    trades, position, _ = bot17.replay(rows, bar=4)
    assert len(trades) == 1 and trades[0]["side"] == "short" and trades[0]["reason"] == "catalyst"
    assert trades[0]["driver"] == "House vote" and trades[0]["catalyst_utc"] == catalyst
    # catalyst at 14:00 Chicago, plus 2h = 16:00; 16:00 to 17:00 is the daily break, so the first open market row is 17:00
    assert trades[0]["exit_utc"] == rows[-1]["run_utc"] and trades[0]["exit_price"] == 95.0
    assert trades[0]["pnl_usd"] == pytest.approx(100.0 - 95.0 - 0.05)


def test_below_the_bar_or_low_confidence_does_not_enter():
    rows = [r(15, 9, 100.0, score=3), r(15, 10, 100.0, score=-3), r(15, 11, 100.0, score=9, conf="low"), r(15, 12, 100.0)]
    assert bot17.replay(rows, bar=4)[:2][0] == [] and not bot17.replay(rows, bar=4)[1].is_open
    assert bot17.replay([r(15, 9, 100.0, score=3)], bar=3)[1].is_open


def test_with_no_future_catalyst_it_leaves_at_the_forecast_horizon():
    rows = [r(15, 8, 100.0, score=6, timing="2026-09-01T00:00Z", horizon="3"), r(15, 9, 101.0), r(15, 10, 102.0), r(15, 11, 103.0), r(15, 12, 104.0)]
    trades, position, _ = bot17.replay(rows, bar=4)
    assert trades[0]["reason"] == "horizon" and trades[0]["exit_price"] == 103.0 and not position.is_open


def test_the_hold_is_capped_at_72_hours_and_defaults_to_24():
    now = datetime(2026, 9, 15, 13, tzinfo=UTC)
    assert bot17.exit_time(now, "", "", 2) == (now + timedelta(hours=24), "horizon")
    far = (now + timedelta(days=10)).strftime("%Y-%m-%dT%H:%MZ")
    assert bot17.exit_time(now, far, "", 2) == (now + timedelta(hours=72), "catalyst")
    assert bot17.exit_time(now, "2026-09-15T12:00Z", "5", 2) == (now + timedelta(hours=5), "horizon")


def test_a_later_opposite_forecast_does_not_close_the_trade_but_the_stop_does():
    rows = [r(15, 8, 100.0, score=6, horizon="48"), r(15, 9, 100.0, score=-9), r(15, 10, 102.0), r(15, 11, 98.5)]
    trades, position, _ = bot17.replay(rows, bar=4)
    # a 3% trailing stop from the 102.0 best price is 98.94; 98.5 is through it
    assert len(trades) == 1 and trades[0]["reason"] == "stop" and trades[0]["side"] == "long"


def test_the_friday_close_still_applies():
    rows = [r(18, 9, 100.0, score=6, horizon="72"), r(18, 12, 101.0), r(18, 15, 102.0, minute=10)]
    trades, position, _ = bot17.replay(rows, bar=4)
    assert trades[0]["reason"] == "friday" and not position.is_open


def test_a_contract_roll_is_neither_profit_nor_loss():
    rows = [r(15, 8, 100.0, score=6, horizon="48"), r(15, 10, 101.0), r(15, 12, 96.5, roll_gap="4.5"), r(16, 9, 97.0)]
    for row in rows:
        row.setdefault("roll_gap", "")
    trades, position, _ = bot17.replay(rows, bar=4)
    assert position.is_open and position.entry_price == pytest.approx(95.5)       # moved down by the gap, no stop


def test_the_config_bars_are_restored_even_after_use():
    before = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE)
    bot17.replay([r(15, 9, 100.0, score=6)], bar=2)
    assert (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE) == before


# ------------------------------------------------------------ leaderboard --

def race(n_before=6, n_after=6):
    rows = []
    for i in range(n_before):
        rows.append(r(14, 8 + i, 100.0 + i * 0.1, score=None, score_b2="", context_version="c1"))
    for i in range(n_after):
        rows.append(r(15, 8 + i, 101.0 + i * 0.1, score=(5 if i == 1 else 1), horizon="3", driver="x", score_b2="", context_version="c1"))
    for row in rows:
        row.setdefault("score", ""); row.setdefault("confidence", "")
    return rows


def test_bot_17_is_not_in_any_race_list():
    keys = [b["key"] for b in leaderboard.ALL_BOTS]
    assert "anticipation" not in keys and len(leaderboard.ALL_BOTS) == 16
    assert leaderboard.BOT17["cohort"] == 3


def test_cohort_3_starts_at_the_first_row_with_a_bot_17_score():
    rows = race()
    c3 = leaderboard.cohort3_rows(rows)
    assert c3[0]["run_utc"] == rows[6]["run_utc"] and len(c3) == 6
    assert leaderboard.cohort3_rows(rows[:6]) == []


def test_standings_carry_a_cohort_3_section_that_says_it_is_not_part_of_the_race():
    table = leaderboard.standings(race(), with_luck=False)
    c3 = table["cohort3"]
    assert c3["started"] and c3["rows"] == 6 and "not part of the race result" in c3["note"]
    assert c3["bot"]["label"] == "Bot 17: Anticipation" and c3["bot"]["trades"] == 1
    assert c3["bot1"]["label"] == "Bot 1 over the same window" and c3["benchmark"]["first_price"] == 101.0
    assert [b["key"] for b in table["bots"]] == [b["key"] for b in leaderboard.BOTS]    # the race is untouched
    assert c3["bot"]["luck_note"] == "not computed for Bot 17"


def test_before_any_forecast_cohort_3_is_not_started():
    c3 = leaderboard.standings(race()[:6], with_luck=False)["cohort3"]
    assert not c3["started"] and c3["bot"]["balance_now"] == leaderboard.STARTING_BALANCE


def test_the_tab_and_the_printout_label_bot_17_as_late():
    from tests.fakes import FakeSheets
    client = FakeSheets()
    table = leaderboard.standings(race(), with_luck=False)
    leaderboard.write_tab(client, table, updated_utc="x")
    flat = [" ".join(str(c) for c in row) for row in client.tables["leaderboard"]]
    assert any("cohort 3" in line and "NOT part of the race result" in line for line in flat)
    assert any("Bot 17: Anticipation" in line for line in flat) and any("Buy and hold over the same window" in line for line in flat)


def test_bot_trades_report_includes_bot_17_with_its_driver_event():
    report = leaderboard.bot_trades_report(race())
    mine = [t for t in report["trades"] if t["bot"] == "anticipation"]
    assert mine and mine[0]["driver_event"] == "x" and report["cohort3_state"] == "running"
    assert "driver_event" in report["columns"]


def test_the_race_page_shows_bot_17_as_late_and_outside_the_race():
    from scripts import cohort3_page
    html = cohort3_page.section_html(race())
    assert 'id="bot17"' in html and "not part of the race" in html and "Bot 1 over the same hours" in html
    assert "Just holding oil" in html and "Event it named: x" in html
    before = cohort3_page.section_html(race()[:6])
    assert "has not started" in before


def test_the_full_page_builds_with_and_without_bot_17():
    from scripts import build_page
    assert 'id="bot17"' in build_page.build(race())
    assert 'id="bot17"' in build_page.build(race()[:6])
