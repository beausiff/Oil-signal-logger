"""Bot 19's trading rules by replay: the view it acts on, stand aside, exits, the judge reversal, and the pre-registered selection."""
from src import config
from scripts import bot19


def row(hour, price, score=None, conf="medium", tier="1", urgency="", credible="", t1=None, t1c="medium", timing="", horizon="24",
        day="2026-11-03", driver="drv", priced=""):
    # Tuesday 3 Nov 2026, 10:00 UTC onward: the market is open
    h = 10 + hour
    run = "%sT%02d:05:00+00:00" % (day, h)
    chi = "%sT%02d:05:00-06:00" % (day, h - 6)
    return {"run_utc": run, "run_chicago": chi, "brent_price": str(price), "market_open": "TRUE",
            "score_b19": "" if score is None else str(score), "confidence_b19": conf, "tier_b19": tier, "urgency_b19": str(urgency),
            "credible_b19": credible, "tier1_score_b19": str(score if t1 is None else t1) if (score is not None or t1 is not None) else "",
            "tier1_conf_b19": t1c, "expected_timing_b19": timing, "horizon_b19": horizon, "driver_event_b19": drv_of(driver), "priced_b19": priced}


def drv_of(x):
    return x


CFG = {"bar": 3, "after": 2.0, "urgency": 2, "stand": "zero"}


def test_the_view_is_the_judges_on_a_panel_hour_and_the_screens_otherwise():
    r = row(0, 80, score=-5, tier="2", urgency=3, credible="B0R1", t1=1)
    assert bot19.view(r, CFG) == (-5, "medium", True)
    assert bot19.view(r, dict(CFG, urgency=4)) == (1, "medium", False)       # urgency below the floor: the screen's view
    assert bot19.view(row(0, 80, score=4, tier="1"), CFG) == (4, "medium", False)


def test_stand_aside_zero_clip_and_off_when_both_sides_are_credible_and_confidence_is_low():
    r = row(0, 80, score=6, conf="low", tier="2", urgency=3, credible="B1R1", t1=1)
    assert bot19.view(r, CFG)[0] == 0
    assert bot19.view(r, dict(CFG, stand="clip1"))[0] == 1
    assert bot19.view(r, dict(CFG, stand="off"))[0] == 6
    sure = row(0, 80, score=6, conf="medium", tier="2", urgency=3, credible="B1R1", t1=1)
    assert bot19.view(sure, CFG)[0] == 6                                         # confidence not low: no stand aside
    one_sided = row(0, 80, score=6, conf="low", tier="2", urgency=3, credible="B1R0", t1=1)
    assert bot19.view(one_sided, CFG)[0] == 6


def test_enters_on_the_bar_and_leaves_at_the_catalyst_plus_the_margin():
    rows = [row(0, 80, score=4, tier="2", urgency=3, timing="2026-11-03T13:00:00+00:00", t1=0),
            row(1, 80.5, score=0, tier="1"), row(2, 81, score=0, tier="1"), row(3, 81.5, score=0), row(4, 82, score=0),
            row(5, 82.2, score=0), row(6, 82.4, score=0)]
    trades, position, _ = bot19.replay(rows, CFG)
    assert len(trades) == 1 and trades[0]["side"] == "long" and trades[0]["reason"] == "catalyst" and not position.is_open
    assert trades[0]["exit_utc"].startswith("2026-11-03T15:05")                  # 13:00 + 2h, the first row at or after it
    assert trades[0]["driver"] == "drv" and trades[0]["source"] == "bot19"


def test_no_entry_below_the_bar_or_on_low_confidence():
    rows = [row(0, 80, score=2), row(1, 80, score=9, conf="low", t1c="low"), row(2, 81, score=0)]
    assert bot19.replay(rows, CFG)[0] == [] and not bot19.replay(rows, CFG)[1].is_open


def test_a_judge_reversal_closes_but_a_screen_only_view_never_does():
    base = row(0, 80, score=5, tier="2", urgency=3, t1=0)
    screen_flip = row(1, 80.2, score=-6, tier="1")
    trades, position, _ = bot19.replay([base, screen_flip], CFG)
    assert trades == [] and position.is_open                                     # a tier 1 view does not close
    judge_flip = row(1, 80.2, score=-5, tier="2", urgency=3, t1=0)
    trades, position, _ = bot19.replay([base, judge_flip], CFG)
    assert len(trades) == 1 and trades[0]["reason"] == "judge_reversal" and not position.is_open


def test_the_trailing_stop_still_applies():
    rows = [row(0, 80, score=5, tier="2", urgency=3, t1=0, timing="2026-11-05T00:00:00+00:00"), row(1, 83, score=0), row(2, 80.0, score=0)]
    trades, position, _ = bot19.replay(rows, CFG)
    assert len(trades) == 1 and trades[0]["reason"] == "stop"


def test_replay_restores_the_global_bar():
    saved = (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE)
    bot19.replay([row(0, 80, score=5)], dict(CFG, bar=2))
    assert (config.ENTRY_LONG_SCORE, config.ENTRY_SHORT_SCORE) == saved


def test_the_grid_and_the_default_selection_rule():
    assert len(bot19.candidates()) == len(bot19.BARS) * len(bot19.AFTERS) * len(bot19.URGENCIES) * len(bot19.STANDS)
    cfg, table, why = bot19.select([row(0, 80, score=0), row(1, 80, score=0)])
    assert cfg == bot19.DEFAULT and "default" in why


def test_selection_picks_the_highest_first_half_balance_with_enough_trades():
    # four winning long trades on screen views of 3 or more: bars 2 and 3 take all four, bars 4 and 5 none
    rows, h = [], 0
    for k in range(4):
        rows += [row(0, 80 + k * 2, score=3, day="2026-11-0%d" % (3 + k), timing="2026-11-0%dT10:30:00+00:00" % (3 + k)),
                 row(3, 82 + k * 2, score=0, day="2026-11-0%d" % (3 + k))]
    cfg, table, why = bot19.select(rows)
    assert cfg["bar"] in (2, 3) and "highest first half" in why
    assert all(len(t["trades"]) >= 3 for t in table if t["cfg"]["bar"] <= 3 and t["cfg"]["urgency"] == 2 and t["cfg"]["stand"] == "zero" and t["cfg"]["after"] <= 2.0)
