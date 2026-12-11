"""The hourly Edge collector: one call gathers every input, appends to data/edge/live_YYYY-MM.csv and
never raises. Each input runs in its own try block and under a shared time budget, so one dead source
costs only its own rows. Run it with `python -m src.signals.collect`; it always exits 0."""

from __future__ import annotations

import csv
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import aviation, common, fastfeeds, internals, predmarkets, selfgrade, shipping
from .common import http_get

TOTAL_BUDGET_SECONDS = 240
STATUS_PATH = common.EDGE_DIR / "collector_status.csv"
STATUS_COLUMNS = ["ts_utc", "step", "rows", "seconds", "error"]


def steps(now: datetime, get: Callable) -> List[tuple]:
    def pm_step():
        tracked = predmarkets.rediscover(now, get)
        return predmarkets.collect(now, get, tracked)
    return [("predmarkets", pm_step),
            ("internals", lambda: internals.collect(now, get)),
            ("oilprice_curve", lambda: internals.oilprice_curve(now, get)),
            ("aviation", lambda: aviation.collect_aviation(now, get)),
            ("airspace", lambda: aviation.collect_airspace(now, get)),
            ("shipping", lambda: shipping.collect(now, get)),
            ("fastfeeds", lambda: fastfeeds.collect(now, get))]


def run(now: Optional[datetime] = None, root: Optional[Path] = None, get: Callable = http_get,
        only: Optional[List[str]] = None) -> Dict[str, dict]:
    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    summary: Dict[str, dict] = {}
    status_rows = []
    for name, fn in steps(now, get):
        if only and name not in only:
            continue
        t0 = time.monotonic()
        if t0 - started > TOTAL_BUDGET_SECONDS:
            summary[name] = {"rows": 0, "error": "skipped: time budget used up"}
            status_rows.append({"ts_utc": common.iso(now), "step": name, "rows": 0, "seconds": 0, "error": "budget"})
            continue
        try:
            rows = fn() or []
            n = common.append_rows(rows, now, root)
            summary[name] = {"rows": n, "error": ""}
        except Exception as exc:  # noqa: BLE001 - a collector never fails the workflow
            summary[name] = {"rows": 0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            traceback.print_exc(limit=2)
        status_rows.append({"ts_utc": common.iso(now), "step": name, "rows": summary[name]["rows"],
                            "seconds": round(time.monotonic() - t0, 1), "error": summary[name]["error"]})
    try:
        _append_status(status_rows, root)
        update_selfgrade()
    except Exception:  # noqa: BLE001
        traceback.print_exc(limit=2)
    return summary


def _append_status(rows: List[dict], root: Optional[Path] = None) -> None:
    path = (Path(root) if root else common.EDGE_DIR) / "collector_status.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=STATUS_COLUMNS)
        if new:
            w.writeheader()
        w.writerows(rows)


def update_selfgrade() -> int:
    """Rebuild the graded track record from the committed backups (zero model calls, about a second)."""
    records = selfgrade.build_from_committed()
    if records:
        selfgrade.write_track(records)
    return len(records)


def main() -> int:
    summary = run()
    for name, s in summary.items():
        print(f"{name}: rows={s['rows']} {s['error']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
