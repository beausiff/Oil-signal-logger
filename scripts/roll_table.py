"""Rebuild data/contract_rolls.csv from the logged rows.

    python -m scripts.roll_table              # reads backup/signals.csv and backup/signals_b.csv

Runs the detection rule in src/rolls.py over the logged prices and writes every
confirmed roll (applied=yes) and every suspected one that failed the flip flop
test (applied=no, never used). The table is the audit trail for the roll layer.
Where the minute level price file of the feed B backtest covers the roll, its
numbers are added to the how_determined text.
"""

from __future__ import annotations

import csv
import sys
from datetime import timedelta
from pathlib import Path

from src import rolls
from src.outcomes import parse_utc

ROOT = Path(__file__).resolve().parent.parent
MINUTE_FILE = ROOT / "backtest" / "feedb_prices.csv"


def minute_evidence(roll: rolls.Roll):
    """(text, last old level print) from the minute feed, for the six hours from
    the roll. ("", None) when the file does not cover it."""
    if not MINUTE_FILE.exists():
        return "", None
    pts = []
    with open(MINUTE_FILE, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row["kind"] == "point":
                when = parse_utc(row["ts_utc"])
                if when is not None:
                    pts.append((when, float(row["value"])))
    from datetime import date
    lo = rolls.expiry_window(date.fromisoformat(roll.expiry_date))[0]
    hi = roll.t0 + timedelta(hours=6)
    inside = sorted(p for p in pts if lo <= p[0] <= hi)
    if not inside:
        return "", None
    old = [p for p in inside if abs(p[1] - roll.old_price) <= rolls.RETURN_TOL]
    new = [p for p in inside if p[1] <= roll.old_price * (1 - rolls.STEP_PCT / 100)]
    if not old or not new:
        return "", None
    last_old = max(p[0] for p in old)
    first_new = min(p[0] for p in new)
    text = ("; minute feed: %d prints at the old level, last at %s UTC, %d prints at the new level, first at %s UTC"
            % (len(old), last_old.strftime("%m-%d %H:%M"), len(new), first_new.strftime("%m-%d %H:%M")))
    return text, last_old


def main() -> int:
    seen = {}
    suspects = {}
    for name in ("signals.csv", "signals_b.csv"):
        path = ROOT / "backup" / name
        if not path.exists():
            continue
        with open(path, newline="", encoding="utf-8") as handle:
            found, maybe = rolls.find_rolls(list(csv.DictReader(handle)))
        for r in found:
            seen.setdefault(r.expiry_date, r)
        for s in maybe:
            suspects.setdefault(s["expiry_date"], s)
    final = []
    for r in seen.values():
        text, last_old = minute_evidence(r)
        fields = dict(r.__dict__, how=r.how + text)
        if last_old is not None:
            # The minute feed saw the old contract re-served later than the hourly rows did.
            fields["stale_until"] = max(r.stale_until, last_old + timedelta(minutes=rolls.STALE_MARGIN_MINUTES))
        final.append(rolls.Roll(**fields))
    rest = [s for k, s in suspects.items() if k not in seen]
    rolls.write_table(rolls.TABLE_PATH, final, rest)
    print("wrote %s: %d applied, %d suspected not applied" % (rolls.TABLE_PATH, len(final), len(rest)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
