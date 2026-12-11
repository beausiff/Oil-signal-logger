"""The "what's coming" log for Bot 17: scheduled or expected events, read from the headlines.

Pure functions, no network. Each run the model reads the new headlines into structured items
(src/anticipation.py); this module checks them, merges them into a rolling persisted log,
expires what is past, and renders the part that matters for the next 72 hours.

No lookahead: an event enters the log only at the run that saw a headline for it, with that
headline's own published time kept beside it, and the log at any hour is a function of the
headlines up to that hour (the backtest rebuilds it hour by hour from the banked headlines).

Static calendar: data/recurring_events.csv (weekly reports) and data/opec_meetings.csv are
known in advance, so they are added at render time and are not stored in the log.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import outcomes

ROOT = Path(__file__).resolve().parent.parent
RECURRING_FILE = ROOT / "data" / "recurring_events.csv"
OPEC_FILE = ROOT / "data" / "opec_meetings.csv"

CATEGORIES = ("vote", "election", "leadership", "deadline", "ultimatum", "opec", "inventory",
              "sanctions", "talks", "summit", "military", "other")
DIRECTIONS = ("up", "down", "unclear")
OPEN, OCCURRED, CANCELLED, EXPIRED = "open", "occurred", "cancelled", "expired"
STATUSES = (OPEN, OCCURRED, CANCELLED, EXPIRED)

# An event with no expected time at all is kept this long, an event with a window is
# kept until the window has been over for the grace period.
UNDATED_LIFETIME_DAYS = 7
EXPIRY_GRACE_HOURS = 6
# Further out than this an expected time is not believed (a model reading "by year end").
MAX_LOOKAHEAD_DAYS = 45
MAX_OPEN_EVENTS = 80
MAX_TEXT = 160
MERGE_JACCARD = 0.5
MERGE_TIME_SLACK_HOURS = 48

_STOP = set("the a an of to in on at for and or with by from as is are be will may could would says say said "
            "after before over amid new its it that this into up down vs".split())
_WORD = re.compile(r"[a-z0-9]+")


@dataclass
class Event:
    id: str
    kind: str                    # "event" or "military" (a deployment the headlines say is coming)
    category: str
    text: str
    start_utc: str               # ISO UTC or ""
    end_utc: str                 # ISO UTC or ""
    timing_text: str
    direction: str               # for Brent: up / down / unclear
    probability: float           # 0 to 1: chance it happens inside the window
    status: str
    first_seen_utc: str
    last_seen_utc: str
    source_headline: str
    source_published_utc: str
    mentions: int = 1

    def as_row(self) -> dict:
        return {"id": self.id, "kind": self.kind, "category": self.category, "event": self.text,
                "start_utc": self.start_utc, "end_utc": self.end_utc, "timing_text": self.timing_text,
                "direction": self.direction, "probability": self.probability, "status": self.status,
                "first_seen_utc": self.first_seen_utc, "last_seen_utc": self.last_seen_utc,
                "source_headline": self.source_headline, "source_published_utc": self.source_published_utc,
                "mentions": self.mentions}


# ------------------------------------------------------------------ helpers --

def parse_time(value) -> Optional[datetime]:
    """An ISO time as UTC, or None. A date alone is the start of that day. Never raises."""
    text = str(value or "").strip()
    if not text or text.lower() in ("none", "null", "n/a", "unknown", "unscheduled"):
        return None
    try:
        if re.fullmatch(r"\d{5}(\.\d+)?", text):
            # A sheet that turned the time into a date serial (days since 1899-12-30).
            return datetime(1899, 12, 30, tzinfo=timezone.utc) + timedelta(days=float(text))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return datetime.combine(date.fromisoformat(text), dtime(0, 0), tzinfo=timezone.utc)
        return outcomes.parse_utc(text)
    except (ValueError, TypeError):
        return None


def iso(when: Optional[datetime]) -> str:
    """UTC with seconds and +00:00, the same shape as run_utc, which is known to stay plain text when
    the sheet takes it (a bare ...Z could be turned into a date serial)."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00") if when else ""


def tokens(text: str) -> frozenset:
    return frozenset(w for w in _WORD.findall(str(text).lower()) if w not in _STOP and len(w) > 1)


def jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / float(len(a | b)) if a and b else 0.0


def norm_title(text: str) -> str:
    return " ".join(_WORD.findall(str(text).lower()))


def make_id(text: str, first_seen_utc: str) -> str:
    digest = hashlib.sha1(("%s|%s" % (norm_title(text), first_seen_utc)).encode("utf-8")).hexdigest()
    return "E" + digest[:8]


def _clean(text, limit=MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def effective_end(ev: Event) -> Optional[datetime]:
    """When the event can no longer be coming: window end, else start, else first seen plus a week."""
    end, start = parse_time(ev.end_utc), parse_time(ev.start_utc)
    if end or start:
        return end or start
    seen = parse_time(ev.first_seen_utc)
    return seen + timedelta(days=UNDATED_LIFETIME_DAYS) if seen else None


# ------------------------------------------------------------ source match --

def match_headline(quoted: str, headlines: Sequence[dict]) -> Optional[dict]:
    """The input headline the model quoted as its source, or None.

    Exact after normalising, else the best overlap of at least 0.8 of the shorter title's
    words. An event whose source cannot be matched to a headline the model was given is
    dropped, so every logged event can be audited back to a real headline."""
    want = norm_title(quoted)
    if not want:
        return None
    best, best_score = None, 0.0
    wt = frozenset(want.split())
    for h in headlines:
        have = norm_title(h.get("title", ""))
        if have == want:
            return h
        ht = frozenset(have.split())
        if not ht or not wt:
            continue
        score = len(wt & ht) / float(min(len(wt), len(ht)))
        if score > best_score:
            best, best_score = h, score
    return best if best_score >= 0.8 else None


# --------------------------------------------------------------- validation --

def check_item(raw: dict, headlines: Sequence[dict], now: datetime) -> Tuple[Optional[dict], str]:
    """One model item to a clean dict, or (None, reason). Lenient about fluff, strict about
    what the log is for: a real source headline, a sane time, an event that is still ahead."""
    if not isinstance(raw, dict):
        return None, "not_an_object"
    text = _clean(raw.get("event"))
    if len(text) < 6:
        return None, "no_text"
    source = match_headline(raw.get("source_headline", ""), headlines)
    if source is None:
        return None, "source_not_in_headlines"
    start, end = parse_time(raw.get("start_utc")), parse_time(raw.get("end_utc"))
    if start and not end:
        end = start
    if end and not start:
        start = end
    if start and end and end < start:
        start, end = end, start
    if end and end < now:
        return None, "already_past"
    if start and start < now:
        start = now                 # a window that began earlier is still ahead of us from now on
        if end and end < start:
            end = start
    if start and start > now + timedelta(days=MAX_LOOKAHEAD_DAYS):
        return None, "too_far_ahead"
    published = parse_time(source.get("published_utc"))
    if published and published > now:
        return None, "headline_from_the_future"
    category = str(raw.get("category", "other")).strip().lower()
    if category not in CATEGORIES:
        category = "other"
    direction = str(raw.get("direction", "unclear")).strip().lower()
    if direction not in DIRECTIONS:
        direction = "unclear"
    try:
        prob = float(raw.get("probability", 0.5))
    except (TypeError, ValueError):
        prob = 0.5
    prob = round(min(1.0, max(0.0, prob)), 2)
    kind = "military" if category == "military" or str(raw.get("kind", "")).lower() == "military" else "event"
    existing = str(raw.get("existing_id") or "").strip()
    return {"text": text, "category": category, "kind": kind, "start": start, "end": end,
            "timing_text": _clean(raw.get("timing_text"), 80), "direction": direction, "probability": prob,
            "source_headline": _clean(source.get("title"), 200),
            "source_published_utc": iso(published) if published else "",
            "existing_id": existing}, ""


def check_update(raw: dict, now: datetime) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status", "")).strip().lower()
    ident = str(raw.get("id", "")).strip()
    if not ident or status not in ("occurred", "cancelled", "postponed"):
        return None
    return {"id": ident, "status": status, "start": parse_time(raw.get("new_start_utc")),
            "end": parse_time(raw.get("new_end_utc"))}


# -------------------------------------------------------------------- merge --

def _times_compatible(ev: Event, start: Optional[datetime], end: Optional[datetime]) -> bool:
    es, ee = parse_time(ev.start_utc), parse_time(ev.end_utc)
    if not (es and ee) or not (start and end):
        return True
    slack = timedelta(hours=MERGE_TIME_SLACK_HOURS)
    return start <= ee + slack and end >= es - slack


def _span(ev: Event) -> Optional[timedelta]:
    start, end = parse_time(ev.start_utc), parse_time(ev.end_utc)
    return end - start if start and end else None


def find_match(log: Sequence[Event], item: dict) -> Optional[int]:
    """Index of the open event this item is a repeat of, or None."""
    if item["existing_id"]:
        for i, ev in enumerate(log):
            if ev.id == item["existing_id"] and ev.status == OPEN:
                return i
    want = tokens(item["text"])
    best, best_score = None, 0.0
    for i, ev in enumerate(log):
        if ev.status != OPEN or ev.kind != item["kind"]:
            continue
        score = jaccard(want, tokens(ev.text))
        if score >= MERGE_JACCARD and score > best_score and _times_compatible(ev, item["start"], item["end"]):
            best, best_score = i, score
    return best


def merge(log: Sequence[Event], items: Iterable[dict], updates: Iterable[dict], now: datetime
          ) -> Tuple[List[Event], dict]:
    """The log after this run's extraction. Returns (new log, counts). Does not expire."""
    out = list(log)
    counts = {"added": 0, "merged": 0, "updated": 0}
    stamp = iso(now)
    for item in items:
        i = find_match(out, item)
        if i is not None:
            ev = out[i]
            old_span = _span(ev)
            narrower = bool(item["start"] and item["end"]) and (
                old_span is None or (item["end"] - item["start"]) <= old_span)
            out[i] = replace(
                ev, last_seen_utc=stamp, mentions=ev.mentions + 1, probability=item["probability"],
                direction=item["direction"] if item["direction"] != "unclear" else ev.direction,
                start_utc=iso(item["start"]) if narrower and item["start"] else ev.start_utc,
                end_utc=iso(item["end"]) if narrower and item["end"] else ev.end_utc,
                timing_text=item["timing_text"] or ev.timing_text)
            counts["merged"] += 1
            continue
        out.append(Event(
            id=make_id(item["text"], stamp), kind=item["kind"], category=item["category"], text=item["text"],
            start_utc=iso(item["start"]), end_utc=iso(item["end"]), timing_text=item["timing_text"],
            direction=item["direction"], probability=item["probability"], status=OPEN,
            first_seen_utc=stamp, last_seen_utc=stamp, source_headline=item["source_headline"],
            source_published_utc=item["source_published_utc"], mentions=1))
        counts["added"] += 1
    for up in updates:
        for i, ev in enumerate(out):
            if ev.id != up["id"] or ev.status != OPEN:
                continue
            if up["status"] == "postponed":
                if up["start"]:
                    out[i] = replace(ev, start_utc=iso(up["start"]), end_utc=iso(up["end"] or up["start"]),
                                     last_seen_utc=stamp)
                    counts["updated"] += 1
            else:
                out[i] = replace(ev, status=OCCURRED if up["status"] == "occurred" else CANCELLED,
                                 last_seen_utc=stamp)
                counts["updated"] += 1
    return out, counts


def expire(log: Sequence[Event], now: datetime, keep_days: int = 14, stale_hours: float = 0) -> List[Event]:
    """Open events whose time has passed become expired; old closed events are dropped; the
    log is capped. Closed events stay for keep_days so the audit trail and the 'just happened'
    section have something to read."""
    grace = timedelta(hours=EXPIRY_GRACE_HOURS)
    out = []
    for ev in log:
        if ev.status == OPEN:
            end = effective_end(ev)
            if end is not None and end + grace < now:
                ev = replace(ev, status=EXPIRED)
            elif stale_hours:
                seen = parse_time(ev.last_seen_utc)
                if seen is not None and now - seen > timedelta(hours=stale_hours):
                    ev = replace(ev, status=EXPIRED)
        if ev.status != OPEN:
            seen = parse_time(ev.last_seen_utc)
            end = effective_end(ev)
            ref = max([t for t in (seen, end) if t] or [now])
            if now - ref > timedelta(days=keep_days):
                continue
        out.append(ev)
    open_events = [e for e in out if e.status == OPEN]
    if len(open_events) > MAX_OPEN_EVENTS:
        drop = {e.id for e in sorted(open_events, key=lambda e: (e.last_seen_utc, e.mentions))[:len(open_events) - MAX_OPEN_EVENTS]}
        out = [e for e in out if e.id not in drop]
    return out


# ------------------------------------------------------------- persistence --

COLUMNS = ["id", "kind", "category", "event", "start_utc", "end_utc", "timing_text", "direction",
           "probability", "status", "first_seen_utc", "last_seen_utc", "source_headline",
           "source_published_utc", "mentions"]


def from_records(records: Sequence[dict]) -> List[Event]:
    out = []
    for r in records:
        try:
            status = str(r.get("status", "")).strip() or OPEN
            if not str(r.get("id", "")).strip() or status not in STATUSES:
                continue
            out.append(Event(
                id=str(r["id"]).strip(), kind=str(r.get("kind") or "event"), category=str(r.get("category") or "other"),
                text=str(r.get("event", "")), start_utc=str(r.get("start_utc", "")), end_utc=str(r.get("end_utc", "")),
                timing_text=str(r.get("timing_text", "")), direction=str(r.get("direction") or "unclear"),
                probability=float(r.get("probability") or 0.5), status=status,
                first_seen_utc=str(r.get("first_seen_utc", "")), last_seen_utc=str(r.get("last_seen_utc", "")),
                source_headline=str(r.get("source_headline", "")),
                source_published_utc=str(r.get("source_published_utc", "")),
                mentions=int(float(r.get("mentions") or 1))))
        except (TypeError, ValueError):
            continue
    return out


def to_table(log: Sequence[Event]) -> List[list]:
    """Header plus one row per event, oldest first seen first, for a whole tab overwrite."""
    rows = [list(COLUMNS)]
    for ev in sorted(log, key=lambda e: (e.first_seen_utc, e.id)):
        d = ev.as_row()
        rows.append([d[c] for c in COLUMNS])
    return rows


# ----------------------------------------------------------------- calendar --

def _load_recurring(path: Path = RECURRING_FILE) -> List[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for rec in csv.DictReader(io.StringIO("\n".join(l for l in text.splitlines() if not l.startswith("#")))):
        if rec.get("rule") == "weekly" and rec.get("name"):
            out.append(rec)
    return out


def _opec_dates(path: Path = OPEC_FILE) -> List[Tuple[date, str]]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for rec in csv.reader(io.StringIO(text)):
        if rec and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec[0].strip()):
            out.append((date.fromisoformat(rec[0].strip()), rec[1].strip() if len(rec) > 1 else "OPEC+ meeting"))
    return out


def calendar_events(now: datetime, days_ahead: int = 14, days_back: int = 1,
                    recurring: Optional[Sequence[dict]] = None, opec: Optional[Sequence[Tuple[date, str]]] = None
                    ) -> List[Event]:
    """Scheduled items from the static files, as Events with status open. Weekly rules are
    expanded in the rule's own time zone, so daylight saving is handled by the zone."""
    recurring = _load_recurring() if recurring is None else recurring
    opec = _opec_dates() if opec is None else opec
    out: List[Event] = []
    stamp = iso(now)
    for rule in recurring:
        try:
            tz = ZoneInfo(rule.get("tz") or "UTC")
            weekday = int(rule["weekday"])
            hh, mm = [int(x) for x in rule["local_time"].split(":")]
        except (KeyError, ValueError):
            continue
        local_today = now.astimezone(tz).date()
        for offset in range(-days_back, days_ahead + 1):
            day = local_today + timedelta(days=offset)
            if day.weekday() != weekday:
                continue
            when = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz).astimezone(timezone.utc)
            out.append(Event(
                id="C-%s-%s" % (rule["name"][:12].replace(" ", ""), day.isoformat()), kind="event",
                category=rule.get("category") or "inventory", text=rule["name"], start_utc=iso(when),
                end_utc=iso(when), timing_text="weekly, %s %s" % (rule.get("local_time"), rule.get("tz")),
                direction="unclear", probability=1.0, status=OPEN, first_seen_utc=stamp, last_seen_utc=stamp,
                source_headline="static calendar", source_published_utc="", mentions=1))
    today = now.astimezone(timezone.utc).date()
    for day, note in opec:
        if today - timedelta(days=days_back) <= day <= today + timedelta(days=days_ahead):
            out.append(Event(
                id="C-OPEC-%s" % day.isoformat(), kind="event", category="opec", text=note or "OPEC+ meeting",
                start_utc=iso(datetime.combine(day, dtime(0, 0), tzinfo=timezone.utc)),
                end_utc=iso(datetime.combine(day, dtime(23, 59), tzinfo=timezone.utc)),
                timing_text="date from data/opec_meetings.csv", direction="unclear", probability=1.0,
                status=OPEN, first_seen_utc=stamp, last_seen_utc=stamp, source_headline="static calendar",
                source_published_utc="", mentions=1))
    return out


# ---------------------------------------------------------------- rendering --

def _when(ev: Event, now: datetime) -> str:
    start, end = parse_time(ev.start_utc), parse_time(ev.end_utc)
    if not start:
        return "time unknown (%s)" % (ev.timing_text or "no date given")
    delta = (start - now).total_seconds() / 3600.0
    when = start.strftime("%a %d %b %H:%MZ")
    if end and end - start > timedelta(hours=2):
        when += " to " + end.strftime("%a %d %b %H:%MZ")
    if delta >= 0:
        return "in %.1fh, %s" % (delta, when)
    return "started %.1fh ago, %s" % (-delta, when)


def render_upcoming(log: Sequence[Event], now: datetime, hours: int = 72, later_days: int = 14,
                    calendar: Optional[Sequence[Event]] = None, max_later: int = 6,
                    max_near: Optional[int] = None) -> str:
    """The text the anticipation prompt reads: next `hours` hours, then a short 'later' list.
    max_near caps the 72 hour list (the nearest events are kept, scheduled calendar items first);
    None shows everything, as the backtest did."""
    events = [e for e in log if e.status == OPEN]
    events += [c for c in (calendar_events(now) if calendar is None else calendar) if c.status == OPEN]
    near_end = now + timedelta(hours=hours)
    far_end = now + timedelta(days=later_days)
    near, later, undated = [], [], []
    for ev in events:
        start, end = parse_time(ev.start_utc), parse_time(ev.end_utc)
        if not start:
            undated.append(ev)
        elif (end or start) < now - timedelta(hours=2):
            continue
        elif start <= near_end:
            near.append(ev)
        elif start <= far_end:
            later.append(ev)
    near.sort(key=lambda e: parse_time(e.start_utc))
    later.sort(key=lambda e: parse_time(e.start_utc))

    def line(e: Event) -> str:
        tag = e.category + ("" if e.source_headline != "static calendar" else ", scheduled")
        extra = "" if e.id.startswith("C-") else "; p=%.2f; first seen %s" % (e.probability, e.first_seen_utc)
        return "- [%s] %s (%s; Brent if it happens: %s%s)" % (_when(e, now), e.text, tag, e.direction, extra)

    lines = ["Next %d hours:" % hours]
    hidden = 0
    if max_near is not None and len(near) > max_near:
        calendar_first = sorted(near, key=lambda e: (0 if e.id.startswith("C-") else 1, parse_time(e.start_utc)))
        keep = {id(e) for e in calendar_first[:max_near]}
        hidden = len(near) - max_near
        near = [e for e in near if id(e) in keep]
    lines += [line(e) for e in near] or ["- (nothing logged)"]
    if hidden:
        lines.append("(%d more events in this window not shown)" % hidden)
    if undated:
        lines.append("Expected but with no date given:")
        lines += [line(e) for e in sorted(undated, key=lambda e: e.first_seen_utc)[-5:]]
    if later:
        lines.append("Later, inside %d days (nearest first):" % later_days)
        lines += [line(e) for e in later[:max_later]]
    return "\n".join(lines)


def render_recent(log: Sequence[Event], now: datetime, hours: int = 24) -> str:
    """Events that just happened or fell away, so a catalyst that has already passed is not
    mistaken for one still to come (and a move it caused can be judged as priced)."""
    lines = []
    for ev in sorted(log, key=lambda e: e.last_seen_utc):
        if ev.status == OPEN:
            continue
        seen = parse_time(ev.last_seen_utc)
        # An event reported as happened or cancelled is dated by the report; one that simply
        # expired is dated by the end of its window.
        ref = seen if ev.status in (OCCURRED, CANCELLED) else (effective_end(ev) or seen)
        if ref is None or not (now - timedelta(hours=hours) <= ref <= now):
            continue
        lines.append("- %s: %s (expected %s; Brent if it happened: %s)" % (ev.status, ev.text, ev.timing_text or ev.start_utc, ev.direction))
    return "\n".join(lines[-8:]) if lines else "- (none in the last %d hours)" % hours


def render_open_for_extraction(log: Sequence[Event], now: datetime, limit: int = 50) -> str:
    """The open events with their ids, for the extraction call to reuse or update."""
    open_events = sorted((e for e in log if e.status == OPEN),
                         key=lambda e: parse_time(e.start_utc) or (now + timedelta(days=30)))[:limit]
    if not open_events:
        return "(the log is empty)"
    return "\n".join("- id=%s | %s | %s | window %s to %s" % (e.id, e.category, e.text, e.start_utc or "?", e.end_utc or "?")
                     for e in open_events)
