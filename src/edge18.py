"""Bot 18 "Edge": Bot 17's anticipation plus leading indicators and a contrarian rule.

Two model calls a run, both strictly fail soft (the same shape as Bot 17, src/anticipation.py):

  1. extraction (prompts/edge_extract_system.md): the new headlines are read into Bot 18's OWN log of
     coming events (tab bot18_events). Stricter than Bot 17's: only a concrete dated or scheduled
     catalyst counts, a generic threat is not an event (undated items and week long windows are
     dropped in code as well).
  2. forecast (prompts/edge_system.md): the new headlines, the events, prediction market odds by
     oil theme with their 4h and 24h changes and the biggest individual movers (src.signals.predmarkets
     data), OVX, the room to run versus already priced measure (src.signals.surprise), the point in
     time self grading track record (src.signals.selfgrade), the seven day trend, the carrier
     positions and the price path. Optional short context block (aviation, airspace, shipping, fast
     feeds) only when fresh; it has no history and is never tested.

No lookahead: every input is read through a "known at" time. A prediction market point is known when it
was logged (live) or, in the backtest, when its hourly bar ended (Kalshi) or one hour after its
timestamp (Polymarket, the bucket convention is not documented); an OVX point when its bar ended or
the day after its FRED date at 14:00 UTC; a graded forecast 24 hours after it was made.

Prompts A and B, Bot 17's prompts and every existing bot are untouched. Bot 18 is paper only and is
never mirrored to OANDA. The trading rules are scripts/bot18.py.
"""

from __future__ import annotations

import bisect
import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import anticipation, config, events, military, scorer, trend
from .events import Event
from .signals import common, predmarkets, selfgrade, surprise
from .signals.brent import BrentSeries

ROOT = Path(__file__).resolve().parent.parent
EXTRACT_PROMPT_PATH = ROOT / "prompts" / "edge_extract_system.md"
FORECAST_PROMPT_PATH = ROOT / "prompts" / "edge_system.md"
VERSION = "b18v1"

BLANK = {"score_b18": "", "confidence_b18": "", "direction_b18": "", "horizon_b18": "",
         "driver_event_b18": "", "expected_timing_b18": "", "reasoning_b18": "",
         "scorer_b18_version": "", "b18_notes": ""}

# Oil relevant prediction market themes (src.signals.predmarkets.THEMES), with how a rise in the odds usually
# reads for Brent. oil_price markets are left out on purpose: they are derived from the price itself.
PM_THEMES: Dict[str, Tuple[str, str]] = {
    "iran_war_end": ("Iran war ending, ceasefires, deals", "rising odds usually mean lower Brent"),
    "hormuz": ("Hormuz reopening or agreements", "rising odds of reopening or agreement usually mean lower Brent"),
    "us_strikes_iran": ("US or Israeli strikes on Iran, invasion", "rising odds usually mean higher Brent"),
    "israel_leadership": ("Israeli leadership change, elections", "direction unclear"),
    "iran_regime": ("Iranian regime and leadership", "direction unclear"),
    "war_powers": ("US war powers and Congress on Iran", "a vote limiting force usually means lower Brent"),
    "opec": ("OPEC decisions and membership", "direction unclear"),
}
PM_EXCLUDE = re.compile(r"day with the most transit calls", re.I)     # a ladder of days, not odds that mean anything
PM_MAX_AGE_HOURS = 6.0           # the last point of a market may be at most this old
PM_CHANGE_TOLERANCE_HOURS = 6.0  # the comparison point may be this far before its target time
PM_MIN_VOLUME = 20000.0          # dust markets move on one trade (volume as listed in data/edge/markets.csv today)
PM_POLY_HISTORY_LAG_HOURS = 1.0  # backtest only: a Polymarket history point is treated as known one hour after its stamp
PM_MOVERS = 4
OVX_KNOWN_LAG_HOURS = 38.0       # a FRED value dated D is usable from D+1 14:00 UTC (src.signals.internals)


def load_extract_prompt() -> str:
    return EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")


def load_forecast_prompt() -> str:
    return FORECAST_PROMPT_PATH.read_text(encoding="utf-8")


def prompt_label() -> str:
    both = load_extract_prompt() + "\n\x00\n" + load_forecast_prompt()
    return "%s:%s" % (VERSION, hashlib.sha256(both.encode("utf-8")).hexdigest()[:12])


# ------------------------------------------------------ prediction markets --

@dataclass
class PMStore:
    """series: market key ("poly:ID" or "kalshi:TICKER") -> [(known_at, probability)] sorted;
    meta: market key -> {theme, question, volume, end}."""
    series: Dict[str, List[Tuple[datetime, float]]] = field(default_factory=dict)
    meta: Dict[str, dict] = field(default_factory=dict)

    def add(self, key: str, when: datetime, prob: float) -> None:
        self.series.setdefault(key, []).append((when, prob))

    def finish(self) -> "PMStore":
        for key in self.series:
            self.series[key].sort()
        self._times = {key: [t for t, _ in pts] for key, pts in self.series.items()}
        return self

    def at_or_before(self, key: str, when: datetime) -> Optional[Tuple[datetime, float]]:
        times = getattr(self, "_times", None)
        if times is None or key not in times:
            self.finish()
            times = self._times
        i = bisect.bisect_right(times[key], when)
        return self.series[key][i - 1] if i else None


def _markets_meta(path: Optional[Path] = None) -> Dict[str, dict]:
    meta: Dict[str, dict] = {}
    for m in predmarkets.load_tracked(path or predmarkets.MARKETS_PATH):
        key = ("poly:" if m["src"] == "polymarket" else "kalshi:") + str(m["id"])
        meta[key] = {"theme": m.get("theme", ""), "question": m.get("question", ""), "volume": m.get("volume") or 0.0,
                     "end": common.parse_utc(m.get("end"))}
    return meta


def load_pm_history(hist_dir: Optional[Path] = None, markets_path: Optional[Path] = None,
                    poly_lag_hours: float = PM_POLY_HISTORY_LAG_HOURS) -> PMStore:
    """The banked month's hourly history (data/edge/history) as a store. Hindsight caveat: the tracked list was
    built on 2026-12-11, so WHICH markets are in it is not point in time; the values are."""
    hist = Path(hist_dir) if hist_dir else common.EDGE_DIR / "history"
    store = PMStore(meta=_markets_meta(markets_path))
    for fname, prefix, lag in (("polymarket_hourly.csv", "poly:", poly_lag_hours), ("kalshi_hourly.csv", "kalshi:", 0.0)):
        for r in common.read_csv(hist / fname):
            t, p = common.parse_utc(r.get("ts_utc")), common.to_float(r.get("prob"))
            if t is not None and p is not None:
                store.add(prefix + str(r["market_id"]), t + timedelta(hours=lag), p)
    return store.finish()


def load_pm_live(now: datetime, log: Optional[List[dict]] = None, markets_path: Optional[Path] = None,
                 root: Optional[Path] = None) -> PMStore:
    """The live collector's rows (data/edge/live_YYYY-MM.csv) with a log time at or before `now`."""
    log = common.read_log(now, 1, root) if log is None else log
    store = PMStore(meta=_markets_meta(markets_path))
    for r in log:
        key = r.get("key", "")
        if not key.startswith("pm:"):
            continue
        p = common.to_float(r.get("value"))
        if p is not None:
            store.add(key[3:], r["_t"], p)
    return store.finish()


def pm_points(store: PMStore, now: datetime) -> List[dict]:
    """One dict per live oil relevant market at `now`: level and the 4h and 24h change in probability (0 to 1)."""
    out = []
    for key in store.series:
        meta = store.meta.get(key)
        if not meta or meta["theme"] not in PM_THEMES or PM_EXCLUDE.search(meta.get("question", "")):
            continue
        if meta["end"] is not None and meta["end"] <= now:
            continue
        last = store.at_or_before(key, now)
        if last is None or (now - last[0]) > timedelta(hours=PM_MAX_AGE_HOURS):
            continue
        rec = {"key": key, "theme": meta["theme"], "question": meta["question"], "volume": meta["volume"],
               "level": last[1], "as_of": last[0], "d4h": None, "d24h": None}
        for name, hours in (("d4h", 4), ("d24h", 24)):
            target = now - timedelta(hours=hours)
            prev = store.at_or_before(key, target)
            if prev is not None and (target - prev[0]) <= timedelta(hours=PM_CHANGE_TOLERANCE_HOURS):
                rec[name] = last[1] - prev[1]
        out.append(rec)
    return out


def _mean(xs: Sequence[float]) -> Optional[float]:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _pp(v: Optional[float]) -> str:
    return "n/a" if v is None else "%+.1f" % (v * 100.0)


def render_pm(points: Sequence[dict], enabled: bool = True) -> Tuple[str, dict]:
    """(text, trace). The trace carries the newest as-of time used, for the no lookahead audit."""
    if not enabled:
        return "(not provided this hour)", {"pm_n": 0, "pm_max_asof": ""}
    if not points:
        return "(no fresh prediction market data this hour)", {"pm_n": 0, "pm_max_asof": ""}
    lines = ["Probability of Yes in percent; change in percentage points over 4h and 24h; mean over the live markets of each theme:"]
    for theme, (label, hint) in PM_THEMES.items():
        ps = [p for p in points if p["theme"] == theme]
        if not ps:
            continue
        lines.append("- %s (%s): average level %.0f%%, 4h %s, 24h %s (%d market%s)" % (
            label, hint, 100.0 * _mean([p["level"] for p in ps]), _pp(_mean([p["d4h"] for p in ps])),
            _pp(_mean([p["d24h"] for p in ps])), len(ps), "" if len(ps) == 1 else "s"))
    movers = [p for p in points if p["volume"] >= PM_MIN_VOLUME and (p["d4h"] is not None or p["d24h"] is not None)]
    movers.sort(key=lambda p: -max(abs(p["d4h"] or 0.0), 0.5 * abs(p["d24h"] or 0.0)))
    movers = [p for p in movers if max(abs(p["d4h"] or 0.0), 0.5 * abs(p["d24h"] or 0.0)) >= 0.02][:PM_MOVERS]
    if movers:
        lines.append("Biggest movers:")
        for p in movers:
            lines.append('- "%s" now %.0f%% (4h %s, 24h %s) [%s]' % (
                re.sub(r"\s+", " ", p["question"])[:90], 100.0 * p["level"], _pp(p["d4h"]), _pp(p["d24h"]), p["theme"]))
    else:
        lines.append("No individual market moved by 2 points or more.")
    return "\n".join(lines), {"pm_n": len(points), "pm_max_asof": events.iso(max(p["as_of"] for p in points))}


# --------------------------------------------------------------------- OVX --

@dataclass
class OvxSeries:
    pts: List[Tuple[datetime, datetime, float]] = field(default_factory=list)    # (known_at, as_of, value)

    def finish(self) -> "OvxSeries":
        self.pts.sort(key=lambda p: (p[1], p[0]))
        return self


def load_ovx_history(hist_dir: Optional[Path] = None) -> OvxSeries:
    hist = Path(hist_dir) if hist_dir else common.EDGE_DIR / "history"
    s = OvxSeries()
    for r in common.read_csv(hist / "yahoo_hourly.csv"):
        if r.get("symbol") != "^OVX":
            continue
        t, v = common.parse_utc(r.get("bar_start_utc")), common.to_float(r.get("close"))
        if t is not None and v is not None:
            end = t + timedelta(hours=1)           # a bar is known when it ends
            s.pts.append((end, end, v))
    for r in common.read_csv(hist / "fred_daily.csv"):
        if r.get("series") != "OVXCLS":
            continue
        t, v = common.parse_utc(r.get("date")), common.to_float(r.get("value"))
        if t is not None and v is not None:
            s.pts.append((t + timedelta(hours=OVX_KNOWN_LAG_HOURS), t, v))
    return s.finish()


def load_ovx_live(now: datetime, log: Optional[List[dict]] = None, root: Optional[Path] = None) -> OvxSeries:
    log = common.read_log(now, 1, root) if log is None else log
    first_seen: Dict[Tuple[str, str], Tuple[datetime, datetime, float]] = {}
    for r in log:
        if r.get("key") not in ("yf:ovx_intraday", "fred:OVXCLS"):
            continue
        as_of, v = common.parse_utc(r.get("as_of_utc")), common.to_float(r.get("value"))
        if as_of is None or v is None:
            continue
        first_seen.setdefault((r["key"], r["as_of_utc"]), (r["_t"], as_of, v))
    return OvxSeries(list(first_seen.values())).finish()


def render_ovx(series: OvxSeries, now: datetime) -> Tuple[str, dict]:
    known = [p for p in series.pts if p[0] <= now]
    if not known:
        return "(OVX unavailable this hour)", {"ovx_asof": ""}
    known_at, as_of, level = known[-1]
    age_h = (now - as_of).total_seconds() / 3600.0
    if age_h > 96:
        return "(OVX unavailable this hour)", {"ovx_asof": ""}
    ref = None
    target = as_of - timedelta(hours=24)
    for p in known:
        if p[1] <= target and (target - p[1]) <= timedelta(hours=72):
            ref = p
    text = "OVX %.1f, as of %s UTC (%.0fh old)" % (level, as_of.strftime("%d %b %H:%M"), max(age_h, 0.0))
    if ref is not None:
        gap_h = (as_of - ref[1]).total_seconds() / 3600.0
        text += "; change %+.1f (%+.1f%%) over the last %.0fh" % (level - ref[2], (level / ref[2] - 1.0) * 100.0 if ref[2] else 0.0, gap_h)
    else:
        text += "; change not available"
    return text + ". (Daily values lag a day; intraday bars exist in US hours only.)", {"ovx_asof": events.iso(as_of)}


# ---------------------------------------------- room to run, track record --

def _fmt(v: Optional[float], spec: str = "%+.1f") -> str:
    return "n/a" if v is None else spec % v


def render_priced(rows: Sequence[dict], now: datetime, price_now: Optional[float], score_a, conf_a) -> Tuple[str, dict]:
    """The surprise measure (src.signals.surprise) for this hour: scorer A's score of this hour against how far
    Brent has already moved, scaled with earlier rows only. `rows` are logged rows before `now`."""
    pts = []
    usable: List[dict] = []
    for r in rows:
        t, p = common.parse_utc(r.get("run_utc")), common.to_float(r.get("brent_price"))
        if t is None or t >= now:
            continue
        usable.append(r)
        if p is not None:
            pts.append((t, p))
    if price_now is not None:
        pts.append((now, price_now))
    usable = usable[-400:] + [{"run_utc": events.iso(now), "score": score_a, "confidence": conf_a}]
    series = BrentSeries(pts, rolls=[], max_age_minutes=90)
    rec = surprise.latest(usable, series, now)
    trace = {"priced_rows_max": events.iso(max([t for t, _ in pts] or [now]))}
    if rec is None:
        return "(not available this hour)", trace
    moves = "Brent prior moves: 1h %s%%, 4h %s%%, 24h %s%%" % (
        _fmt(rec.get("move_1h_pct"), "%+.2f"), _fmt(rec.get("move_4h_pct"), "%+.2f"), _fmt(rec.get("move_24h_pct"), "%+.2f"))
    if rec.get("news") is None:
        return moves + ". No news score this hour, so no room to run reading.", trace
    label = rec.get("label") or "not enough history yet"
    return ("%s. News strength this hour (headline score weighted by confidence) %+.1f, in units of its own spread %s. "
            "Room to run, 4h: %s (positive = the news is stronger than the price move so far); already priced, 4h: %s "
            "(positive = the price has moved the way the news points); 24h: room %s, priced %s. Reading: %s."
            % (moves, rec["news"], _fmt(rec.get("news_z")), _fmt(rec.get("room_4h")), _fmt(rec.get("priced_4h")),
               _fmt(rec.get("room_24h")), _fmt(rec.get("priced_24h")), label)), trace


def render_track(records: Optional[Sequence[dict]], now: datetime) -> Tuple[str, dict]:
    """The self grading prompt block, point in time (src.signals.selfgrade): only forecasts whose 24h grade
    was complete at `now` count."""
    if not records:
        return "(no graded history yet)", {"track_max_graded": ""}
    block = selfgrade.prompt_block(records, now)
    graded = [g.get("_t") or common.parse_utc(g.get("graded_utc")) for g in records]
    used = [t for t in graded if t is not None and t <= now]
    trace = {"track_max_graded": events.iso(max(used)) if used else ""}
    return (block or "(not enough graded forecasts yet)"), trace


# ----------------------------------------------------------------- context --

def render_context(snap: Optional[dict]) -> str:
    """Aviation, airspace, shipping and fast feed lines, only for inputs that are present and fresh. Empty
    string when there is nothing. Live only: none of this has November history, so it is never tested."""
    if not snap:
        return ""
    from .signals import max_age_for
    inputs = snap.get("inputs", {})
    lines = []

    def fresh(key: str) -> Optional[dict]:
        e = inputs.get(key)
        return e if e is not None and e.get("age_min") is not None and e["age_min"] <= max_age_for(key) * 60.0 else None

    for key in sorted(k for k in inputs if k.startswith("mil:") and k.endswith(":total") and "worldwide" not in k):
        e = fresh(key)
        if e is not None and (common.to_float(e["value"]) or 0) > 0:
            lines.append("- military aircraft seen (ADS-B, lower bound), %s: %s" % (key.split(":")[1], e["value"]))
    for key in sorted(k for k in inputs if k.startswith("airspace:easa_czib_gulf_region")):
        e = fresh(key)
        if e is not None:
            lines.append("- EASA conflict zone bulletins covering the Gulf region: %s" % e["value"])
    for key in sorted(k for k in inputs if k.startswith("ship:")):
        e = fresh(key)
        if e is not None and (common.to_float(e["value"]) or 0) > 0:
            lines.append("- shipping news items in the last 24h (%s): %s" % (key.split(":")[-1].replace("_24h", ""), e["value"]))
    fast = (snap.get("fast") or {}).get("sources", {})
    busy = [(name, s) for name, s in sorted(fast.items()) if s.get("new_1h")]
    for name, s in busy[:3]:
        lines.append('- fast official/state feed %s: %d new items in the last hour, newest "%s"' % (name, s["new_1h"], str(s.get("newest_title", ""))[:90]))
    return "\n".join(lines[:8])


# ----------------------------------------------------------------- inputs ---

@dataclass
class Inputs:
    pm: str = "(not provided this hour)"
    ovx: str = "(OVX unavailable this hour)"
    priced: str = "(not available this hour)"
    track: str = "(no graded history yet)"
    context: str = ""
    trace: dict = field(default_factory=dict)


def build_inputs(now: datetime, rows: Sequence[dict], price_now: Optional[float], score_a, conf_a, pm: Optional[PMStore],
                 ovx: Optional[OvxSeries], track: Optional[Sequence[dict]], context_text: str = "",
                 include_pm: bool = True) -> Inputs:
    """Every block, each built on its own so one failure leaves only that block's fallback text."""
    out = Inputs(context=context_text)
    try:
        out.pm, t = render_pm(pm_points(pm, now) if pm is not None else [], include_pm)
        out.trace.update(t)
    except Exception as exc:  # noqa: BLE001
        out.pm = "(prediction market block failed: %s)" % type(exc).__name__
    try:
        if ovx is not None:
            out.ovx, t = render_ovx(ovx, now)
            out.trace.update(t)
    except Exception as exc:  # noqa: BLE001
        out.ovx = "(OVX block failed: %s)" % type(exc).__name__
    try:
        out.priced, t = render_priced(rows, now, price_now, score_a, conf_a)
        out.trace.update(t)
    except Exception as exc:  # noqa: BLE001
        out.priced = "(room to run block failed: %s)" % type(exc).__name__
    try:
        out.track, t = render_track(track, now)
        out.trace.update(t)
    except Exception as exc:  # noqa: BLE001
        out.track = "(track record block failed: %s)" % type(exc).__name__
    return out


# ---------------------------------------------------------------- messages --

def build_extraction_message(now: datetime, headlines: Sequence[dict], log: Sequence[Event],
                             window_minutes: Optional[int] = None) -> str:
    return "\n".join([
        "<now_utc>%s (%s)</now_utc>" % (events.iso(now), anticipation._weekday(now)),
        "<new_headlines>", anticipation.render_headlines(headlines, window_minutes), "</new_headlines>",
        "<open_events_in_the_log>", events.render_open_for_extraction(log, now, config.BOT18_OPEN_EVENTS_FOR_EXTRACTION),
        "</open_events_in_the_log>",
        "", "Return the JSON object only."])


def build_forecast_message(now: datetime, headlines: Sequence[dict], log: Sequence[Event], inputs: Inputs, trend_text: str,
                           military_text: str, price_text: str, last_forecasts: Sequence[dict],
                           window_minutes: Optional[int] = None) -> str:
    last = []
    for f in last_forecasts[-3:]:
        last.append("- %s score=%s driver=%s" % (f.get("run_utc", ""), f.get("score_b18", ""), str(f.get("driver_event_b18", ""))[:80]))
    parts = [
        "<now_utc>%s (%s)</now_utc>" % (events.iso(now), anticipation._weekday(now)),
        "<new_headlines>", anticipation.render_headlines(headlines[:config.BOT18_MAX_HEADLINES], window_minutes), "</new_headlines>",
        "<event_log>", events.render_upcoming(log, now, max_near=config.BOT18_NEAR_EVENTS_MAX, max_later=config.BOT18_LATER_EVENTS_MAX),
        "Just happened or fell away (last 24 hours):", events.render_recent(log, now), "</event_log>",
        "<prediction_markets>", inputs.pm, "</prediction_markets>",
        "<ovx>", inputs.ovx, "</ovx>",
        "<room_to_run_vs_already_priced>", inputs.priced, "</room_to_run_vs_already_priced>",
        "<your_track_record>", inputs.track, "</your_track_record>",
        "<seven_day_trend>", trend_text, "</seven_day_trend>",
        "<military_positioning>", military_text, "</military_positioning>",
        "<price_path>", price_text, "</price_path>",
        "<your_last_forecasts>", "\n".join(last) if last else "(none yet)", "</your_last_forecasts>"]
    if inputs.context:
        parts += ["<context>", inputs.context, "</context>"]
    parts += ["", "Return the JSON object only."]
    return "\n".join(parts)


# ------------------------------------------------------------------- a step --

Ask = anticipation.Ask


def check_item_strict(raw: dict, headlines: Sequence[dict], now: datetime) -> Tuple[Optional[dict], str]:
    """events.check_item, then Bot 18's extra rule: a concrete dated catalyst only. Both ends of the window
    must be given and the window may not be longer than BOT18_MAX_WINDOW_HOURS."""
    clean, why = events.check_item(raw, headlines, now)
    if clean is None:
        return None, why
    if clean["start"] is None or clean["end"] is None:
        return None, "undated"
    if (clean["end"] - clean["start"]) > timedelta(hours=config.BOT18_MAX_WINDOW_HOURS):
        return None, "window_too_long"
    return clean, ""


def extract_step(now: datetime, fresh: Sequence[dict], log: Sequence[Event], ask: Ask, window_minutes: Optional[int] = None):
    """Expire, read this hour's headlines into the log with the strict rule. Returns
    (log after, counts, notes, usages, raw, messages). A failed extraction leaves the log as it was."""
    notes: List[str] = []
    usages: dict = {}
    raw: dict = {}
    messages: dict = {}
    counts = {"added": 0, "merged": 0, "updated": 0, "dropped": 0, "undated": 0, "window_too_long": 0}
    current = events.expire(list(log), now, stale_hours=config.BOT18_STALE_HOURS)
    if fresh:
        msg = build_extraction_message(now, fresh, current, window_minutes)
        messages["extract"] = msg
        parsed, usage, text = ask("extract", load_extract_prompt(), msg, anticipation.parse_extraction)
        usages["extract"], raw["extract"] = usage, text
        if parsed is None:
            notes.append("extract_failed:%s" % (usage.error or "unknown"))
        else:
            items, updates = [], []
            for it in parsed[0]:
                clean, why = check_item_strict(it, fresh, now)
                if clean is None:
                    counts["dropped"] += 1
                    if why in ("undated", "window_too_long"):
                        counts[why] += 1
                else:
                    items.append(clean)
            for up in parsed[1]:
                clean_up = events.check_update(up, now)
                if clean_up:
                    updates.append(clean_up)
            current, merged = events.merge(current, items, updates, now)
            counts.update(merged)
            current = events.expire(current, now, stale_hours=config.BOT18_STALE_HOURS)
    return current, counts, notes, usages, raw, messages


def forecast_step(now: datetime, fresh: Sequence[dict], current: Sequence[Event], rows: Sequence[dict], military_text: str,
                  price_now: Optional[float], last_forecasts: Sequence[dict], ask: Ask, inputs: Inputs,
                  window_minutes: Optional[int] = None, forecast_always: bool = False, kind: str = "forecast"):
    """The forecast, from the log as it stands after extraction. Returns (forecast or None, usages, notes, raw, messages)."""
    notes: List[str] = []
    open_near = [e for e in current if e.status == events.OPEN and events.parse_time(e.start_utc)
                 and events.parse_time(e.start_utc) <= now + timedelta(hours=72)]
    if not (fresh or open_near or forecast_always):
        notes.append("no_news_no_events")
        return None, {}, notes, {}, {}
    msg = build_forecast_message(now, fresh, current, inputs, trend.summarise(rows, now), military_text,
                                 trend.price_path(rows, now, price_now), last_forecasts, window_minutes)
    parsed, usage, text = ask(kind, load_forecast_prompt(), msg, anticipation.parse_forecast)
    if parsed is None:
        notes.append("%s_failed:%s" % (kind, usage.error or "unknown"))
    return parsed, {kind: usage}, notes, {kind: text}, {kind: msg}


def forecast_columns(result: anticipation.StepResult, mil_source: str, trace: Optional[dict] = None) -> dict:
    notes = list(result.notes)
    notes.append("events_open=%d added=%d merged=%d dropped=%d undated=%d" % (
        sum(1 for e in result.log if e.status == events.OPEN), result.counts["added"], result.counts["merged"],
        result.counts["dropped"], result.counts.get("undated", 0)))
    notes.append("military=%s" % mil_source)
    if trace:
        notes.append("pm_n=%s ovx=%s" % (trace.get("pm_n", 0), "yes" if trace.get("ovx_asof") else "no"))
    for kind, u in result.usages.items():
        notes.append("%s_in=%d %s_out=%d" % (kind, u.input_tokens, kind, u.output_tokens))
    notes.append("cost_usd=%.4f" % result.cost_usd)
    cols = dict(BLANK)
    cols["b18_notes"] = "; ".join(notes)[:900]
    f = result.forecast
    if f is not None:
        cols.update({"score_b18": f.score, "confidence_b18": f.confidence, "direction_b18": f.direction,
                     "horizon_b18": f.horizon_hours, "driver_event_b18": f.driver_event,
                     "expected_timing_b18": f.expected_timing, "reasoning_b18": f.reasoning,
                     "scorer_b18_version": prompt_label()})
    return cols


# ---------------------------------------------------------------- live ------

def _last_forecasts(rows: Sequence[dict], count: int = 3) -> List[dict]:
    return [r for r in rows if str(r.get("score_b18", "")).strip() != ""][-count:]


def carry_forward(rows: Sequence[dict]) -> dict:
    """No news and nothing coming: reuse the last forecast, marked as carried."""
    for row in reversed(rows):
        if str(row.get("score_b18", "")).strip() != "":
            cols = dict(BLANK)
            cols.update({"score_b18": int(float(row["score_b18"])), "confidence_b18": row.get("confidence_b18") or "low",
                         "direction_b18": row.get("direction_b18") or "neutral", "horizon_b18": row.get("horizon_b18") or "",
                         "driver_event_b18": row.get("driver_event_b18") or "",
                         "expected_timing_b18": row.get("expected_timing_b18") or "",
                         "reasoning_b18": "carried from %s" % row.get("run_utc", "previous run"),
                         "scorer_b18_version": row.get("scorer_b18_version") or "", "b18_notes": "carried"})
            return cols
    return dict(BLANK)


def load_military_readonly(client) -> Tuple[Optional[dict], str, str]:
    """(state, published_utc, source note) from the tab Bot 17 keeps. Bot 18 never fetches USNI and never
    writes that tab: it reads what Bot 17's step stored."""
    from .sheets import BOT17_MILITARY
    try:
        import json
        for rec in reversed(client.records(BOT17_MILITARY)):
            if str(rec.get("state_json", "")).strip():
                return json.loads(rec["state_json"]), str(rec.get("published_utc", "")), "usni_stored:%s" % str(rec.get("published_utc", ""))[:10]
    except Exception:  # noqa: BLE001
        pass
    return None, "", "usni_none"


def live_inputs(now: datetime, rows: Sequence[dict], price: Optional[float], score_a, conf_a, root: Optional[Path] = None) -> Inputs:
    """The blocks for a live run, from the committed edge files. Never raises."""
    log: Optional[List[dict]] = None
    try:
        log = common.read_log(now, 1, root)
    except Exception:  # noqa: BLE001
        log = []
    pm = ovx = track = None
    ctx = ""
    try:
        pm = load_pm_live(now, log, root=root)
    except Exception:  # noqa: BLE001
        pm = None
    try:
        ovx = load_ovx_live(now, log, root)
    except Exception:  # noqa: BLE001
        ovx = None
    try:
        track = selfgrade.load_track(Path(root) / "selfgrade_track.csv" if root else selfgrade.TRACK_PATH)
    except Exception:  # noqa: BLE001
        track = None
    try:
        from . import signals
        ctx = render_context(signals.snapshot(now, root))
    except Exception:  # noqa: BLE001
        ctx = ""
    return build_inputs(now, rows, price, score_a, conf_a, pm, ovx, track, ctx)


def live_fields(client, now_utc: datetime, fresh: Sequence, all_signals: Sequence[dict], price: Optional[float], window: int,
                dry_run: bool, score_a=None, conf_a=None, ask_client=None, edge_root: Optional[Path] = None) -> dict:
    """The Bot 18 columns for this run. NEVER raises, never touches anything but its own tab and columns:
    a failure of any kind returns blank columns with a short reason in b18_notes."""
    try:
        if not config.BOT18_ENABLED:
            return dict(BLANK)
        from . import rolls
        from .sheets import BOT18_EVENTS
        started = time.monotonic()
        rows = list(all_signals)
        try:
            rows = rolls.adjust_rows(rows)
        except Exception:  # noqa: BLE001
            pass
        try:
            log = events.from_records(client.records(BOT18_EVENTS))
        except Exception:  # noqa: BLE001 - tab not there yet on the first run
            log = []
        if not dry_run:
            ensure = getattr(client, "ensure_columns", None)
            if ensure is not None:
                try:
                    ensure(BOT18_EVENTS)
                except Exception as exc:  # noqa: BLE001
                    print("bot18 tab check skipped: %s" % type(exc).__name__)
        mil_state, mil_pub, mil_source = load_military_readonly(client)
        mil_text = military.render(mil_state, now_utc, mil_pub, "" if mil_state else mil_source)
        inputs = live_inputs(now_utc, rows, price, score_a, conf_a, edge_root)
        mclient = ask_client if ask_client is not None else anticipation.make_client()

        def ask(kind, system, user, parse):
            if time.monotonic() - started > config.BOT18_BUDGET_SECONDS:
                return None, scorer.Usage(error="budget_exhausted"), ""
            return anticipation.call_json(mclient, system, user, parse)

        headlines = [h.as_dict() if hasattr(h, "as_dict") else dict(h) for h in fresh]
        current, counts, notes, usages, _raw, _msgs = extract_step(now_utc, headlines, log, ask, window)
        forecast, f_usages, f_notes, _r, _m = forecast_step(
            now_utc, headlines, current, rows, mil_text, price, _last_forecasts(rows), ask, inputs, window)
        usages.update(f_usages)
        result = anticipation.StepResult(current, forecast, counts, usages, notes + f_notes)
        persist_log(client, result.log, log, dry_run)
        if forecast is None and not usages and "no_news_no_events" in result.notes:
            cols = carry_forward(rows)
            cols["b18_notes"] = "carried; " + "; ".join(result.notes)
            return cols
        return forecast_columns(result, mil_source, inputs.trace)
    except Exception as exc:  # noqa: BLE001 - never fail the run over Bot 18
        cols = dict(BLANK)
        cols["b18_notes"] = ("failed:%s:%s" % (type(exc).__name__, str(exc)[:100])).replace("\n", " ")
        return cols


def persist_log(client, new_log: Sequence[Event], old_log: Sequence[Event], dry_run: bool) -> None:
    """Rewrite Bot 18's events tab only when the log changed. Fail soft."""
    try:
        if events.to_table(new_log) == events.to_table(old_log):
            return
        client.write_table("bot18_events", events.to_table(new_log))
    except Exception as exc:  # noqa: BLE001
        print("bot18 events not saved: %s" % type(exc).__name__)
