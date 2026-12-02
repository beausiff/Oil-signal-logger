"""Rewrite the standings files in backup/ from the CSVs already exported there.

    python -m scripts.refresh_json

The hourly job exports the sheet to backup/*.csv. Until now the three standings
files (leaderboard.json, bot_trades.json, leaderboard_b.json) were written only by
the weekly backup, so they sat days behind the rows. This rebuilds them from the
CSVs, with no sheet access, so the hourly commit carries all of them.

Each file is built on its own and any failure is printed and skipped, so one bad
input never loses the others and never fails the job. Deterministic: the same
CSVs give byte identical files, so an hour with no new rows makes no commit.
"""

from __future__ import annotations

import csv
import os
import sys
from typing import List

from scripts import leaderboard, leaderboard_b

BACKUP = "backup"


def read_csv(name: str) -> List[dict]:
    path = os.path.join(BACKUP, name)
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def feed_b_start() -> str:
    for row in read_csv("feed_b_state.csv"):
        if row.get("key") == "start_utc":
            return row.get("value", "")
    return ""


def main() -> int:
    main_rows = read_csv("signals.csv")
    b_rows = read_csv("signals_b.csv")
    steps = [
        ("leaderboard.json", lambda: _write_main(main_rows)),
        ("bot_trades.json", lambda: _write_trades(main_rows)),
        ("leaderboard_b.json", lambda: _write_b(main_rows, b_rows)),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - one file failing must not lose the others
            print("%s NOT refreshed: %s: %s" % (name, type(exc).__name__, exc))
    return 0


def _write_main(rows: List[dict]) -> None:
    table = leaderboard.standings(rows)
    if table["started"]:
        leaderboard._write_json("leaderboard.json", table)


def _write_trades(rows: List[dict]) -> None:
    if leaderboard.race_rows(rows):
        leaderboard._write_json("bot_trades.json", leaderboard.bot_trades_report(rows))


def _write_b(main_rows: List[dict], b_rows: List[dict]) -> None:
    if b_rows:
        table = leaderboard_b.build(main_rows, b_rows, state_start=feed_b_start())
        print("wrote %s" % leaderboard_b.write_json(table))


if __name__ == "__main__":
    sys.exit(main())
