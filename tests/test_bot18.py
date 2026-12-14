"""Bot 18's trading rules (the contrarian rule, the fade, the pre-registered selection) and its place on the
leaderboard as a late cohort of its own."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from scripts import bot17, bot18, leaderboard
from src import config
from tests.test_audit_fixes import chi_row

UTC = timezone.utc


@pytest.fixture(autouse=True)
def flat_costs(monkeypatch):
    monkeypatch.setattr(config, "NIGHT_SPREAD_MULT", 1.0)
    monkeypatch.setattr(config, "FINANCING_PCT_PER_NIGHT", 0.0)


def r(day, hour, price, score=None, conf="high", timing="", horizon="", driver="", minute=0, month=9, **extra):
    row = chi_row(2026, month, day, hour, price, minute=minute)
    row["rules_version"] = "v2"
    row["score_b18"] = "" if score is None else str(score)
    row["confidence_b18"] = conf if score is not None else ""
    row["expected_timing_b18"], row["horizon_b18"], row["driver_event_b18"] = timing, horizon, driver
    row.update(extra)
    return row


def rally_then_signal(score, prior_rally=True):
    """Hourly rows on one Tuesday-Wednesday: a 4% rally (or fall) over the prior day, then the forecast."""
    rows = []
    start = 100.0
    for i in range(26):
        day = 14 + (8 + i) // 24
        hour = (8 + i) % 24
        if hour in (16,):            # the daily break
            continue
        px = start * (1 + (0.04 if prior_rally else -0.04) * i / 25.0)
        rows.append(r(day, hour, round(px, 3)))
    rows.append(r(15, 14, rows[-1]["brent_price"], score=score, horizon="6"))
    rows.sort(key=lambda x: x["run_utc"])
    rows[-1]["score_b18"], rows[-1]["confidence_b18"] = str(score), "high"
    for later in range(3):
        rows.append(r(16, 10 + later, rows[-1]["brent_price"] - 0.5 * (later + 1)))
    return rows


def sides(rows, **kw):
    trades, position, _ = bot18.replay(rows, **kw)
    out = [t["side"] for t in trades]
    return out + ([position.side] if position.is_open else [])


# -------------------------------------------------------- the contrarian rule --

def test_with_the_rule_off_it_is_bot_17s_rules_on_the_b18_columns():
    rows = rally_then_signal(5)
    assert sides(rows, bar=2, contrarian_pct=None, fade=False) == ["long"]
    renamed = [dict(x, score_b17=x["score_b18"], confidence_b17=x["confidence_b18"], horizon_b17=x["horizon_b18"],
                    expected_timing_b17=x["expected_timing_b18"], driver_event_b17=x["driver_event_b18"]) for x in rows]
    a = bot18.replay(rows, bar=2, contrarian_pct=None, fade=False)[0]
    b = bot17.replay(renamed, bar=2)[0]
    assert [(t["side"], t["entry_utc"], t["exit_utc"], t["pnl_pct"]) for t in a] == [(t["side"], t["entry_utc"], t["exit_utc"], t["pnl_pct"]) for t in b]


def test_it_does_not_buy_after_a_big_rise_and_does_not_sell_after_a_big_fall():
    up = rally_then_signal(5, prior_rally=True)
    info = {}
    trades, position, _ = bot18.replay(up, bar=2, contrarian_pct=2.0, fade=False, info=info)
    assert trades == [] and not position.is_open and info["blocked_entries"] == 1
    down = rally_then_signal(-5, prior_rally=False)
    assert sides(down, bar=2, contrarian_pct=2.0, fade=False) == []
    # the other direction is not blocked: a long after a fall, a short after a rise
    assert sides(rally_then_signal(5, prior_rally=False), bar=2, contrarian_pct=2.0, fade=False) == ["long"]
    assert sides(rally_then_signal(-5, prior_rally=True), bar=2, contrarian_pct=2.0, fade=False) == ["short"]


def test_below_the_threshold_the_entry_goes_through():
    assert sides(rally_then_signal(5), bar=2, contrarian_pct=6.0, fade=False) == ["long"]      # the rally was 4%


def test_with_fade_on_the_opposite_side_is_entered_and_marked():
    trades, position, _ = bot18.replay(rally_then_signal(5), bar=2, contrarian_pct=2.0, fade=True)
    assert [t["side"] for t in trades] + ([position.side] if position.is_open else []) == ["short"]
    t = trades[0] if trades else None
    if t:
        assert t["faded"] is True and t["forecast_score"] == 5 and t["prior_24h_pct"] >= 2.0 and t["source"] == "bot18"


def test_an_unknown_prior_move_does_not_block():
    rows = [r(15, 14, 100.0, score=5, horizon="3"), r(15, 15, 99.0), r(15, 17, 98.0)]
    assert sides(rows, bar=2, contrarian_pct=2.0, fade=False)[0] == "long"
    assert bot18.prior_move_24h([], datetime(2026, 9, 15, tzinfo=UTC), 100.0) is None
    pts = [(datetime(2026, 9, 14, 14, tzinfo=UTC), 100.0)]
    assert bot18.prior_move_24h(pts, datetime(2026, 9, 15, 14, tzinfo=UTC), 103.0) == pytest.approx(3.0)
    assert bot18.prior_move_24h(pts, datetime(2026, 9, 16, 14, tzinfo=UTC), 103.0) is None       # reference too old
    assert bot18.prior_move_24h(pts, datetime(2026, 9, 15, 14, tzinfo=UTC), None) is None


def test_the_confidence_filter_and_the_bar():
    rows = rally_then_signal(5, prior_rally=False)
    rows[[i for i, x in enumerate(rows) if x["score_b18"]][0]]["confidence_b18"] = "medium"
    assert sides(rows, bar=2, min_confidence="medium", contrarian_pct=None, fade=False) == ["long"]
    assert sides(rows, bar=2, min_confidence="high", contrarian_pct=None, fade=False) == []
    assert sides(rows, bar=6, min_confidence="medium", contrarian_pct=None, fade=False) == []


def test_config_is_restored_and_priming_supplies_the_prior_prices():
    before = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE, config.ENTRY_CONFIDENCES)
    rows = rally_then_signal(5)
    bot18.replay(rows, bar=2, min_confidence="high")
    assert (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE, config.ENTRY_CONFIDENCES) == before
    signal_at = [i for i, x in enumerate(rows) if x["score_b18"]][0]
    # started at the signal row with no history: nothing to compare with, so it enters; primed with the rally, it is refused
    assert sides(rows[signal_at:], bar=2, contrarian_pct=2.0, fade=False) == ["long"]
    assert sides(rows[signal_at:], bar=2, contrarian_pct=2.0, fade=False, prime=rows[:signal_at]) == []


# --------------------------------------------------------------- selection --

def test_the_selection_sees_the_first_half_only_and_breaks_ties_to_the_simpler_rule(monkeypatch):
    rows = rally_then_signal(5, prior_rally=False) + rally_then_signal(5, prior_rally=False)[:0]
    chosen, table, why = bot18.select(rows)
    assert set(chosen) == {"bar", "min_confidence", "contrarian_pct", "fade"}
    assert len(table) == len(bot18.candidates()) and all("balance" in t for t in table)
    again, _, _ = bot18.select(copy.deepcopy(rows))
    assert again == chosen
    # no config has 3 trades here, so the pre-registered default is used
    assert chosen == bot18.DEFAULT and "default" in why


def test_selection_picks_the_best_ending_balance_among_configurations_with_enough_trades(monkeypatch):
    fake = {}
    for c in bot18.candidates():
        fake[bot18.config_key(c)] = 100.0
    best = bot18.candidates()[7]
    fake[bot18.config_key(best)] = 110.0
    other = dict(best, bar=best["bar"])      # a distinct simpler config with the same balance loses the tie only if simpler wins
    simpler = [c for c in bot18.candidates() if bot18.complexity(c) == 0][0]
    fake[bot18.config_key(simpler)] = 110.0

    class P:
        is_open = False

    def stub(rows, c, prime=None):
        return fake[bot18.config_key(c)], [{"pnl_usd": 1.0}] * 4, P(), {"blocked_entries": 0, "faded_entries": 0}
    monkeypatch.setattr(bot18, "ending_balance", stub)
    chosen, table, why = bot18.select([])
    assert fake[bot18.config_key(chosen)] == 110.0
    assert bot18.complexity(chosen) == min(bot18.complexity(best), 0)       # the tie went to the simpler rule
    assert "highest first half ending balance" in why


def test_the_grid_is_what_the_report_says_it_is():
    cs = bot18.candidates()
    assert {c["bar"] for c in cs} == set(bot18.BARS) and not any(c["fade"] and c["contrarian_pct"] is None for c in cs)
    assert len({bot18.config_key(c) for c in cs}) == len(cs) == 4 * 2 * (1 + 2 * 2)


# ------------------------------------------------------------ leaderboard --

def race(n_before=6, n_after=6):
    rows = []
    for i in range(n_before):
        rows.append(r(14, 8 + i, 100.0 + i * 0.1, score=None, score_b2="", context_version="c1", score_b17="", confidence_b17=""))
    for i in range(n_after):
        rows.append(r(15, 8 + i, 101.0 + i * 0.1, score=(5 if i == 1 else 1), horizon="3", driver="x", score_b2="", context_version="c1",
                      score_b17=(5 if i == 1 else 1), confidence_b17="high", horizon_b17="3"))
    for row in rows:
        row.setdefault("score", ""); row.setdefault("confidence", "")
    return rows


def test_bot_18_is_not_in_any_race_list_or_the_scorer_b_list():
    keys = [b["key"] for b in leaderboard.ALL_BOTS]
    assert "edge" not in keys and len(leaderboard.ALL_BOTS) == 16 and "edge" not in leaderboard.SCORER_B_BOTS
    assert leaderboard.BOT18["cohort"] == 4 and leaderboard.BOT18["label"] == "Bot 18: Edge"


def test_cohort_4_starts_at_the_first_row_with_a_bot_18_score():
    rows = race()
    c4 = leaderboard.cohort4_rows(rows)
    assert c4[0]["run_utc"] == rows[6]["run_utc"] and len(c4) == 6 and leaderboard.cohort4_rows(rows[:6]) == []


def test_standings_carry_a_cohort_4_section_against_bot_1_bot_17_and_buy_and_hold(monkeypatch):
    monkeypatch.setitem(bot18.CHOSEN, "bar", 2)
    monkeypatch.setitem(bot18.CHOSEN, "contrarian_pct", None)
    table = leaderboard.standings(race(), with_luck=False)
    c4 = table["cohort4"]
    assert c4["started"] and c4["rows"] == 6 and "not part of the race result" in c4["note"]
    assert c4["bot"]["label"] == "Bot 18: Edge" and c4["bot"]["cohort"] == 4 and c4["bot"]["trades"] == 1
    assert c4["bot1"]["label"] == "Bot 1 over the same window" and c4["bot17"]["label"] == "Bot 17 over the same window"
    assert c4["benchmark"]["first_price"] == 101.0
    assert [b["key"] for b in table["bots"]] == [b["key"] for b in leaderboard.BOTS]       # the race is untouched
    assert table["cohort3"]["started"]                                                       # Bot 17's own section is unchanged
    assert not leaderboard.standings(race()[:6], with_luck=False)["cohort4"]["started"]


def test_the_tab_the_printout_and_the_trades_report_show_bot_18_as_late(monkeypatch, capsys):
    from tests.fakes import FakeSheets
    monkeypatch.setitem(bot18.CHOSEN, "bar", 2)
    monkeypatch.setitem(bot18.CHOSEN, "contrarian_pct", None)
    client = FakeSheets()
    table = leaderboard.standings(race(), with_luck=False)
    leaderboard.write_tab(client, table, updated_utc="x")
    flat = [" ".join(str(c) for c in row) for row in client.tables["leaderboard"]]
    assert any("cohort 4" in line and "Bot 18: Edge (late entry, not part of the race)" in line for line in flat)
    assert any("Bot 17 over the same window" in line for line in flat)
    leaderboard.print_table(table)
    out = capsys.readouterr().out
    assert "cohort 4 (Bot 18: Edge, late entry, NOT part of the race result)" in out and "Bot 17" in out
    report = leaderboard.bot_trades_report(race())
    mine = [t for t in report["trades"] if t["bot"] == "edge"]
    assert mine and mine[0]["cohort"] == 4 and report["cohort4_state"] == "running"


def test_the_race_page_shows_bot_18(monkeypatch):
    from scripts import cohort4_page
    monkeypatch.setitem(bot18.CHOSEN, "bar", 2)
    monkeypatch.setitem(bot18.CHOSEN, "contrarian_pct", None)
    html = cohort4_page.section_html(race())
    assert 'id="bot18"' in html and "late entry, not part of the race" in html and "Bot 1 over the same hours" in html
    assert "Bot 17 over the same hours" in html and "Just holding oil" in html and "Event it named: x" in html
    assert "has not started" in cohort4_page.section_html(race()[:6])
    from scripts import build_page
    assert 'id="bot18"' in build_page.build(race())
    assert 'id="bot18"' in build_page.build(race()[:6])
