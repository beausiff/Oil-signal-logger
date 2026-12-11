"""Bot 17 "Anticipation": try to get ahead of the price instead of reacting to it.

Two extra model calls a run, both strictly fail soft:

  1. extraction: the new headlines are read into the log of coming events (src/events.py),
  2. forecast: the anticipation prompt reads the new headlines, the next 72 hours of the log,
     a seven day trend (src/trend.py), the US carrier positions (src/military.py) and the
     recent price path, and forecasts Brent over the next 24 hours, naming the driving event.

The prompts are prompts/anticipation_extract_system.md and prompts/anticipation_system.md.
Prompt A and prompt B (scorer.py) are never touched. Nothing here is read by Bot 1, by the
other bots, by the rules or by the OANDA mirror. Bot 17 is paper only.

The same `run_step` runs live (below) and in the backtest (scripts/backtest_bot17.py); only
the model call, the clock and the stores are injected.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from . import config, events, military, outcomes, scorer, trend
from .events import Event

ROOT = Path(__file__).resolve().parent.parent
EXTRACT_PROMPT_PATH = ROOT / "prompts" / "anticipation_extract_system.md"
FORECAST_PROMPT_PATH = ROOT / "prompts" / "anticipation_system.md"
VERSION = "b17v1"

VALID_CONFIDENCE = {"low", "medium", "high"}
VALID_DIRECTION = {"escalation", "de_escalation", "neutral"}
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

BLANK = {"score_b17": "", "confidence_b17": "", "direction_b17": "", "horizon_b17": "",
         "driver_event_b17": "", "expected_timing_b17": "", "reasoning_b17": "",
         "scorer_b17_version": "", "b17_notes": ""}


def load_extract_prompt() -> str:
    return EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")


def load_forecast_prompt() -> str:
    return FORECAST_PROMPT_PATH.read_text(encoding="utf-8")


def prompt_label() -> str:
    """Version plus the first 12 characters of the SHA 256 of both prompts, as logged in scorer_b17_version."""
    both = load_extract_prompt() + "\n\x00\n" + load_forecast_prompt()
    return "%s:%s" % (VERSION, hashlib.sha256(both.encode("utf-8")).hexdigest()[:12])


# ------------------------------------------------------------------ parsing --

@dataclass
class Forecast:
    score: int
    confidence: str
    direction: str
    horizon_hours: int
    driver_event: str
    expected_timing: str          # ISO UTC (minutes) or ""
    key_headlines: List[str] = field(default_factory=list)
    new_information: bool = False
    reasoning: str = ""


def _json_object(text: str) -> dict:
    match = _JSON_BLOCK.search(text or "")
    if not match:
        raise ValueError("no JSON object in response")
    payload = json.loads(match.group(0))
    if not isinstance(payload, dict):
        raise ValueError("response is not a JSON object")
    return payload


def parse_forecast(text: str) -> Forecast:
    """Raise ValueError on anything that is not the contract."""
    payload = _json_object(text)
    raw = payload.get("score")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("score must be an integer")
    if not -10 <= raw <= 10:
        raise ValueError("score out of range")
    if payload.get("confidence") not in VALID_CONFIDENCE:
        raise ValueError("bad confidence: %r" % (payload.get("confidence"),))
    if payload.get("direction") not in VALID_DIRECTION:
        raise ValueError("bad direction: %r" % (payload.get("direction"),))
    horizon = payload.get("horizon_hours")
    if isinstance(horizon, bool) or not isinstance(horizon, int) or not 1 <= horizon <= 72:
        raise ValueError("horizon_hours must be an integer 1 to 72")
    keys = payload.get("key_headlines", [])
    if not isinstance(keys, list):
        raise ValueError("key_headlines must be a list")
    new_info = payload.get("new_information")
    if not isinstance(new_info, bool):
        raise ValueError("new_information must be a boolean")
    driver = re.sub(r"\s+", " ", str(payload.get("driver_event", "") or "")).strip()[:200]
    timing = events.parse_time(payload.get("expected_timing"))
    return Forecast(score=raw, confidence=payload["confidence"], direction=payload["direction"],
                    horizon_hours=horizon, driver_event=driver or "none",
                    expected_timing=events.iso(timing) if timing else "",
                    key_headlines=[str(x) for x in keys][:3], new_information=new_info,
                    reasoning=str(payload.get("reasoning", "")).strip()[:400])


def parse_extraction(text: str) -> Tuple[list, list]:
    """(raw event items, raw update items). Items are checked one by one later; a bad item does
    not spoil the others, but a response that is not the contract at all is invalid."""
    payload = _json_object(text)
    items, updates = payload.get("events"), payload.get("updates", [])
    if not isinstance(items, list):
        raise ValueError("events must be a list")
    if updates is None:
        updates = []
    if not isinstance(updates, list):
        raise ValueError("updates must be a list")
    return items, updates


# -------------------------------------------------------------- model calls --

def make_client(timeout: Optional[float] = None):
    """An Anthropic client with a short timeout and one retry, so a slow API cannot hold the hourly run."""
    import anthropic
    import os
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
    return anthropic.Anthropic(api_key=key, default_headers={"anthropic-workspace-id": workspace} if workspace else None,
                               timeout=timeout or config.BOT17_CLIENT_TIMEOUT_SECONDS, max_retries=1)


def call_json(client, system: str, user: str, parse: Callable) -> Tuple[object, scorer.Usage, str]:
    """(parsed or None, usage, raw text). Same retry rule as the scorers: one retry on invalid
    output or an API error, then None."""
    usage = scorer.Usage()
    messages = [{"role": "user", "content": user}]
    text = ""
    for attempt in (1, 2):
        usage.attempts = attempt
        started = time.monotonic()
        try:
            response = client.messages.create(
                model=config.ANTHROPIC_MODEL, max_tokens=config.BOT17_MAX_TOKENS,
                output_config={"effort": config.ANTHROPIC_EFFORT}, system=system, messages=messages)
        except Exception as exc:  # noqa: BLE001 - auth, rate limit, overload, network
            usage.latency_ms += int((time.monotonic() - started) * 1000)
            usage.error = "api_error:%s:%s" % (type(exc).__name__, str(exc).replace("\n", " ")[:120])
            if attempt == 2:
                return None, usage, text
            continue
        usage.latency_ms += int((time.monotonic() - started) * 1000)
        usage.input_tokens += getattr(response.usage, "input_tokens", 0) or 0
        usage.output_tokens += getattr(response.usage, "output_tokens", 0) or 0
        text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        try:
            return parse(text), usage, text
        except (ValueError, json.JSONDecodeError) as exc:
            usage.error = "invalid_json"
            if attempt == 2:
                break
            messages = [{"role": "user", "content": user},
                        {"role": "assistant", "content": text or "(empty)"},
                        {"role": "user", "content": "That was invalid (%s). Return the JSON object only, "
                                                    "no prose, no code fences." % exc}]
    return None, usage, text


# ---------------------------------------------------------------- messages --

def _weekday(now: datetime) -> str:
    return now.strftime("%A")


def render_headlines(headlines: Sequence[dict], window_minutes: Optional[int] = None) -> str:
    lines = []
    if window_minutes:
        lines.append("(headlines published in the %d minutes since the previous run)" % window_minutes)
    if not headlines:
        lines.append("(none in this window)")
    for h in headlines:
        lines.append("- [%s | %s] %s" % (h.get("published_utc", ""), h.get("source", ""), h.get("title", "")))
    return "\n".join(lines)


def build_extraction_message(now: datetime, headlines: Sequence[dict], log: Sequence[Event],
                             window_minutes: Optional[int] = None) -> str:
    return "\n".join([
        "<now_utc>%s (%s)</now_utc>" % (events.iso(now), _weekday(now)),
        "<new_headlines>", render_headlines(headlines, window_minutes), "</new_headlines>",
        "<open_events_in_the_log>", events.render_open_for_extraction(log, now, config.BOT17_OPEN_EVENTS_FOR_EXTRACTION),
        "</open_events_in_the_log>",
        "", "Return the JSON object only."])


def build_forecast_message(now: datetime, headlines: Sequence[dict], log: Sequence[Event], trend_text: str,
                           military_text: str, price_text: str, last_forecasts: Sequence[dict],
                           window_minutes: Optional[int] = None) -> str:
    last = []
    for f in last_forecasts[-4:]:
        last.append("- %s score=%s driver=%s timing=%s" % (f.get("run_utc", ""), f.get("score_b17", ""),
                                                           f.get("driver_event_b17", ""), f.get("expected_timing_b17", "")))
    return "\n".join([
        "<now_utc>%s (%s)</now_utc>" % (events.iso(now), _weekday(now)),
        "<new_headlines>", render_headlines(headlines, window_minutes), "</new_headlines>",
        "<event_log>", events.render_upcoming(log, now, max_near=config.BOT17_NEAR_EVENTS_MAX), "Just happened or fell away (last 24 hours):",
        events.render_recent(log, now), "</event_log>",
        "<seven_day_trend>", trend_text, "</seven_day_trend>",
        "<military_positioning>", military_text, "</military_positioning>",
        "<price_path>", price_text, "</price_path>",
        "<your_last_forecasts>", "\n".join(last) if last else "(none yet)", "</your_last_forecasts>",
        "", "Return the JSON object only."])


# ------------------------------------------------------------------- a step --

Ask = Callable[[str, str, str, Callable], Tuple[object, scorer.Usage, str]]


@dataclass
class StepResult:
    log: List[Event]
    forecast: Optional[Forecast]
    counts: dict
    usages: dict
    notes: List[str]
    raw: dict = field(default_factory=dict)
    messages: dict = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        return round(sum(u.cost_usd for u in self.usages.values()), 6)


def extract_step(now: datetime, fresh: Sequence[dict], log: Sequence[Event], ask: Ask,
                 window_minutes: Optional[int] = None):
    """Step 1: expire, read this hour's headlines into the log. Returns
    (log after, counts, notes, usages, raw, messages). A failed extraction leaves the log as it was."""
    notes: List[str] = []
    usages: dict = {}
    raw: dict = {}
    messages: dict = {}
    counts = {"added": 0, "merged": 0, "updated": 0, "dropped": 0}
    current = events.expire(list(log), now, stale_hours=config.BOT17_STALE_HOURS)
    if fresh:
        msg = build_extraction_message(now, fresh, current, window_minutes)
        messages["extract"] = msg
        parsed, usage, text = ask("extract", load_extract_prompt(), msg, parse_extraction)
        usages["extract"], raw["extract"] = usage, text
        if parsed is None:
            notes.append("extract_failed:%s" % (usage.error or "unknown"))
        else:
            items, updates = [], []
            for it in parsed[0]:
                clean, why = events.check_item(it, fresh, now)
                if clean is None:
                    counts["dropped"] += 1
                else:
                    items.append(clean)
            for up in parsed[1]:
                clean_up = events.check_update(up, now)
                if clean_up:
                    updates.append(clean_up)
            current, merged = events.merge(current, items, updates, now)
            counts.update(merged)
            current = events.expire(current, now, stale_hours=config.BOT17_STALE_HOURS)
    return current, counts, notes, usages, raw, messages


def forecast_step(now: datetime, fresh: Sequence[dict], current: Sequence[Event], rows: Sequence[dict],
                  military_text: str, price_now: Optional[float], last_forecasts: Sequence[dict], ask: Ask,
                  window_minutes: Optional[int] = None, forecast_always: bool = False):
    """Step 2: the forecast, from the log as it stands after step 1. Returns
    (forecast or None, usages, notes, raw, messages)."""
    notes: List[str] = []
    open_near = [e for e in current if e.status == events.OPEN and events.parse_time(e.start_utc)
                 and events.parse_time(e.start_utc) <= now + timedelta(hours=72)]
    if not (fresh or open_near or forecast_always):
        notes.append("no_news_no_events")
        return None, {}, notes, {}, {}
    trend_text = trend.summarise(rows, now)
    price_text = trend.price_path(rows, now, price_now)
    fmsg = build_forecast_message(now, fresh, current, trend_text, military_text, price_text, last_forecasts, window_minutes)
    parsed, usage, text = ask("forecast", load_forecast_prompt(), fmsg, parse_forecast)
    if parsed is None:
        notes.append("forecast_failed:%s" % (usage.error or "unknown"))
    return parsed, {"forecast": usage}, notes, {"forecast": text}, {"forecast": fmsg}


def run_step(now: datetime, fresh: Sequence[dict], log: Sequence[Event], rows: Sequence[dict],
             military_text: str, price_now: Optional[float], last_forecasts: Sequence[dict], ask: Ask,
             window_minutes: Optional[int] = None, forecast_always: bool = False) -> StepResult:
    """Extraction, merge, expiry, forecast. `rows` are logged signal rows (roll adjusted) from
    before `now`; `ask(kind, system, user, parse)` makes or replays one model call.

    The log passed back is the log AFTER this run's extraction, expired. A failed extraction
    leaves the log as it was (plus expiry); a failed forecast leaves forecast None."""
    current, counts, notes, usages, raw, messages = extract_step(now, fresh, log, ask, window_minutes)
    forecast, f_usages, f_notes, f_raw, f_messages = forecast_step(
        now, fresh, current, rows, military_text, price_now, last_forecasts, ask, window_minutes, forecast_always)
    usages.update(f_usages)
    raw.update(f_raw)
    messages.update(f_messages)
    return StepResult(current, forecast, counts, usages, notes + f_notes, raw, messages)


def forecast_columns(result: StepResult, mil_source: str) -> dict:
    """The signals columns for this run."""
    notes = list(result.notes)
    notes.append("events_open=%d added=%d merged=%d dropped=%d" % (
        sum(1 for e in result.log if e.status == events.OPEN), result.counts["added"], result.counts["merged"],
        result.counts["dropped"]))
    notes.append("military=%s" % mil_source)
    for kind, u in result.usages.items():
        notes.append("%s_in=%d %s_out=%d" % (kind, u.input_tokens, kind, u.output_tokens))
    notes.append("cost_usd=%.4f" % result.cost_usd)
    cols = dict(BLANK)
    cols["b17_notes"] = "; ".join(notes)[:900]
    f = result.forecast
    if f is not None:
        cols.update({"score_b17": f.score, "confidence_b17": f.confidence, "direction_b17": f.direction,
                     "horizon_b17": f.horizon_hours, "driver_event_b17": f.driver_event,
                     "expected_timing_b17": f.expected_timing, "reasoning_b17": f.reasoning,
                     "scorer_b17_version": prompt_label()})
    return cols


# ---------------------------------------------------------------- live ------

def _last_forecasts(rows: Sequence[dict], count: int = 4) -> List[dict]:
    out = [r for r in rows if str(r.get("score_b17", "")).strip() != ""]
    return out[-count:]


def carry_forward(rows: Sequence[dict]) -> dict:
    """No news and nothing coming: reuse the last forecast, marked as carried."""
    for row in reversed(rows):
        if str(row.get("score_b17", "")).strip() != "":
            cols = dict(BLANK)
            cols.update({"score_b17": int(float(row["score_b17"])), "confidence_b17": row.get("confidence_b17") or "low",
                         "direction_b17": row.get("direction_b17") or "neutral",
                         "horizon_b17": row.get("horizon_b17") or "", "driver_event_b17": row.get("driver_event_b17") or "",
                         "expected_timing_b17": row.get("expected_timing_b17") or "",
                         "reasoning_b17": "carried from %s" % row.get("run_utc", "previous run"),
                         "scorer_b17_version": row.get("scorer_b17_version") or "",
                         "b17_notes": "carried"})
            return cols
    return dict(BLANK)


def load_military_live(client, now: datetime, dry_run: bool, get: Optional[Callable] = None) -> Tuple[Optional[dict], str, str]:
    """(state, published_utc, source note). Reads the last stored weekly state from the military
    tab, fetches again when it is older than REFETCH_HOURS, and stores a new page when one has
    appeared. ONE request at most per run. Any failure falls back to the stored state, or to
    nothing, and the source note says which."""
    from .sheets import BOT17_MILITARY
    stored = None
    state = published = None
    try:
        records = client.records(BOT17_MILITARY)
        if records:
            stored = records[-1]
        for rec in reversed(records):
            if str(rec.get("state_json", "")).strip():
                try:
                    state, published = json.loads(rec["state_json"]), str(rec.get("published_utc", ""))
                except ValueError:
                    state = None
                break
    except Exception:  # noqa: BLE001 - the tab may not exist yet
        stored = None
    fetched = outcomes.parse_utc(str(stored.get("fetched_utc", ""))) if stored else None
    if fetched is not None and now - fetched < timedelta(hours=config_refetch_hours()):
        return state, published or "", ("usni_stored:%s" % (published or "")[:10]) if state else "usni_none"
    try:
        import requests
        pages = military.fetch_pages(get or requests.get, now - timedelta(days=21), per_page=4)
        if not pages:
            raise RuntimeError("usni_no_tracker_posts")
        newest = pages[-1]
        prev_state = None
        if len(pages) > 1:
            prev_state = military.state_for_page(pages[-2])
        elif state:
            prev_state = state
        new_state = military.state_for_page(newest, prev_state)
        if not new_state["carriers"]:
            raise RuntimeError("usni_parse_found_no_carriers")
        if not published or newest.published_utc > published:
            row = {"fetched_utc": events.iso(now), "published_utc": newest.published_utc, "page_url": newest.url,
                   "source": "usni_wp_json", "state_json": military.dumps(new_state)}
            if not dry_run:
                client.append(BOT17_MILITARY, [row])
            state, published = new_state, newest.published_utc
        elif stored and not dry_run:
            # Nothing new this week: note the check so the next hours do not fetch again.
            client.append(BOT17_MILITARY, [{"fetched_utc": events.iso(now), "published_utc": published,
                                            "page_url": stored.get("page_url", ""), "source": "usni_unchanged",
                                            "state_json": ""}])
        return state, published or "", "usni:%s" % (published or "")[:10]
    except Exception as exc:  # noqa: BLE001 - USNI unreachable or unparseable: say so, use what is stored
        why = "%s:%s" % (type(exc).__name__, str(exc)[:60].replace(";", ","))
        return state, published or "", ("usni_failed(%s),stored:%s" % (why, (published or "")[:10])) if state else "usni_failed(%s),headlines_only" % why


def config_refetch_hours() -> int:
    return military.REFETCH_HOURS


def live_fields(client, now_utc: datetime, fresh: Sequence, all_signals: Sequence[dict], price: Optional[float],
                window: int, dry_run: bool, started: Optional[float] = None, ask_client=None,
                get: Optional[Callable] = None) -> dict:
    """The Bot 17 columns for this run. NEVER raises, never touches anything but its own tabs
    and columns: a failure of any kind returns blank columns with a short reason in b17_notes."""
    try:
        if not config.BOT17_ENABLED:
            return dict(BLANK)
        from . import rolls
        from .sheets import BOT17_EVENTS
        started = started if started is not None else time.monotonic()
        rows = list(all_signals)
        try:
            rows = rolls.adjust_rows(rows)
        except Exception:  # noqa: BLE001
            pass
        try:
            log = events.from_records(client.records(BOT17_EVENTS))
        except Exception:  # noqa: BLE001 - tab not there yet on the first run
            log = []
        if not dry_run:
            # Both tabs are created (header and size) on first use. Fail soft, like the main tabs.
            from .sheets import BOT17_MILITARY
            for tab in (BOT17_EVENTS, BOT17_MILITARY):
                ensure = getattr(client, "ensure_columns", None)
                if ensure is not None:
                    try:
                        ensure(tab)
                    except Exception as exc:  # noqa: BLE001
                        print("bot17 tab check skipped for %s: %s" % (tab, type(exc).__name__))
        mil_state, mil_pub, mil_source = load_military_live(client, now_utc, dry_run, get)
        mil_text = military.render(mil_state, now_utc, mil_pub, "" if mil_state else mil_source)
        mclient = ask_client if ask_client is not None else make_client()

        def ask(kind, system, user, parse):
            if time.monotonic() - started > config.BOT17_BUDGET_SECONDS:
                u = scorer.Usage(error="budget_exhausted")
                return None, u, ""
            return call_json(mclient, system, user, parse)

        headlines = [h.as_dict() if hasattr(h, "as_dict") else dict(h) for h in fresh]
        result = run_step(now_utc, headlines, log, rows, mil_text, price, _last_forecasts(rows), ask,
                          window_minutes=window)
        if result.forecast is None and not result.usages and "no_news_no_events" in result.notes:
            cols = carry_forward(rows)
            cols["b17_notes"] = "carried; " + "; ".join(result.notes)
            persist_log(client, result.log, log, dry_run)
            return cols
        persist_log(client, result.log, log, dry_run)
        return forecast_columns(result, mil_source)
    except Exception as exc:  # noqa: BLE001 - never fail the run over Bot 17
        cols = dict(BLANK)
        cols["b17_notes"] = ("failed:%s:%s" % (type(exc).__name__, str(exc)[:100])).replace("\n", " ")
        return cols


def persist_log(client, new_log: Sequence[Event], old_log: Sequence[Event], dry_run: bool) -> None:
    """Rewrite the events tab only when the log changed. Fail soft."""
    try:
        if events.to_table(new_log) == events.to_table(old_log):
            return
        client.write_table("bot17_events", events.to_table(new_log))
    except Exception as exc:  # noqa: BLE001
        print("bot17 events not saved: %s" % type(exc).__name__)
