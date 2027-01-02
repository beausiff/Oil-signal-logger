"""The rules are the experiment, so they are the thing that gets tested."""

from dataclasses import replace
from datetime import datetime

import pytest

from src import config, rules
from src.rules import FLAT, Position


def chi(year, month, day, hour, minute=5):
    return datetime(year, month, day, hour, minute, tzinfo=rules.CHICAGO)


LONG = Position(side="long", entry_price=80.0, entry_utc="2026-09-16T12:05:00+00:00",
                entry_score=7, best_price=80.0, trade_id="T-1")
SHORT = Position(side="short", entry_price=80.0, entry_utc="2026-09-16T12:05:00+00:00",
                 entry_score=-7, best_price=80.0, trade_id="T-2")

WEDNESDAY_NOON = chi(2026, 9, 16, 12)


# ------------------------------------------------------------ market hours --

@pytest.mark.parametrize(
    "moment,expected",
    [
        (chi(2026, 9, 16, 12), True),    # Wednesday midday
        (chi(2026, 9, 16, 16, 30), False),  # daily break
        (chi(2026, 9, 16, 17, 5), True),   # after the break
        (chi(2026, 9, 18, 15), True),    # Friday before the close
        (chi(2026, 9, 18, 16, 5), False),  # Friday after the close
        (chi(2026, 9, 19, 12), False),   # Saturday
        (chi(2026, 9, 20, 12), False),   # Sunday before reopen
        (chi(2026, 9, 20, 17, 5), True),   # Sunday reopen
    ],
)
def test_market_hours(moment, expected):
    assert rules.is_market_open(moment) is expected


# ------------------------------------------------------------------ entry --

def test_long_entry_at_threshold():
    decision = rules.decide(score=6, confidence="medium", position=FLAT,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "buy"
    assert decision.position_after.side == "long"
    assert decision.position_after.entry_price == 80.0
    assert decision.position_after.best_price == 80.0


def test_short_entry_at_threshold():
    decision = rules.decide(score=-6, confidence="high", position=FLAT,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "sell"
    assert decision.position_after.side == "short"


def test_no_entry_below_threshold():
    decision = rules.decide(score=5, confidence="high", position=FLAT,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "flat"
    assert decision.position_after.side == "flat"


def test_no_entry_on_low_confidence():
    decision = rules.decide(score=9, confidence="low", position=FLAT,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "flat"


def test_no_entry_without_a_price():
    decision = rules.decide(score=9, confidence="high", position=FLAT,
                            now_chicago=WEDNESDAY_NOON, price=None)
    assert decision.action == "flat"
    assert "no_price" in decision.notes


def test_one_position_at_a_time():
    decision = rules.decide(score=9, confidence="high", position=LONG,
                            now_chicago=WEDNESDAY_NOON, price=81.0)
    assert decision.action == "hold"
    assert decision.position_after.side == "long"


# ------------------------------------------------------------ trailing stop --

def test_best_price_ratchets_up_for_a_long():
    moved = rules.update_best_price(LONG, 85.0)
    assert moved.best_price == 85.0
    assert rules.update_best_price(moved, 82.0).best_price == 85.0


def test_best_price_ratchets_down_for_a_short():
    moved = rules.update_best_price(SHORT, 75.0)
    assert moved.best_price == 75.0
    assert rules.update_best_price(moved, 78.0).best_price == 75.0


def test_trailing_stop_closes_a_long():
    position = replace(LONG, best_price=90.0)
    decision = rules.decide(score=0, confidence="high", position=position,
                            now_chicago=WEDNESDAY_NOON, price=87.2)  # 3.1% off the high
    assert decision.action == "close"
    assert decision.exit_reason == "stop"


def test_trailing_stop_does_not_fire_inside_the_band():
    position = replace(LONG, best_price=90.0)
    decision = rules.decide(score=0, confidence="high", position=position,
                            now_chicago=WEDNESDAY_NOON, price=87.4)  # 2.9% off the high
    assert decision.action == "hold"


def test_trailing_stop_closes_a_short():
    position = replace(SHORT, best_price=70.0)
    decision = rules.decide(score=0, confidence="high", position=position,
                            now_chicago=WEDNESDAY_NOON, price=72.2)  # 3.1% against
    assert decision.action == "close"
    assert decision.exit_reason == "stop"


# ---------------------------------------------------------- reversal exits --

def test_long_closes_on_reversal():
    decision = rules.decide(score=-3, confidence="medium", position=LONG,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "close"
    assert decision.exit_reason == "reversal"


def test_short_closes_on_reversal():
    decision = rules.decide(score=3, confidence="medium", position=SHORT,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "close"
    assert decision.exit_reason == "reversal"


def test_reversal_needs_no_confidence_floor():
    decision = rules.decide(score=-4, confidence="low", position=LONG,
                            now_chicago=WEDNESDAY_NOON, price=80.0)
    assert decision.action == "close"


# -------------------------------------------------------------- Friday rule --

def test_no_new_entries_after_friday_ten():
    decision = rules.decide(score=9, confidence="high", position=FLAT,
                            now_chicago=chi(2026, 9, 18, 10), price=80.0)
    assert decision.action == "flat"
    assert decision.notes == "friday_no_new_entries"


def test_entries_still_allowed_friday_morning():
    decision = rules.decide(score=9, confidence="high", position=FLAT,
                            now_chicago=chi(2026, 9, 18, 9), price=80.0)
    assert decision.action == "buy"


def test_friday_forced_close_on_the_last_run():
    decision = rules.decide(score=9, confidence="high", position=LONG,
                            now_chicago=chi(2026, 9, 18, 15), price=81.0)
    assert decision.action == "close"
    assert decision.exit_reason == "friday"


def test_friday_forced_close_beats_the_trailing_stop():
    position = replace(LONG, best_price=90.0)
    decision = rules.decide(score=0, confidence="high", position=position,
                            now_chicago=chi(2026, 9, 18, 15), price=80.0)
    assert decision.exit_reason == "friday"


# ----------------------------------------------------------- market closed --

def test_market_closed_takes_no_action():
    decision = rules.decide(score=10, confidence="high", position=FLAT,
                            now_chicago=chi(2026, 9, 19, 12), price=80.0)
    assert decision.action == "flat"
    assert decision.position_after.side == "flat"
    assert decision.notes == "market_closed"


def test_daily_break_takes_no_action():
    decision = rules.decide(score=10, confidence="high", position=FLAT,
                            now_chicago=chi(2026, 9, 16, 16, 30), price=80.0)
    assert decision.action == "flat"


def test_weekend_news_never_opens_or_closes():
    for hour in range(0, 24):
        for day in (19, 20):
            moment = chi(2026, 9, day, hour)
            if rules.is_market_open(moment):
                continue
            for score in (-10, -6, 0, 6, 10):
                decision = rules.decide(score=score, confidence="high", position=FLAT,
                                        now_chicago=moment, price=80.0)
                assert decision.action == "flat"
                assert decision.position_after.side == "flat"


def test_a_position_left_open_over_a_weekend_is_closed_late():
    """The Friday close run gets dropped. Flat over the weekend still wins."""
    decision = rules.decide(score=-10, confidence="high", position=LONG,
                            now_chicago=chi(2026, 9, 19, 12), price=70.0)
    assert decision.action == "close"
    assert decision.exit_reason == "friday"
    assert decision.position_after.side == "flat"


@pytest.mark.parametrize("day,hour", [(18, 16), (18, 23), (19, 3), (20, 12)])
def test_the_whole_weekend_shutdown_closes_a_stray_position(day, hour):
    decision = rules.decide(score=0, confidence="high", position=LONG,
                            now_chicago=chi(2026, 9, day, hour), price=80.0)
    assert decision.action == "close"
    assert decision.exit_reason == "friday"


def test_a_position_survives_the_ordinary_nightly_break():
    """The 16:00 to 17:00 break midweek is not a weekend. Keep the position."""
    decision = rules.decide(score=0, confidence="high", position=LONG,
                            now_chicago=chi(2026, 9, 16, 16, 30), price=80.0)
    assert decision.action == "flat"
    assert decision.position_after.side == "long"
    assert decision.notes == "market_closed_position_carried"


def test_a_flat_book_over_the_weekend_stays_quiet():
    decision = rules.decide(score=10, confidence="high", position=FLAT,
                            now_chicago=chi(2026, 9, 19, 12), price=80.0)
    assert decision.action == "flat"
    assert decision.notes == "market_closed"


# --------------------------------------------------------------------- pnl --

def test_long_pnl_deducts_the_spread():
    usd, pct = rules.pnl("long", 80.0, 82.0)
    assert usd == pytest.approx(2.0 - config.SPREAD_USD_PER_BBL)
    assert pct == pytest.approx((2.0 - config.SPREAD_USD_PER_BBL) / 80.0 * 100, rel=1e-6)


def test_short_pnl_deducts_the_spread():
    usd, _ = rules.pnl("short", 80.0, 78.0)
    assert usd == pytest.approx(2.0 - config.SPREAD_USD_PER_BBL)


def test_losing_trade_is_negative():
    usd, pct = rules.pnl("long", 80.0, 79.0)
    assert usd < 0 and pct < 0


# ---------------------------------------------------------------- race costs --

from datetime import datetime as _dt, timezone as _tz


def _utc(d, h):
    return _dt(2026, 11, d, h, 0, tzinfo=_tz.utc)


def test_trade_pnl_without_times_is_the_old_flat_pnl():
    assert rules.trade_pnl("long", 100.0, 102.0, None, None) == rules.pnl("long", 100.0, 102.0)


def test_daytime_same_day_trade_pays_only_the_normal_spread():
    # Tue 24 Nov 10:00 to 15:00 UTC: no rollover, both legs in day hours.
    assert rules.trade_pnl("long", 100.0, 102.0, _utc(24, 10), _utc(24, 15)) == rules.pnl("long", 100.0, 102.0)


def test_night_legs_pay_a_wider_spread():
    usd, _ = rules.trade_pnl("long", 100.0, 102.0, _utc(24, 3), _utc(24, 4))
    assert usd == pytest.approx(2.0 - 0.05 * config.NIGHT_SPREAD_MULT)


def test_financing_per_rollover_and_triple_on_friday():
    assert rules.rollover_nights(_utc(24, 10), _utc(24, 20)) == 0
    assert rules.rollover_nights(_utc(24, 10), _utc(25, 10)) == 1          # Tue night
    assert rules.rollover_nights(_utc(26, 10), _utc(30, 10)) == 1 + 3      # Thu, then Fri x3
    usd, _ = rules.trade_pnl("short", 100.0, 98.0, _utc(24, 10), _utc(26, 10))
    assert usd == pytest.approx(2.0 - 0.05 - 2 * 100.0 * config.FINANCING_PCT_PER_NIGHT / 100.0)


# ------------------------------------------------------- holiday closures ----

@pytest.mark.parametrize("when,closed", [
    (datetime(2026, 12, 31, 15, 59, tzinfo=rules.CHICAGO), False),  # just before
    (datetime(2026, 12, 31, 16, 0, tzinfo=rules.CHICAGO), True),
    (datetime(2026, 12, 31, 21, 5, tzinfo=rules.CHICAGO), True),
    (datetime(2027, 1, 1, 9, 5, tzinfo=rules.CHICAGO), True),
    (datetime(2027, 1, 1, 23, 59, tzinfo=rules.CHICAGO), True),
    (datetime(2027, 1, 2, 0, 0, tzinfo=rules.CHICAGO), False),      # just after
    (datetime(2027, 3, 25, 18, 0, tzinfo=rules.CHICAGO), True),     # Good Friday eve
    (datetime(2027, 1, 5, 11, 0, tzinfo=rules.CHICAGO), False),     # a normal day
])
def test_is_holiday_closed(when, closed):
    assert rules.is_holiday_closed(when) is closed
    if closed:
        assert not rules.entries_allowed(when)


def test_holiday_replay_opens_nothing_but_still_exits():
    from scripts import replay

    def row(utc, score, price):
        when = datetime.fromisoformat(utc)
        return {"run_utc": utc, "run_chicago": when.astimezone(rules.CHICAGO).isoformat(),
                "score": score, "confidence": "high", "brent_price": price}

    frozen = [row("2027-01-01T03:05:00+00:00", "8", "90.26"),
              row("2027-01-01T15:05:00+00:00", "8", "90.26")]
    trades, position, _ = replay.replay(frozen)
    assert trades == [] and not position.is_open

    held = [row("2026-12-31T15:05:00+00:00", "8", "90.00")] + \
        [row("2027-01-01T03:05:00+00:00", "-8", "90.26")]
    trades, position, _ = replay.replay(held)
    assert [t["reason"] for t in trades] == ["reversal"]
    assert trades[0]["exit_price"] == 90.26
    assert not position.is_open
