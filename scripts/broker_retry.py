"""Retry the OANDA practice mirror once OANDA reopens after its daily halt.

Dispatched by the hourly run (src/broker.dispatch_retry) when an order was
deferred or rejected by a market halt. Waits until --not-before (capped), reads
the desired position from the live `state` tab, and calls broker.sync. Reads the
sheet only: it never writes the signals sheet. Idempotent with the hourly run
because broker.sync reads OANDA's open trades first.

    python -m scripts.broker_retry --not-before 2026-12-09T01:01:00+00:00
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from src import broker, outcomes, sheets

MAX_WAIT = timedelta(minutes=75)
ENTRY_FRESH = timedelta(minutes=90)
ATTEMPTS = 3
ATTEMPT_GAP_SECONDS = 180


def desired_from_state(state: dict, now_utc: datetime):
    """(side, allow_open) from the state tab row, or None if the row is not trustworthy."""
    if not (state.get("last_run_utc") or "").strip():
        return None  # an empty state must never be read as "flat" and close a position
    side = (state.get("position") or "flat").strip().lower()
    if side not in ("long", "short"):
        return "flat", False
    entry = outcomes.parse_utc((state.get("entry_utc") or "").strip())
    fresh = entry is not None and timedelta(0) <= now_utc - entry <= ENTRY_FRESH
    return side, fresh


def run(not_before: datetime, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        sleep: Callable[[float], None] = time.sleep, client=None, oanda=None) -> int:
    wait = not_before - now()
    if wait > MAX_WAIT:
        print("broker_retry: reopen is %s away, over the %s cap; the hourly run handles it"
              % (wait, MAX_WAIT))
        return 0
    if wait.total_seconds() > 0:
        print("broker_retry: waiting %ds until %s" % (wait.total_seconds(), not_before.isoformat()))
        sleep(wait.total_seconds())

    for attempt in range(1, ATTEMPTS + 1):
        try:
            state = (client or sheets.open_client()).get_state()
        except Exception as exc:  # noqa: BLE001 - fail soft
            print("broker_retry: could not read state (%s: %s)" % (type(exc).__name__, exc))
            return 0
        desired = desired_from_state(state, now())
        if desired is None:
            print("broker_retry: state tab empty, doing nothing")
            return 0
        side, allow_open = desired
        note = broker.sync(side, allow_open, client=oanda)
        print("broker_retry: attempt %d desired=%s allow_open=%s -> %s"
              % (attempt, side, allow_open, note or "broker off"))
        if not broker.is_halt_note(note) or attempt == ATTEMPTS:
            return 0
        sleep(ATTEMPT_GAP_SECONDS)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--not-before", required=True, help="ISO time, UTC")
    args = parser.parse_args(argv)
    when = outcomes.parse_utc(args.not_before)
    if when is None:
        print("broker_retry: bad --not-before %r" % args.not_before)
        return 0
    return run(when)


if __name__ == "__main__":
    sys.exit(main())
