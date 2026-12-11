"""Shared plumbing for the Bot 18 "Edge" inputs: HTTP with a hard cap, request counting,
the append-only long-format log, and time helpers.

Nothing here ever raises into a caller that is collecting: `http_get` returns a
`Resp` whose `.error` says what went wrong. Every input module is built on that, so a
dead source costs one blank, never a failed run.
"""

from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import requests

ROOT = Path(__file__).resolve().parent.parent.parent
EDGE_DIR = ROOT / "data" / "edge"
USER_AGENT = "oil-edge-research/1.0 (github.com/beausiff/Oil-signal-logger; research, low rate)"
DEFAULT_TIMEOUT = 20
MAX_BYTES = 12_000_000
HISTORY_REQUEST_CAP = 2000          # per source, for history pulls

LOG_COLUMNS = ["ts_utc", "key", "value", "as_of_utc", "source", "note"]


# ------------------------------------------------------------------ time --

def parse_utc(value) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def from_unix(seconds) -> datetime:
    return datetime.fromtimestamp(float(seconds), tz=timezone.utc)


def to_float(value) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in ("nan", "none", "null", ".", "n/a"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


# ------------------------------------------------------------------ http --

@dataclass
class Resp:
    status: int = 0
    text: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    error: str = ""
    url: str = ""
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 300

    def json(self):
        try:
            return json.loads(self.text)
        except (ValueError, TypeError):
            return None


def http_get(url: str, params: Optional[dict] = None, headers: Optional[dict] = None,
             timeout: float = DEFAULT_TIMEOUT, max_bytes: int = MAX_BYTES,
             session: Optional[requests.Session] = None) -> Resp:
    """One GET. Never raises. The body is cut at `max_bytes` (so a huge file cannot hang a run)."""
    started = time.monotonic()
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdrs.update(headers or {})
    try:
        getter = (session or requests).get
        r = getter(url, params=params, headers=hdrs, timeout=timeout, stream=True)
        chunks, size = [], 0
        for chunk in r.iter_content(chunk_size=65536):
            chunks.append(chunk)
            size += len(chunk)
            if size >= max_bytes:
                break
        r.close()
        body = b"".join(chunks)[:max_bytes].decode(r.encoding or "utf-8", errors="replace")
        return Resp(status=r.status_code, text=body, headers=dict(r.headers), url=r.url,
                    seconds=time.monotonic() - started)
    except requests.RequestException as exc:
        return Resp(error=f"{type(exc).__name__}: {str(exc)[:160]}", url=url, seconds=time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - a collector must not die on a decode quirk
        return Resp(error=f"{type(exc).__name__}: {str(exc)[:160]}", url=url, seconds=time.monotonic() - started)


class RequestCounter:
    """Per source request count kept in a file, written BEFORE the request is made."""

    def __init__(self, path: Optional[Path] = None, cap: int = HISTORY_REQUEST_CAP):
        self.path = Path(path) if path else EDGE_DIR / "requests_used.csv"      # csv: *.json is gitignored
        self.cap = cap
        self.counts: Dict[str, int] = {}
        try:
            with open(self.path, newline="") as fh:
                for rec in csv.DictReader(fh):
                    self.counts[rec["source"]] = int(rec["count"])
        except (OSError, KeyError, ValueError):
            self.counts = {}

    def allow(self, source: str) -> bool:
        return self.counts.get(source, 0) < self.cap

    def consume(self, source: str) -> bool:
        if not self.allow(source):
            return False
        self.counts[source] = self.counts.get(source, 0) + 1
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["source", "count"])
                for k, v in sorted(self.counts.items()):
                    w.writerow([k, v])
        except OSError:
            pass
        return True


# ------------------------------------------------------------------- log --

def month_file(when: datetime, root: Optional[Path] = None) -> Path:
    return (Path(root) if root else EDGE_DIR) / f"live_{when.strftime('%Y-%m')}.csv"


def append_rows(rows: Iterable[dict], when: datetime, root: Optional[Path] = None) -> int:
    rows = list(rows)
    if not rows:
        return 0
    path = month_file(when, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        for row in rows:
            w.writerow({c: ("" if row.get(c) is None else row.get(c)) for c in LOG_COLUMNS})
    return len(rows)


def read_log(now: datetime, months_back: int = 2, root: Optional[Path] = None) -> List[dict]:
    """Every logged row from this and the previous months whose log time is <= now."""
    out: List[dict] = []
    seen = set()
    cur = now.replace(day=1)
    for _ in range(months_back + 1):
        path = month_file(cur, root)
        if path.exists() and path not in seen:
            seen.add(path)
            try:
                with open(path, newline="", encoding="utf-8") as fh:
                    for rec in csv.DictReader(fh):
                        t = parse_utc(rec.get("ts_utc"))
                        if t is not None and t <= now:
                            rec["_t"] = t
                            out.append(rec)
            except OSError:
                pass
        cur = (cur - timedelta(days=1)).replace(day=1)
    out.sort(key=lambda r: r["_t"])
    return out


def row(now: datetime, key: str, value, as_of: Optional[datetime] = None, source: str = "", note: str = "") -> dict:
    return {"ts_utc": iso(now), "key": key, "value": value,
            "as_of_utc": iso(as_of) if as_of else "", "source": source, "note": note}


def write_csv(path: Path, columns: List[str], rows: Iterable[dict]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def read_csv(path: Path) -> List[dict]:
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []
