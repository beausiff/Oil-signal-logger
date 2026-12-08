"""OANDA Brent follows ICE: daily halt 23:00 to 01:00 London. Deferral and the retry job."""

from datetime import datetime, timedelta, timezone

import pytest

from scripts import broker_retry
from src import broker, main, sheets
from tests.fakes import FakeSheets
from tests.test_broker import ACCOUNT, FakeOanda, demo  # noqa: F401 - demo is a fixture
from tests.test_main import _FrozenDatetime, fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


# ------------------------------------------------------------ the window ----
def test_winter_halt_is_23_to_01_utc():
    assert broker.halt_reopen(utc(2026, 12, 8, 0, 5)) == utc(2026, 12, 8, 1, 0)
    assert broker.halt_reopen(utc(2026, 12, 8, 23, 30)) == utc(2026, 12, 9, 1, 0)
    assert broker.halt_reopen(utc(2026, 12, 8, 23, 0)) == utc(2026, 12, 9, 1, 0)
    assert broker.halt_reopen(utc(2026, 12, 8, 1, 0)) is None
    assert broker.halt_reopen(utc(2026, 12, 8, 22, 59)) is None
    assert broker.halt_reopen(utc(2026, 12, 8, 12, 0)) is None


def test_summer_halt_is_22_to_00_utc():
    assert broker.halt_reopen(utc(2026, 7, 8, 22, 5)) == utc(2026, 7, 9, 0, 0)
    assert broker.halt_reopen(utc(2026, 7, 8, 23, 59)) == utc(2026, 7, 9, 0, 0)
    assert broker.halt_reopen(utc(2026, 7, 8, 0, 0)) is None  # reopened at 00:00 UTC
    assert broker.halt_reopen(utc(2026, 7, 8, 21, 59)) is None
    # 00:05 UTC is 01:05 London in summer, already open (the winter rejection hour).
    assert broker.halt_reopen(utc(2026, 7, 8, 0, 5)) is None


def test_halt_notes_and_retry_time():
    assert broker.is_halt_note("oanda_demo=deferred_halt")
    assert broker.is_halt_note("oanda_demo_error=BrokerError: rejected: MARKET_HALTED")
    assert broker.is_halt_note("oanda_demo_error=BrokerError: BCO_USD not tradeable now")
    assert not broker.is_halt_note("oanda_demo=closed:5@91.4")
    assert not broker.is_halt_note("oanda_demo_error=BrokerError: 401")
    inside = utc(2026, 12, 8, 0, 5)
    assert broker.retry_time("oanda_demo=deferred_halt", inside) == utc(2026, 12, 8, 1, 1)
    assert broker.retry_time("oanda_demo=in_sync", inside) is None
    outside = utc(2026, 12, 8, 12, 0)  # a halt outside the known window: short fixed delay
    assert broker.retry_time("oanda_demo_error=x MARKET_HALTED", outside) == utc(2026, 12, 8, 12, 10)


# ---------------------------------------------------------------- sync ----
def sync(fake, desired, allow_open, halted_until=None):
    return broker.sync(desired, allow_open, client=broker.Oanda(http=fake), halted_until=halted_until)


def test_halted_sync_sends_nothing_when_an_order_is_needed(demo):
    until = utc(2026, 12, 8, 1, 0)
    fake = FakeOanda(trades=[{"id": "5", "instrument": "BCO_USD", "units": "5"}])
    assert sync(fake, "flat", False, until) == "oanda_demo=deferred_halt"
    assert fake.orders() == []
    fake = FakeOanda()
    assert sync(fake, "long", True, until) == "oanda_demo=deferred_halt"
    assert fake.orders() == []


def test_halted_sync_with_nothing_to_do_is_in_sync(demo):
    until = utc(2026, 12, 8, 1, 0)
    assert sync(FakeOanda(), "flat", False, until) == "oanda_demo=in_sync"
    held = FakeOanda(trades=[{"id": "5", "instrument": "BCO_USD", "units": "5"}])
    assert sync(held, "long", False, until) == "oanda_demo=in_sync"


def test_dispatch_retry_posts_to_the_workflow(monkeypatch):
    sent = {}

    class Http:
        @staticmethod
        def post(url, json=None, headers=None, timeout=None):
            sent.update(url=url, json=json, headers=headers)
            return type("R", (), {"status_code": 204})()

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    out = broker.dispatch_retry(utc(2026, 12, 8, 1, 1), http=Http)
    assert out == "oanda_retry=dispatched:01:01Z"
    assert sent["url"].endswith("/repos/o/r/actions/workflows/broker_retry.yml/dispatches")
    assert sent["json"]["inputs"]["not_before"] == "2026-12-08T01:01:00+00:00"
    monkeypatch.delenv("GITHUB_TOKEN")
    assert broker.dispatch_retry(utc(2026, 12, 8, 1, 1), http=Http).startswith("oanda_retry=not_dispatched")


# ------------------------------------------------------------ main path ----
def test_hourly_run_defers_in_the_halt_and_dispatches_the_retry(wired, monkeypatch, demo):
    _FrozenDatetime.now_value = utc(2026, 12, 9, 0, 5)  # Tue 18:05 Chicago: CME open, ICE halted
    fake = FakeOanda()
    real = broker.Oanda
    monkeypatch.setattr(broker, "Oanda", lambda: real(http=fake))
    order = []
    monkeypatch.setattr(main.broker, "dispatch_retry",
                        lambda at: order.append(("dispatch", at, wired.get_state()["position"])) or "x")
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)

    assert main.run() == 0

    assert fake.orders() == []
    assert "oanda_demo=deferred_halt" in wired.records(sheets.SIGNALS)[0]["notes"]
    # Dispatched once, for reopen plus a minute, after the new position was written.
    assert order == [("dispatch", utc(2026, 12, 9, 1, 1), "long")]


def test_hourly_run_outside_the_halt_does_not_dispatch(wired, monkeypatch, demo):
    fake = FakeOanda()
    real = broker.Oanda
    monkeypatch.setattr(broker, "Oanda", lambda: real(http=fake))
    monkeypatch.setattr(main.broker, "dispatch_retry", lambda at: pytest.fail("dispatched"))
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)
    assert main.run() == 0
    assert len(fake.orders()) == 1


def test_a_halt_rejection_outside_the_known_window_also_dispatches(wired, monkeypatch, demo):
    fake = FakeOanda(reject=True)
    real = broker.Oanda
    monkeypatch.setattr(broker, "Oanda", lambda: real(http=fake))
    got = []
    monkeypatch.setattr(main.broker, "dispatch_retry", lambda at: got.append(at) or "x")
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)
    assert main.run() == 0
    assert "MARKET_HALTED" in wired.records(sheets.SIGNALS)[0]["notes"]
    assert got == [_FrozenDatetime.now_value + broker.UNKNOWN_HALT_RETRY]


# ----------------------------------------------------------- retry job ----
NOW = utc(2026, 12, 9, 1, 1)


class StateSheet:
    def __init__(self, state):
        self.state = state

    def get_state(self):
        return self.state


def state(position="flat", entry=None, last_run=utc(2026, 12, 9, 0, 23)):
    return {"position": position, "entry_utc": entry.isoformat() if entry else "",
            "last_run_utc": last_run.isoformat() if last_run else ""}


def retry(fake, st, not_before=NOW, now=NOW):
    sleeps = []
    code = broker_retry.run(not_before, now=lambda: now, sleep=sleeps.append,
                            client=StateSheet(st), oanda=broker.Oanda(http=fake))
    return code, sleeps


def test_retry_closes_when_state_is_flat(demo, capsys):
    fake = FakeOanda(trades=[{"id": "5", "instrument": "BCO_USD", "units": "5"}])
    assert retry(fake, state("flat"))[0] == 0
    assert fake.trades == []
    assert "closed:5@74.900" in capsys.readouterr().out


def test_retry_opens_only_when_the_entry_is_fresh(demo):
    fake = FakeOanda()
    retry(fake, state("long", entry=NOW - timedelta(minutes=60)))
    assert [t["units"] for t in fake.trades] == ["1"]

    stale = FakeOanda()
    retry(stale, state("long", entry=NOW - timedelta(minutes=91)))
    assert stale.trades == [] and stale.orders() == []


def test_retry_is_idempotent_with_the_hourly_run(demo):
    fake = FakeOanda(trades=[{"id": "5", "instrument": "BCO_USD", "units": "1"}])
    retry(fake, state("long", entry=NOW - timedelta(minutes=30)))
    assert fake.orders() == []  # already open: nothing sent


def test_retry_waits_for_the_reopen_and_caps_the_wait(demo, capsys):
    fake = FakeOanda()
    _, sleeps = retry(fake, state("flat"), not_before=NOW, now=NOW - timedelta(minutes=38))
    assert sleeps == [38 * 60]

    idle = FakeOanda()
    _, sleeps = retry(idle, state("long", entry=NOW), not_before=NOW, now=NOW - timedelta(minutes=76))
    assert sleeps == [] and idle.calls == []
    assert "hourly run handles it" in capsys.readouterr().out


def test_retry_does_nothing_on_an_empty_state(demo):
    fake = FakeOanda(trades=[{"id": "5", "instrument": "BCO_USD", "units": "5"}])
    retry(fake, dict(sheets.EMPTY_STATE))
    assert fake.orders() == []


def test_retry_tries_again_if_still_halted_then_gives_up(demo):
    fake = FakeOanda(reject=True)
    code, sleeps = retry(fake, state("long", entry=NOW))
    assert code == 0
    assert sleeps == [broker_retry.ATTEMPT_GAP_SECONDS] * (broker_retry.ATTEMPTS - 1)
    assert len(fake.orders()) == broker_retry.ATTEMPTS


def test_retry_never_writes_the_signals_sheet(demo):
    # The job only has get_state: StateSheet has no append or write_state to call.
    fake = FakeOanda()
    assert retry(fake, state("flat"))[0] == 0
