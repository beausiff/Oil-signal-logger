"""Contract roll layer: calendar, detection (and what must NOT count), the
adjustment, replay across a roll, and the live path."""

from datetime import date, datetime, timedelta, timezone

import pytest

from scripts import leaderboard, replay
from src import main, rolls, rules

UTC = timezone.utc


def dt(day, hour, minute=0, month=11):
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def row(when, price, quote=None, score="", confidence="", month=11, market_open=True):
    """A logged row. `when` is the run time, `quote` the price's own time."""
    quote = quote or when
    chi = when.astimezone(rules.CHICAGO)
    return {
        "run_utc": when.isoformat(), "run_chicago": chi.isoformat(), "rules_version": "v2",
        "market_open": "TRUE" if market_open else "FALSE", "brent_price": "" if price is None else str(price),
        "price_time_utc": quote.isoformat(), "score": str(score), "confidence": confidence,
        "price_1h": "", "price_4h": "", "price_24h": "", "price_72h": "",
        "move_1h_pct": "", "move_4h_pct": "", "move_24h_pct": "", "move_72h_pct": "",
        "score_source": "live",
    }


def nov30_rows():
    """The real 30 Nov 2026 pattern: old contract 95.62, then flip flop with the
    new contract about 4.8 lower, then only the new one."""
    return [
        row(dt(30, 18, 5), 95.91), row(dt(30, 19, 5), 95.75), row(dt(30, 20, 5), 95.62),
        row(dt(30, 21, 5), 90.80),                                   # the step
        row(dt(30, 22, 5), 95.62, quote=dt(30, 21, 55)),             # old contract re-served
        row(dt(30, 23, 5), 95.62, quote=dt(30, 22, 56)),
        row(dt(1, 0, 5, month=12), 90.64, quote=dt(30, 23, 10)),     # new contract again
        row(dt(1, 1, 5, month=12), 90.70),
    ]


ROLL = rolls.Roll(expiry_date="2026-11-30", t0=dt(30, 21, 5), old_price=95.62, new_price=90.80, gap=4.82,
                  stale_until=dt(30, 23, 30))


# ------------------------------------------------------------- calendar --

def test_expiry_dates_are_the_last_business_day_of_the_month():
    assert rolls.last_business_day(2026, 9) == date(2026, 9, 30)    # Wednesday
    assert rolls.last_business_day(2026, 10) == date(2026, 10, 30)  # 31st is a Saturday
    assert rolls.last_business_day(2026, 11) == date(2026, 11, 30)  # Monday
    assert rolls.last_business_day(2026, 12) == date(2026, 12, 31)
    assert rolls.last_business_day(2027, 1) == date(2027, 1, 29)    # 31st is a Sunday


def test_expiry_time_is_1930_london_in_utc():
    assert rolls.expiry_cutoff(date(2026, 11, 30)) == dt(30, 19, 30)
    assert rolls.expiry_cutoff(date(2026, 9, 30)) == datetime(2026, 9, 30, 18, 30, tzinfo=UTC)  # BST


def test_roll_window_is_the_expiry_and_three_days_after():
    assert rolls.expiry_for(dt(30, 18, 31)) == date(2026, 11, 30)
    assert rolls.expiry_for(dt(30, 18, 0)) is None            # earlier than the hour before expiry
    assert rolls.expiry_for(dt(3, 12, month=12)) == date(2026, 11, 30)
    assert rolls.expiry_for(dt(4, 12, month=12)) is None
    assert rolls.expiry_for(dt(4, 15, month=11)) is None      # the 4 Nov crash is nowhere near an expiry


# ------------------------------------------------------------ detection --

def test_the_30_nov_flip_flop_is_a_roll():
    found, suspects = rolls.find_rolls(nov30_rows())
    assert len(found) == 1 and not suspects
    r = found[0]
    assert (r.old_price, r.new_price, r.gap) == (95.62, 90.80, 4.82)
    assert r.t0 == dt(30, 21, 5)


def test_a_real_crash_inside_the_expiry_window_is_not_a_roll():
    """Same size step on expiry day, but the price stays down and the old level
    never comes back: indistinguishable from a real move, so not adjusted."""
    crash = [row(dt(30, 18, 5), 95.91), row(dt(30, 19, 5), 95.75), row(dt(30, 20, 5), 95.62),
             row(dt(30, 21, 5), 90.80), row(dt(30, 22, 5), 90.50), row(dt(30, 23, 5), 90.20),
             row(dt(1, 0, 5, month=12), 89.90)]
    found, suspects = rolls.find_rolls(crash)
    assert found == []
    assert len(suspects) == 1            # reported for the audit trail, never applied


def test_a_crash_and_partial_bounce_is_not_a_roll():
    bounce = [row(dt(30, 19, 5), 95.75), row(dt(30, 20, 5), 95.62), row(dt(30, 21, 5), 90.80),
              row(dt(30, 22, 5), 93.00), row(dt(30, 23, 5), 91.20)]
    assert rolls.find_rolls(bounce)[0] == []


def test_a_single_bad_tick_that_returns_and_stays_is_not_a_roll():
    spike = [row(dt(30, 19, 5), 95.75), row(dt(30, 20, 5), 95.62), row(dt(30, 21, 5), 90.80),
             row(dt(30, 22, 5), 95.60), row(dt(30, 23, 5), 95.70), row(dt(1, 0, 5, month=12), 95.66)]
    assert rolls.find_rolls(spike)[0] == []


def test_a_big_step_outside_any_expiry_window_is_never_a_roll():
    """The 4 Nov 2026 fall from 100.76 to 94.83 in one hour, with a flip flop
    shape added on purpose: outside the window nothing can be classed as a roll."""
    rows = [row(dt(4, 14, 5), 100.84), row(dt(4, 15, 5), 100.65), row(dt(4, 16, 5), 94.83),
            row(dt(4, 17, 5), 100.65), row(dt(4, 18, 5), 94.34)]
    assert rolls.find_rolls(rows) == ([], [])


def test_step_below_the_threshold_is_not_a_roll():
    small = [row(dt(30, 19, 5), 95.75), row(dt(30, 20, 5), 95.62), row(dt(30, 21, 5), 93.60),
             row(dt(30, 22, 5), 95.62), row(dt(30, 23, 5), 93.60)]
    assert rolls.find_rolls(small) == ([], [])      # 2.1 percent, under STEP_PCT


def test_the_committed_table_loads_and_holds_only_applied_rolls():
    loaded = rolls.load_table()
    assert [r.expiry_date for r in loaded] == ["2026-11-30"]
    assert loaded[0].gap == pytest.approx(4.82)
    assert len(rolls.load_table(include_unapplied=True)) == 3


# ----------------------------------------------------------- adjustment --

def test_stale_old_contract_quotes_are_moved_onto_the_new_contract():
    out = rolls.adjust_rows(nov30_rows(), [ROLL])
    prices = [float(r["brent_price"]) for r in out]
    assert prices[:3] == [95.91, 95.75, 95.62]                 # before the roll: as logged
    assert prices[4] == pytest.approx(90.80) and prices[5] == pytest.approx(90.80)   # stale: rebased
    assert prices[6] == 90.64 and prices[7] == 90.70           # new contract: untouched
    assert out[4]["brent_price_raw"] == "95.62"
    assert [r.get("roll_gap") for r in out].count("4.82") == 1  # the roll event is marked once
    assert out[3]["roll_gap"] == "4.82"


def test_raw_rows_are_not_modified():
    rows = nov30_rows()
    before = [dict(r) for r in rows]
    rolls.adjust_rows(rows, [ROLL])
    assert rows == before


def test_a_real_later_price_near_the_old_level_is_not_treated_as_stale():
    """Two days on the market has rallied back to 95.6. That is a real price."""
    later = nov30_rows() + [row(dt(2, 9, 5, month=12), 95.62)]
    out = rolls.adjust_rows(later, [ROLL])
    assert float(out[-1]["brent_price"]) == 95.62


def test_forward_move_spanning_the_roll_is_recomputed():
    rows = nov30_rows()
    rows[2]["price_4h"] = "90.64"          # 20:05 row, 4h later is after the roll
    rows[2]["move_4h_pct"] = "-5.2"
    out = rolls.adjust_rows(rows, [ROLL])
    # On the row's own basis the market rose 0.04 percent... 90.64 + 4.82 = 95.46 vs 95.62
    assert float(out[2]["move_4h_pct"]) == pytest.approx((95.46 / 95.62 - 1) * 100, abs=1e-3)
    assert rolls.spans_roll(rows[2], 4, [ROLL]) is True
    assert rolls.spans_roll(rows[0], 1, [ROLL]) is False


def test_gap_between():
    assert rolls.gap_between(dt(30, 12), dt(1, 12, month=12), [ROLL]) == 4.82
    assert rolls.gap_between(dt(30, 22), dt(1, 12, month=12), [ROLL]) == 0
    assert rolls.gap_between(dt(30, 12), dt(30, 20), [ROLL]) == 0


# ------------------------------------------------------- replay / bots ---

def long_across_roll(monkeypatch):
    """A long opened at 96.40 in the morning of 30 Nov on a score of 6, held
    across the roll, then the Friday... the replay just runs to the end."""
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": [ROLL]})
    rows = nov30_rows()
    rows.insert(0, row(dt(30, 6, 5), 96.40, score=6, confidence="high"))
    return rows


def test_a_position_open_across_a_roll_takes_no_loss_and_no_stop(monkeypatch):
    rows = leaderboard.race_rows(long_across_roll(monkeypatch))
    trades, position, _ = leaderboard.run_bot_full(leaderboard.BOTS[0], rows)
    assert trades == []                      # no stop out at 90.80
    assert position.is_open
    assert position.entry_price == pytest.approx(96.40 - 4.82)
    # 90.70 now against 91.58: a real loss of 0.88, not 5.7
    raw_rows = long_across_roll(monkeypatch)
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": []})
    raw_trades, _, _ = leaderboard.run_bot_full(leaderboard.BOTS[0], leaderboard.race_rows(raw_rows))
    assert len(raw_trades) == 1 and raw_trades[0]["reason"] == "stop"    # what used to happen


def test_best_price_is_rebased_so_the_trailing_stop_keeps_its_distance(monkeypatch):
    rows = leaderboard.race_rows(long_across_roll(monkeypatch))
    _, position, _ = leaderboard.run_bot_full(leaderboard.BOTS[0], rows)
    assert position.best_price == pytest.approx(96.40 - 4.82)   # nothing above the entry since


def test_a_genuine_fall_after_a_roll_still_stops_the_position_out(monkeypatch):
    rows = long_across_roll(monkeypatch)
    rows.append(row(dt(1, 4, 5, month=12), 85.00))      # a real 6 percent fall on the new contract
    out = leaderboard.race_rows(rows)
    trades, position, _ = leaderboard.run_bot_full(leaderboard.BOTS[0], out)
    assert len(trades) == 1 and trades[0]["reason"] == "stop" and not position.is_open
    assert trades[0]["entry_price"] == 96.40                    # shown as logged
    assert trades[0]["roll_gap"] == pytest.approx(4.82)
    assert trades[0]["pnl_usd"] < -6.0                          # (85 - 91.58) minus costs


def test_trades_wholly_before_or_after_a_roll_are_not_touched(monkeypatch):
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": [ROLL]})
    rows = [row(dt(30, 6, 5), 96.40, score=6, confidence="high"),
            row(dt(30, 8, 5), 96.0, score=-5, confidence="high"),          # reversal exit, before the roll
            ] + nov30_rows()[3:]
    adjusted = leaderboard.race_rows(rows)
    with_roll = leaderboard.run_bot_full(leaderboard.BOTS[0], adjusted)[0]
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": []})
    without = leaderboard.run_bot_full(leaderboard.BOTS[0], leaderboard.race_rows(rows))[0]
    assert with_roll == without and len(with_roll) == 1


def test_buy_and_hold_does_not_count_the_roll_gap(monkeypatch):
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": [ROLL]})
    rows = leaderboard.race_rows(nov30_rows())
    bench = leaderboard._benchmark(rows, leaderboard.last_price(rows))
    # 95.91 at the start, 90.70 at the end: the market moved -0.39, not -5.21.
    assert bench["usd"] == pytest.approx(90.70 - (95.91 - 4.82))
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": []})
    raw = leaderboard.race_rows(nov30_rows())
    assert leaderboard._benchmark(raw, leaderboard.last_price(raw))["usd"] == pytest.approx(90.70 - 95.91)


def test_calendar_bot_is_rebased_across_the_roll(monkeypatch):
    monkeypatch.setattr(rolls, "_CACHE", {"rolls": [ROLL]})
    rows = leaderboard.race_rows(long_across_roll(monkeypatch))
    trades, position, info = leaderboard.run_bot_full(leaderboard.BOTS[4], rows)
    assert position.is_open and info["open_roll"]["roll_gap"] == pytest.approx(4.82)
    assert info["open_roll"]["entry_price"] == pytest.approx(96.40)


def test_trade_report_shows_logged_entry_and_the_gap(monkeypatch):
    rows = long_across_roll(monkeypatch)
    for r in rows:
        r["context_version"] = ""
    report = leaderboard.bot_trades_report(rows)
    mine = [t for t in report["trades"] if t["bot"] == "original"]
    assert len(mine) == 1 and mine[0]["status"] == "open"
    assert mine[0]["entry_price"] == 96.40 and mine[0]["roll_gap_applied"] == pytest.approx(4.82)


# ------------------------------------------------------------ live path --

def test_live_run_outside_a_window_changes_nothing():
    rows = [row(dt(10, 9, 5), 100.0), row(dt(10, 10, 5), 100.5)]
    out = rolls.live_adjust(rows, 94.0, dt(10, 11, 5))     # a 6 percent fall, but nowhere near an expiry
    assert out.price == 94.0 and out.roll is None and not out.pending


def test_live_first_step_is_held_back_not_acted_on():
    rows = nov30_rows()[:3]
    out = rolls.live_adjust(rows, 90.80, dt(30, 21, 5))
    assert out.pending is True and out.price is None


def test_live_a_step_that_persists_is_released_and_acted_on():
    rows = nov30_rows()[:4]
    out = rolls.live_adjust(rows, 90.50, dt(30, 22, 5))     # second run: still down, old level never seen
    assert out.pending is False and out.roll is None and out.price == 90.50


def test_live_roll_confirmed_by_the_flip_flop_and_stale_price_rebased():
    rows = nov30_rows()
    out = rolls.live_adjust(rows[:6], 90.64, dt(30, 23, 10))   # old re-served twice, now the new level again
    assert out.roll is not None and out.roll.gap == pytest.approx(4.82)
    assert out.price == 90.64
    stale = rolls.live_adjust(rows[:4], 95.62, dt(30, 21, 55))  # the old level seen once, not confirmed yet
    assert stale.roll is None and stale.pending and stale.price is None
    later_stale = rolls.live_adjust(rows[:7], 95.62, dt(30, 23, 40))   # confirmed, then a stale re-serve
    assert later_stale.roll is not None and later_stale.price == pytest.approx(90.80)


def test_live_minute_data_can_confirm_straight_away():
    rows = nov30_rows()[:4]

    def minute_feed(start, end):
        return [(dt(30, 21, 6), 95.62), (dt(30, 21, 18), 90.79), (dt(30, 21, 26), 95.62),
                (dt(30, 21, 42), 90.77)]

    out = rolls.live_adjust(rows, 90.77, dt(30, 21, 42), fetch_range=minute_feed)
    assert out.roll is not None and out.roll.gap == pytest.approx(4.82)


def test_live_never_raises():
    def boom(a, b):
        raise RuntimeError("api down")
    rows = nov30_rows()[:4]
    out = rolls.live_adjust(rows, 90.50, dt(30, 22, 5), fetch_range=boom)
    assert out.price == 90.50          # fails soft to the price as it is


def test_apply_roll_moves_the_position_once():
    pos = rules.Position(side="long", entry_price=96.26, entry_utc=dt(30, 4, 5).isoformat(),
                         entry_score=4, best_price=96.78)
    adj = rolls.LiveAdjust(90.64, roll=ROLL)
    moved, note = main.apply_roll(pos, adj, True)
    assert moved.entry_price == pytest.approx(91.44) and moved.best_price == pytest.approx(91.96)
    assert moved.roll_applied == dt(30, 21, 5).isoformat() and "gap=4.82" in note
    again, note2 = main.apply_roll(moved, adj, True)
    assert again == moved and note2 == ""                      # the next run does not take it off twice


def test_apply_roll_skips_positions_opened_after_the_roll_and_missing_marker_column():
    late = rules.Position(side="long", entry_price=90.7, entry_utc=dt(30, 23, 5).isoformat(), best_price=90.7)
    assert main.apply_roll(late, rolls.LiveAdjust(90.7, roll=ROLL), True)[0] == late
    early = rules.Position(side="long", entry_price=96.0, entry_utc=dt(30, 4, 5).isoformat(), best_price=96.0)
    kept, note = main.apply_roll(early, rolls.LiveAdjust(90.7, roll=ROLL), False)
    assert kept == early and "no_roll_applied_column" in note   # cannot be made idempotent, so not applied
    flat = rules.FLAT
    assert main.apply_roll(flat, rolls.LiveAdjust(90.7, roll=ROLL), True) == (flat, "")


def test_the_30_nov_sequence_through_the_live_path_never_stops_the_long():
    """Walk the real 30 Nov sequence run by run the way main.run does: a long
    from 96.26 with the best price 96.78 must survive."""
    pos = rules.Position(side="long", entry_price=96.26, entry_utc=dt(30, 4, 5).isoformat(),
                         entry_score=4, best_price=96.78, trade_id="T")
    rows = nov30_rows()
    seen = []
    for i in range(3, len(rows)):
        r = rows[i]
        when = rolls.quote_time(r)
        adj = rolls.live_adjust(rows[:i], float(r["brent_price"]), when)
        pos, _ = main.apply_roll(pos, adj, True)
        d = rules.decide(score=1, confidence="low", position=pos, now_chicago=rules.to_chicago(dt(30, 21, 5)),
                         price=adj.price)
        seen.append(d.action)
        pos = d.position_after
    assert "close" not in seen and pos.is_open


def test_a_jump_across_a_data_gap_is_not_a_step():
    """On 2 Nov the vendor had no quotes for nine hours and the price was 3.6
    percent lower after it. A move over a gap is not a step, however big."""
    gapped = [row(dt(30, 8, 5), 95.75), row(dt(30, 19, 5), 91.00)]
    assert rolls.scan(rolls.quotes_from_rows(gapped)).status == "none"
    out = rolls.live_adjust(gapped[:1], 91.0, dt(30, 19, 5))
    assert out.price == 91.0 and not out.pending


# ------------------------------------------------- a whole hourly run ----

def test_main_run_walks_the_30_nov_roll_without_a_stop(monkeypatch):
    """main.run, hour by hour through the real 30 Nov sequence, with a long from
    96.26 (best 96.78) in the state tab. It must stay open and end rebased."""
    from src import news, price as price_client, sheets
    from tests.fakes import FakeSheets
    from tests.test_main import _FrozenDatetime

    client = FakeSheets()
    monkeypatch.setattr(sheets, "open_client", lambda dry_run=False: client)
    monkeypatch.setattr(main.sheets, "open_client", lambda dry_run=False: client)
    monkeypatch.setattr(main, "datetime", _FrozenDatetime)
    monkeypatch.setattr(main.news, "collect", lambda known, now, **k: [])
    monkeypatch.setattr(main.price_client, "fetch_brent_range", lambda a, b, session=None: [])

    history = nov30_rows()[:3]
    for h in history:
        h.update(score="2", confidence="low", direction="neutral", rules_version="v2")
    client.append("signals", history)
    client.state = {"position": "long", "entry_price": 96.26, "entry_utc": dt(30, 4, 5).isoformat(),
                    "entry_score": 4, "best_price": 96.78, "trade_id": "T-1", "last_run_utc": dt(30, 20, 5).isoformat(),
                    "roll_applied": ""}
    steps = [(dt(30, 21, 5), 90.80, dt(30, 21, 5)), (dt(30, 22, 5), 95.62, dt(30, 21, 55)),
             (dt(30, 23, 5), 95.62, dt(30, 22, 56)), (dt(1, 0, 5, month=12), 90.64, dt(30, 23, 10)),
             (dt(1, 1, 5, month=12), 90.70, dt(1, 1, 0, month=12))]
    notes = []
    for run_at, value, quoted in steps:
        _FrozenDatetime.now_value = run_at
        quote = price_client.PriceQuote(price=value, price_time_utc=quoted.isoformat())
        monkeypatch.setattr(main.price_client, "fetch_brent", lambda *a, q=quote, **k: q)
        assert main.run(force=True) == 0
        notes.append(client.records("signals")[-1]["notes"])
        assert client.records("trades") == [], "a stop fired at %s" % run_at
    state = client.get_state()
    assert state["position"] == "long"
    assert float(state["entry_price"]) == pytest.approx(91.44)
    assert float(state["best_price"]) == pytest.approx(91.96)
    assert state["roll_applied"] == dt(30, 21, 5).isoformat()
    assert "roll_step_unconfirmed" in notes[0]
    assert any("roll_rebased_gap=4.82" in n for n in notes)
    assert [float(r["brent_price"]) for r in client.records("signals")[3:]] == [90.80, 95.62, 95.62, 90.64, 90.70]  # as logged


def test_when_the_position_cannot_be_rebased_the_price_is_not_acted_on(monkeypatch):
    """A state tab with no roll_applied column cannot make the rebase idempotent, so a
    confirmed roll must not leave the rules comparing a new contract price to an old entry."""
    from tests.fakes import FakeSheets
    from tests.test_main import _FrozenDatetime
    from src import sheets
    client = FakeSheets()
    monkeypatch.setattr(sheets, "open_client", lambda dry_run=False: client)
    monkeypatch.setattr(main.sheets, "open_client", lambda dry_run=False: client)
    monkeypatch.setattr(main, "datetime", _FrozenDatetime)
    monkeypatch.setattr(main.news, "collect", lambda known, now, **k: [])
    monkeypatch.setattr(main.price_client, "fetch_brent_range", lambda a, b, session=None: [])
    history = nov30_rows()[:6]
    for h in history:
        h.update(score="2", confidence="low", direction="neutral", rules_version="v2")
    client.append("signals", history)
    state = {"position": "long", "entry_price": 96.26, "entry_utc": dt(30, 4, 5).isoformat(), "entry_score": 4,
             "best_price": 96.78, "trade_id": "T-1", "last_run_utc": dt(30, 23, 5).isoformat()}   # no roll_applied key
    client.state = state
    from src import price as price_client
    _FrozenDatetime.now_value = dt(1, 0, 5, month=12)
    quote = price_client.PriceQuote(price=90.64, price_time_utc=dt(30, 23, 10).isoformat())
    monkeypatch.setattr(main.price_client, "fetch_brent", lambda *a, **k: quote)
    assert main.run(force=True) == 0
    row = client.records("signals")[-1]
    assert "no_roll_applied_column" in row["notes"] and client.records("trades") == []
    assert float(client.get_state()["entry_price"]) == 96.26       # untouched
