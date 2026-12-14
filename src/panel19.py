"""Bot 19 "Panel": a cheap screen every hour and a bull, bear and judge panel only when the hour deserves it.

Tier 1 (every hour with news, a coming event or an open position): the cheap model (config.ANTHROPIC_MODEL, the
same model and effort as the other scorers) reads the Bot 17 style inputs (new headlines, the event log, trend,
carrier positions, price path) plus the Bot 18 leading indicators (prediction market odds and moves, OVX, the
room to run measure, the scorers' self grading record, fresh fast feed items) and gives a quick view with an
escalate flag and a reason. Tier 2 (only when it escalates, capped per day and per dollar): a Bull and a Bear
(config.BOT19_TIER2_MODEL, run side by side) each argue the next 24 hours from the same dossier and a Judge reads
both, three precedent episodes from the playbook (src/playbook.py, keyword match, no model call), the scorers'
track record and this desk's own graded calls, and decides score, confidence, horizon, driver event and what is
already priced. If both sides are credible and the judge's confidence is low the score is stood aside to zero (the
trading rule applies it, scripts/bot19.py). Over a cap, tier 1 decides alone and says so.

The same `run_hour` runs live (live_fields below) and in the backtest (scripts/backtest_bot19.py); only the clock,
the stores and the model call are injected. Strictly fail soft: live_fields never raises, any failure leaves blank
columns. Paper only, never mirrored to OANDA. Nothing else reads these columns except scripts/bot19.py and the
leaderboard replay, so Bot 19 cannot change a score, a rule, a trade or the OANDA mirror of any other bot.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import anticipation, config, edge18, events, military, outcomes, playbook, scorer, trend
from .events import Event
from .signals import selfgrade

ROOT = Path(__file__).resolve().parent.parent
PROMPT_DIR = ROOT / "prompts"
TIER1_PROMPT_PATH = PROMPT_DIR / "panel_tier1_system.md"
DEBATER_PROMPT_PATH = PROMPT_DIR / "panel_debater_system.md"
JUDGE_PROMPT_PATH = PROMPT_DIR / "panel_judge_system.md"
VERSION = "b19v1"

VALID_CONFIDENCE = {"low", "medium", "high"}
VALID_DIRECTION = {"escalation", "de_escalation", "neutral"}
ESCALATE_REASONS = ("catalyst_24h", "odds_or_price_move", "news_break", "open_position")

BLANK = {"score_b19": "", "confidence_b19": "", "direction_b19": "", "horizon_b19": "", "driver_event_b19": "",
         "expected_timing_b19": "", "reasoning_b19": "", "scorer_b19_version": "", "b19_notes": "",
         "tier_b19": "", "escalate_reason_b19": "", "urgency_b19": "", "tier1_score_b19": "", "tier1_conf_b19": "",
         "priced_b19": "", "cost_b19": "", "credible_b19": ""}

# USD per million tokens: (input, output, cache read, cache write). Sonnet 5 as in src/config.py; Opus 5.5 from the
# current price list (4 and 20, cache reads 0.20, five minute cache writes 1.25 times input).
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20, 5.0)}


def _prices(model: str) -> Tuple[float, float, float, float]:
    if model in PRICES:
        return PRICES[model]
    return (config.COST_PER_MTOK_INPUT, config.COST_PER_MTOK_OUTPUT, config.COST_PER_MTOK_INPUT * 0.1,
            config.COST_PER_MTOK_INPUT * 1.25)


@dataclass
class Usage:
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    attempts: int = 0
    error: str = ""
    latency_ms: int = 0

    @property
    def cost_usd(self) -> float:
        pin, pout, pread, pwrite = _prices(self.model)
        return round((self.input_tokens * pin + self.output_tokens * pout + self.cache_read * pread
                      + self.cache_write * pwrite) / 1_000_000, 6)


# ----------------------------------------------------------------- prompts --

def load_tier1_prompt() -> str:
    return TIER1_PROMPT_PATH.read_text(encoding="utf-8")


def load_debater_prompt() -> str:
    return DEBATER_PROMPT_PATH.read_text(encoding="utf-8")


def load_judge_prompt() -> str:
    return JUDGE_PROMPT_PATH.read_text(encoding="utf-8")


def prompt_label() -> str:
    both = "\n\x00\n".join((load_tier1_prompt(), load_debater_prompt(), load_judge_prompt()))
    return "%s:%s" % (VERSION, hashlib.sha256(both.encode("utf-8")).hexdigest()[:12])


# ----------------------------------------------------------------- parsing --

def _json_object(text: str) -> dict:
    return anticipation._json_object(text)


def _int_in(payload: dict, key: str, lo: int, hi: int) -> int:
    raw = payload.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int) or not lo <= raw <= hi:
        raise ValueError("%s must be an integer %d to %d" % (key, lo, hi))
    return raw


def _clean(text, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


@dataclass
class Tier1:
    score: int
    confidence: str
    direction: str
    horizon_hours: int
    driver_event: str
    expected_timing: str
    escalate: bool
    escalate_reason: str
    urgency: int
    key_headlines: List[str] = field(default_factory=list)
    reasoning: str = ""


def parse_tier1(text: str) -> Tier1:
    p = _json_object(text)
    score = _int_in(p, "score", -10, 10)
    if p.get("confidence") not in VALID_CONFIDENCE:
        raise ValueError("bad confidence: %r" % (p.get("confidence"),))
    if p.get("direction") not in VALID_DIRECTION:
        raise ValueError("bad direction: %r" % (p.get("direction"),))
    horizon = _int_in(p, "horizon_hours", 1, 72)
    esc = p.get("escalate")
    if not isinstance(esc, bool):
        raise ValueError("escalate must be a boolean")
    reason = p.get("escalate_reason")
    if reason not in ESCALATE_REASONS + ("none",):
        reason = "none" if not esc else "other"
    urgency = p.get("urgency")
    urgency = urgency if isinstance(urgency, int) and not isinstance(urgency, bool) and 1 <= urgency <= 5 else (1 if not esc else 3)
    timing = events.parse_time(p.get("expected_timing"))
    keys = p.get("key_headlines", [])
    return Tier1(score=score, confidence=p["confidence"], direction=p["direction"], horizon_hours=horizon,
                 driver_event=_clean(p.get("driver_event"), 200) or "none",
                 expected_timing=events.iso(timing) if timing else "", escalate=esc, escalate_reason=reason,
                 urgency=urgency, key_headlines=[str(x) for x in keys][:3] if isinstance(keys, list) else [],
                 reasoning=_clean(p.get("reasoning"), 300))


@dataclass
class Case:
    side: str
    case: str
    evidence: List[str]
    already_priced: str
    counter: str
    wrong_if: str
    expected_move_pct: Optional[float]
    probability: Optional[int]
    strength: int
    credible: bool


def parse_case(text: str) -> Case:
    p = _json_object(text)
    side = str(p.get("side", "")).lower()
    if side not in ("bull", "bear"):
        raise ValueError("bad side: %r" % (p.get("side"),))
    if not isinstance(p.get("credible"), bool):
        raise ValueError("credible must be a boolean")
    strength = _int_in(p, "strength", 1, 5)
    ev = p.get("evidence", [])
    prob = p.get("probability_right_pct")
    move = p.get("expected_move_pct_24h")
    return Case(side=side, case=_clean(p.get("case"), 900),
                evidence=[_clean(x, 200) for x in ev][:4] if isinstance(ev, list) else [],
                already_priced=_clean(p.get("already_priced"), 250), counter=_clean(p.get("main_counterargument"), 250),
                wrong_if=_clean(p.get("would_prove_me_wrong"), 220),
                expected_move_pct=float(move) if isinstance(move, (int, float)) and not isinstance(move, bool) else None,
                probability=int(prob) if isinstance(prob, (int, float)) and not isinstance(prob, bool) else None,
                strength=strength, credible=p["credible"])


@dataclass
class Judgement:
    score: int
    confidence: str
    direction: str
    horizon_hours: int
    driver_event: str
    expected_timing: str
    already_priced: str
    bull_credible: bool
    bear_credible: bool
    winner: str
    key_headlines: List[str] = field(default_factory=list)
    reasoning: str = ""


def parse_judge(text: str) -> Judgement:
    p = _json_object(text)
    score = _int_in(p, "score", -10, 10)
    if p.get("confidence") not in VALID_CONFIDENCE:
        raise ValueError("bad confidence: %r" % (p.get("confidence"),))
    if p.get("direction") not in VALID_DIRECTION:
        raise ValueError("bad direction: %r" % (p.get("direction"),))
    horizon = _int_in(p, "horizon_hours", 1, 72)
    for k in ("bull_credible", "bear_credible"):
        if not isinstance(p.get(k), bool):
            raise ValueError("%s must be a boolean" % k)
    timing = events.parse_time(p.get("expected_timing"))
    keys = p.get("key_headlines", [])
    winner = p.get("winner") if p.get("winner") in ("bull", "bear", "neither") else "neither"
    return Judgement(score=score, confidence=p["confidence"], direction=p["direction"], horizon_hours=horizon,
                     driver_event=_clean(p.get("driver_event"), 200) or "none",
                     expected_timing=events.iso(timing) if timing else "", already_priced=_clean(p.get("already_priced"), 300),
                     bull_credible=p["bull_credible"], bear_credible=p["bear_credible"], winner=winner,
                     key_headlines=[str(x) for x in keys][:3] if isinstance(keys, list) else [],
                     reasoning=_clean(p.get("reasoning"), 450))


# -------------------------------------------------------------- model calls --

def make_client(timeout: float, retries: int = 0):
    """An Anthropic client with its own timeout and retry count, so a slow API cannot hold the hourly run."""
    import os
    import anthropic
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
    return anthropic.Anthropic(api_key=key, default_headers={"anthropic-workspace-id": workspace} if workspace else None,
                               timeout=timeout, max_retries=retries)


def call_json(client, system: str, user: str, parse: Callable, model: str, effort: str, max_tokens: int):
    """(parsed or None, usage, raw text). The static system prompt carries a cache_control breakpoint. One retry
    on invalid output (as every scorer), none on an API error: a tier 2 call that failed once is not retried, the
    hourly run has a time budget. No temperature (Sonnet 5 and Opus 5.5 reject it); effort is the cost dial."""
    usage = Usage(model=model)
    messages = [{"role": "user", "content": user}]
    text = ""
    sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    for attempt in (1, 2):
        usage.attempts = attempt
        started = time.monotonic()
        try:
            response = client.messages.create(model=model, max_tokens=max_tokens, output_config={"effort": effort},
                                              system=sys_blocks, messages=messages)
        except Exception as exc:  # noqa: BLE001 - auth, rate limit, overload, network, timeout
            usage.latency_ms += int((time.monotonic() - started) * 1000)
            usage.error = "api_error:%s:%s" % (type(exc).__name__, str(exc).replace("\n", " ")[:120])
            return None, usage, text
        usage.latency_ms += int((time.monotonic() - started) * 1000)
        u = response.usage
        usage.input_tokens += getattr(u, "input_tokens", 0) or 0
        usage.output_tokens += getattr(u, "output_tokens", 0) or 0
        usage.cache_read += getattr(u, "cache_read_input_tokens", 0) or 0
        usage.cache_write += getattr(u, "cache_creation_input_tokens", 0) or 0
        text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        try:
            return parse(text), usage, text
        except (ValueError, json.JSONDecodeError) as exc:
            usage.error = "invalid_json"
            if attempt == 2:
                break
            messages = [{"role": "user", "content": user},
                        {"role": "assistant", "content": text or "(empty)"},
                        {"role": "user", "content": "That was invalid (%s). Return the JSON object only, no prose, no code fences." % exc}]
    return None, usage, text


# kind -> (model, effort, max_tokens, timeout seconds)
def call_config(kind: str) -> dict:
    if kind == "tier1":
        return {"model": config.ANTHROPIC_MODEL, "effort": config.ANTHROPIC_EFFORT, "max_tokens": config.BOT19_TIER1_MAX_TOKENS,
                "timeout": config.BOT19_TIER1_TIMEOUT_SECONDS}
    if kind in ("bull", "bear"):
        return {"model": config.BOT19_TIER2_MODEL, "effort": config.BOT19_DEBATER_EFFORT, "max_tokens": config.BOT19_DEBATER_MAX_TOKENS,
                "timeout": config.BOT19_DEBATER_TIMEOUT_SECONDS}
    return {"model": config.BOT19_TIER2_MODEL, "effort": config.BOT19_JUDGE_EFFORT, "max_tokens": config.BOT19_JUDGE_MAX_TOKENS,
            "timeout": config.BOT19_JUDGE_TIMEOUT_SECONDS}


# ask(kind, system, user, parse) -> (parsed or None, Usage, raw text). Live and backtest differ only here.
Ask = Callable[[str, str, str, Callable], Tuple[object, Usage, str]]


# ------------------------------------------------------------- own record --

SCORE_PCT = ((0, 0.0), (2, 0.7), (4, 1.5), (6, 2.5), (8, 4.0), (10, 5.0))


def implied_move_pct(score: float) -> float:
    """The move a score stands for, from the scale in the prompts (0, 0.7%, 1.5%, 2.5%, 4%, 5%), signed."""
    a = abs(score)
    for (x0, y0), (x1, y1) in zip(SCORE_PCT, SCORE_PCT[1:]):
        if a <= x1:
            v = y0 + (y1 - y0) * (a - x0) / float(x1 - x0)
            return v if score >= 0 else -v
    return 5.0 if score >= 0 else -5.0


def _graded_calls(rows: Sequence[dict], now: datetime) -> List[dict]:
    """This desk's own calls (a view of 2 or more either way, not carried) whose 24 hour outcome was complete at `now`.
    Rows are roll adjusted logged rows, so the move columns are on one contract."""
    calls = []
    for i, r in enumerate(rows):
        score = outcomes.to_float(r.get("score_b19"))
        t = outcomes.parse_utc(str(r.get("run_utc", "")))
        if score is None or t is None or abs(score) < 2 or str(r.get("b19_notes", "")).startswith("carried"):
            continue
        if t + timedelta(hours=24) > now:
            continue
        move = outcomes.to_float(r.get("move_24h_pct"))
        if move is None:
            continue
        prior = None
        p_now = outcomes.to_float(r.get("brent_price"))
        target = t - timedelta(hours=24)
        ref = None
        for q in rows[:i]:
            qt, qp = outcomes.parse_utc(str(q.get("run_utc", ""))), outcomes.to_float(q.get("brent_price"))
            if qt is not None and qp is not None and qt <= target:
                ref = qp
        if ref and p_now:
            prior = (p_now / ref - 1.0) * 100.0
        calls.append({"t": t, "score": score, "conf": str(r.get("confidence_b19") or ""), "tier": str(r.get("tier_b19") or "1"),
                      "driver": _clean(r.get("driver_event_b19"), 70), "move": move, "prior": prior,
                      "hit": (move > 0) == (score > 0) and move != 0, "err": implied_move_pct(score) - move})
    return calls


def own_record(rows: Sequence[dict], now: datetime, n: int = 10) -> Tuple[str, dict]:
    """(text, trace): the last `n` graded calls, hits, typical error and up to three lessons computed from them.
    Point in time: only calls made at least 24 hours before `now`. Nothing here is written by hand."""
    calls = _graded_calls(rows, now)
    trace = {"own_calls": len(calls), "own_max_graded": events.iso(max(c["t"] for c in calls) + timedelta(hours=24)) if calls else ""}
    if len(calls) < 3:
        return "(fewer than 3 graded calls of this desk so far)", trace
    last = calls[-n:]
    hits = sum(1 for c in last if c["hit"])
    mae = sum(abs(c["err"]) for c in last) / len(last)
    bias = sum(c["err"] for c in last) / len(last)
    lines = ["This desk's last %d graded calls (a view of 2 or more, 24 hours later): %d right on direction, typical error %.1f percentage points of Brent move, "
             "average bias %+.1f (positive means the calls were too bullish)." % (len(last), hits, mae, bias)]
    for c in last[-5:]:
        lines.append("- %s score %+d %s tier %s, Brent %+.1f%% over the next 24h, %s (%s)" % (
            c["t"].strftime("%d %b %H:%M"), c["score"], c["conf"] or "?", c["tier"], c["move"], "right" if c["hit"] else "wrong", c["driver"] or "no driver"))
    lessons = []
    big = [c for c in calls if c["prior"] is not None and (c["prior"] * c["score"]) > 0 and abs(c["prior"]) >= 2.0]
    if len(big) >= 3:
        lessons.append("calls that pointed the way Brent had already moved 2 percent or more in the prior 24h: %d of %d right (%.0f%%); the rest of the calls: %d of %d right"
                       % (sum(c["hit"] for c in big), len(big), 100.0 * sum(c["hit"] for c in big) / len(big),
                          sum(c["hit"] for c in calls if c not in big), len(calls) - len(big)))
    t2 = [c for c in calls if c["tier"] == "2"]
    t1 = [c for c in calls if c["tier"] != "2"]
    if len(t2) >= 3 and len(t1) >= 3:
        lessons.append("panel (tier 2) calls: %d of %d right; screen only (tier 1) calls: %d of %d right"
                       % (sum(c["hit"] for c in t2), len(t2), sum(c["hit"] for c in t1), len(t1)))
    hi = [c for c in calls if c["conf"] in ("medium", "high")]
    lo = [c for c in calls if c["conf"] == "low"]
    if len(hi) >= 3 and len(lo) >= 3:
        lessons.append("medium or high confidence calls: %d of %d right; low confidence calls: %d of %d right"
                       % (sum(c["hit"] for c in hi), len(hi), sum(c["hit"] for c in lo), len(lo)))
    if abs(bias) >= 0.5:
        lessons.append("over all %d graded calls the average bias is %+.1f percentage points (%s)" % (
            len(calls), sum(c["err"] for c in calls) / len(calls), "calls ran too bullish" if bias > 0 else "calls ran too bearish"))
    if lessons:
        lines.append("Lessons computed from those calls (counts, not opinions):")
        lines += ["- " + x for x in lessons[:3]]
    return "\n".join(lines), trace


# ------------------------------------------------------------ message pieces --

def render_last_views(rows: Sequence[dict], n: int = 3) -> str:
    out = []
    for r in [r for r in rows if str(r.get("score_b19", "")).strip() != "" and not str(r.get("b19_notes", "")).startswith("carried")][-n:]:
        out.append("- %s score=%s conf=%s tier=%s driver=%s" % (r.get("run_utc", ""), r.get("score_b19", ""), r.get("confidence_b19", ""),
                                                                 r.get("tier_b19", ""), _clean(r.get("driver_event_b19"), 70)))
    return "\n".join(out) if out else "(none yet)"


def pm_alert(store: Optional[edge18.PMStore], now: datetime) -> str:
    """The largest oil theme move in the odds over 4 hours, in percentage points, as one plain line for the screen."""
    if store is None:
        return "prediction markets: not provided this hour"
    try:
        points = edge18.pm_points(store, now)
    except Exception:  # noqa: BLE001
        return "prediction markets: unavailable this hour"
    best = None
    for theme, (label, _hint) in edge18.PM_THEMES.items():
        ps = [p["d4h"] for p in points if p["theme"] == theme and p["d4h"] is not None]
        if ps:
            avg = sum(ps) / len(ps)
            if best is None or abs(avg) > abs(best[1]):
                best = (label, avg, len(ps))
    if best is None:
        return "prediction markets: no theme has a 4 hour comparison this hour"
    return "prediction markets: largest theme move over 4 hours is %+.1f points (%s, %d markets)" % (best[1] * 100.0, best[0], best[2])


def position_text(position, open_info: Optional[dict], price: Optional[float], now: datetime) -> str:
    if position is None or not getattr(position, "is_open", False):
        return "flat (no open position)"
    parts = ["%s from %s at %.2f" % (position.side.upper(), (position.entry_utc or "")[:16], position.entry_price or 0.0)]
    if price and position.entry_price:
        sign = 1 if position.side == "long" else -1
        parts.append("unrealised %+.2f%%" % (sign * (price / position.entry_price - 1.0) * 100.0))
    if open_info:
        if open_info.get("driver"):
            parts.append("entered on: %s" % _clean(open_info["driver"], 80))
        if open_info.get("leave_at"):
            parts.append("planned exit %s" % str(open_info["leave_at"])[:16])
    if position.best_price:
        parts.append("best price since entry %.2f (3%% trailing stop)" % position.best_price)
    return "; ".join(parts)


def usable_events(log: Sequence[Event], now: datetime) -> List[Event]:
    """The event log as the screen reads it: Bot 17's log without the generic threats that carry a week long window and
    without open items whose window started more than 12 hours ago and does not end within a day. (A scheduled catalyst
    has a short window; the long ones are the 'ultimatum' kind that Bot 18's stricter extraction also drops.)"""
    out = []
    for e in log:
        start, end = events.parse_time(e.start_utc), events.parse_time(e.end_utc)
        if start is not None and end is not None:
            if (end - start) > timedelta(hours=config.BOT19_MAX_WINDOW_HOURS):
                continue
            if start < now - timedelta(hours=12) and end > now + timedelta(hours=24):
                continue
        out.append(e)
    return out


@dataclass
class Dossier:
    """Everything one hour's models read, as text, plus the pieces the audit needs."""
    now: datetime
    tier1_message: str = ""
    debate_message: str = ""
    query: str = ""
    own_text: str = ""
    track_text: str = ""
    trace: dict = field(default_factory=dict)


def build_dossier(now: datetime, headlines: Sequence[dict], log: Sequence[Event], rows: Sequence[dict], military_text: str,
                  price: Optional[float], inputs: edge18.Inputs, alert: str, pos_text: str,
                  window_minutes: Optional[int] = None) -> Dossier:
    own_text, own_trace = own_record(rows, now)
    trace = dict(inputs.trace)
    trace.update(own_trace)
    parts = [
        "<now_utc>%s (%s)</now_utc>" % (events.iso(now), anticipation._weekday(now)),
        "<new_headlines>", anticipation.render_headlines(headlines[:config.BOT19_MAX_HEADLINES], window_minutes), "</new_headlines>",
        "<event_log>", events.render_upcoming(usable_events(log, now), now, max_near=config.BOT19_NEAR_EVENTS_MAX, max_later=config.BOT19_LATER_EVENTS_MAX),
        "Just happened or fell away (last 24 hours):", events.render_recent(log, now), "</event_log>",
        "<prediction_markets>", alert, inputs.pm, "</prediction_markets>",
        "<ovx>", inputs.ovx, "</ovx>",
        "<room_to_run_vs_already_priced>", inputs.priced, "</room_to_run_vs_already_priced>",
        "<scorer_track_record>", inputs.track, "</scorer_track_record>",
        "<seven_day_trend>", trend.summarise(rows, now), "</seven_day_trend>",
        "<military_positioning>", military_text, "</military_positioning>",
        "<price_path>", trend.price_path(rows, now, price), "</price_path>",
        "<open_position>", pos_text, "</open_position>",
        "<your_last_views>", render_last_views(rows), "</your_last_views>"]
    if inputs.context:
        parts += ["<context>", inputs.context, "</context>"]
    base = "\n".join(parts)
    return Dossier(now=now, tier1_message=base + "\n\nReturn the JSON object only.", debate_message=base, own_text=own_text,
                   track_text=inputs.track, trace=trace)


def debater_message(d: Dossier, quick: Tier1, side: str) -> str:
    screen = ("<screen_view>\nThe stage one screen scored %+d (%s confidence), driver: %s. It escalated for: %s (urgency %d). "
              "Its reasoning: %s\n</screen_view>" % (quick.score, quick.confidence, quick.driver_event, quick.escalate_reason, quick.urgency,
                                                      quick.reasoning))
    return "%s\n%s\n<your_side>%s</your_side>\n\nReturn the JSON object only." % (d.debate_message, screen, side.upper())


def _case_json(c: Optional[Case], side: str) -> str:
    if c is None:
        return "(the %s did not answer)" % side
    return json.dumps({"side": c.side, "case": c.case, "evidence": c.evidence, "already_priced": c.already_priced,
                       "main_counterargument": c.counter, "would_prove_me_wrong": c.wrong_if, "expected_move_pct_24h": c.expected_move_pct,
                       "probability_right_pct": c.probability, "strength": c.strength, "credible": c.credible}, ensure_ascii=False)


def judge_message(d: Dossier, quick: Tier1, bull: Optional[Case], bear: Optional[Case], episodes: Sequence[playbook.Episode]) -> str:
    screen = ("<screen_view>\nThe stage one screen scored %+d (%s confidence), driver: %s. It escalated for: %s (urgency %d).\n</screen_view>"
              % (quick.score, quick.confidence, quick.driver_event, quick.escalate_reason, quick.urgency))
    return "\n".join([d.debate_message, screen, "<bull_case>", _case_json(bull, "bull"), "</bull_case>",
                      "<bear_case>", _case_json(bear, "bear"), "</bear_case>",
                      "<playbook_episodes>", playbook.render(episodes), "</playbook_episodes>",
                      "<scorer_track_record>", d.track_text, "</scorer_track_record>",
                      "<desk_record>", d.own_text, "</desk_record>", "", "Return the JSON object only."])


def playbook_query(headlines: Sequence[dict], quick: Optional[Tier1]) -> str:
    parts = [str(h.get("title", "")) for h in headlines[:40]]
    if quick is not None:
        parts += [quick.driver_event, quick.reasoning, " ".join(quick.key_headlines)]
    return " ".join(parts)


# ---------------------------------------------------------------- an hour ---

@dataclass
class Caps:
    """What the live day has left (or the backtest's day): escalations used and tier 2 dollars spent today."""
    escalations_today: int = 0
    spend_today: float = 0.0

    def block_reason(self) -> str:
        if self.escalations_today >= config.BOT19_ESCALATIONS_PER_DAY:
            return "cap_daily_escalations"
        if self.spend_today >= config.BOT19_TIER2_BUDGET_USD_PER_DAY:
            return "cap_daily_budget"
        return ""


@dataclass
class HourResult:
    cols: dict
    usages: Dict[str, Usage]
    notes: List[str]
    quick: Optional[Tier1] = None
    judge: Optional[Judgement] = None
    bull: Optional[Case] = None
    bear: Optional[Case] = None
    episodes: List[str] = field(default_factory=list)
    escalated: bool = False
    trace: dict = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        return round(sum(u.cost_usd for u in self.usages.values()), 6)


def columns(res: HourResult) -> dict:
    cols = dict(BLANK)
    notes = list(res.notes)
    for kind, u in res.usages.items():
        notes.append("%s_in=%d %s_out=%d%s" % (kind, u.input_tokens, kind, u.output_tokens,
                                              (" %s_cache_r=%d" % (kind, u.cache_read)) if u.cache_read else ""))
    notes.append("cost_usd=%.4f" % res.cost_usd)
    cols["b19_notes"] = "; ".join(notes)[:900]
    cols["cost_b19"] = "%.4f" % res.cost_usd
    q, j = res.quick, res.judge
    if q is None:
        return cols
    cols["tier1_score_b19"], cols["tier1_conf_b19"] = q.score, q.confidence
    cols["escalate_reason_b19"], cols["urgency_b19"] = (q.escalate_reason if q.escalate else ""), (q.urgency if q.escalate else "")
    cols["scorer_b19_version"] = prompt_label()
    if j is not None:
        cols.update({"score_b19": j.score, "confidence_b19": j.confidence, "direction_b19": j.direction, "horizon_b19": j.horizon_hours,
                     "driver_event_b19": j.driver_event, "expected_timing_b19": j.expected_timing, "reasoning_b19": j.reasoning,
                     "tier_b19": "2", "priced_b19": j.already_priced,
                     "credible_b19": "B%dR%d" % (int(j.bull_credible), int(j.bear_credible))})
    else:
        cols.update({"score_b19": q.score, "confidence_b19": q.confidence, "direction_b19": q.direction, "horizon_b19": q.horizon_hours,
                     "driver_event_b19": q.driver_event, "expected_timing_b19": q.expected_timing, "reasoning_b19": q.reasoning,
                     "tier_b19": "1"})
    return cols


def run_hour(now: datetime, headlines: Sequence[dict], log: Sequence[Event], rows: Sequence[dict], military_text: str,
             price: Optional[float], inputs: edge18.Inputs, alert: str, pos_text: str, ask: Ask, caps: Caps,
             window_minutes: Optional[int] = None, forecast_always: bool = False, min_urgency: Optional[int] = None,
             episodes_pool: Optional[Sequence[playbook.Episode]] = None, time_ok: Callable[[float], bool] = lambda need: True,
             position_open: bool = False) -> HourResult:
    """One hour of the desk. `rows` are logged rows (roll adjusted) from before `now`. `ask(kind, system, user, parse)`
    makes or replays one model call. `time_ok(seconds_needed)` lets live code refuse tier 2 when the hourly budget is
    nearly spent. Never raises on a model failure: the result says what happened."""
    notes: List[str] = []
    usages: Dict[str, Usage] = {}
    open_near = [e for e in log if e.status == events.OPEN and events.parse_time(e.start_utc)
                 and events.parse_time(e.start_utc) <= now + timedelta(hours=72)]
    if not (headlines or open_near or forecast_always or position_open):
        notes.append("no_news_no_events")
        return HourResult(cols=dict(BLANK), usages={}, notes=notes)
    dossier = build_dossier(now, headlines, log, rows, military_text, price, inputs, alert, pos_text, window_minutes)
    quick, u1, _ = ask("tier1", load_tier1_prompt(), dossier.tier1_message, parse_tier1)
    usages["tier1"] = u1
    if quick is None:
        notes.append("tier1_failed:%s" % (u1.error or "unknown"))
        res = HourResult(cols=dict(BLANK), usages=usages, notes=notes, trace=dossier.trace)
        res.cols = columns(res)
        return res
    res = HourResult(cols={}, usages=usages, notes=notes, quick=quick, trace=dossier.trace)
    floor = config.BOT19_MIN_URGENCY if min_urgency is None else min_urgency
    want = quick.escalate and quick.escalate_reason in ESCALATE_REASONS and quick.urgency >= floor
    if quick.escalate and not want:
        notes.append("escalation_not_allowed:%s_urgency%d" % (quick.escalate_reason, quick.urgency))
    if want:
        blocked = caps.block_reason()
        if blocked:
            notes.append("tier1_decides_alone:%s" % blocked)
        elif not time_ok(config.BOT19_TIER2_NEEDS_SECONDS):
            notes.append("tier1_decides_alone:hourly_time_budget")
        else:
            _tier2(res, dossier, quick, headlines, ask, now, episodes_pool, time_ok)
            if res.escalated:
                caps.escalations_today += 1
                caps.spend_today += sum(u.cost_usd for k, u in res.usages.items() if k != "tier1")
    res.cols = columns(res)
    return res


def _tier2(res: HourResult, d: Dossier, quick: Tier1, headlines: Sequence[dict], ask: Ask, now: datetime,
           episodes_pool: Optional[Sequence[playbook.Episode]], time_ok: Callable[[float], bool]) -> None:
    notes = res.notes
    sides = ("bull", "bear")
    msgs = {s: debater_message(d, quick, s) for s in sides}
    results: Dict[str, tuple] = {}

    def one(side: str):
        return ask(side, load_debater_prompt(), msgs[side], parse_case)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = {s: pool.submit(one, s) for s in sides}
        for s in sides:
            results[s] = futs[s].result()
    for s in sides:
        parsed, usage, _t = results[s]
        res.usages[s] = usage
    res.escalated = True          # the calls were made (and billed); count the escalation even if the panel fails below
    res.bull, res.bear = results["bull"][0], results["bear"][0]
    if res.bull is None or res.bear is None:
        notes.append("tier1_decides_alone:debater_failed:%s" % ",".join(s for s in sides if results[s][0] is None))
        return
    if not time_ok(config.BOT19_JUDGE_NEEDS_SECONDS):
        notes.append("tier1_decides_alone:hourly_time_budget_before_judge")
        return
    eps = playbook.top_episodes(playbook_query(headlines, quick), now, 3, episodes_pool)
    res.episodes = [e.id for e in eps]
    judge, uj, _text = ask("judge", load_judge_prompt(), judge_message(d, quick, res.bull, res.bear, eps), parse_judge)
    res.usages["judge"] = uj
    if judge is None:
        notes.append("tier1_decides_alone:judge_failed:%s" % (uj.error or "unknown"))
        return
    res.judge = judge
    notes.append("playbook=%s" % ",".join(res.episodes))


# ---------------------------------------------------------------- live ------

def carry_forward(rows: Sequence[dict]) -> dict:
    """No news, no coming event and no open position: reuse the last view, marked as carried."""
    for row in reversed(rows):
        if str(row.get("score_b19", "")).strip() != "":
            cols = dict(BLANK)
            for k in ("confidence_b19", "direction_b19", "horizon_b19", "driver_event_b19", "expected_timing_b19", "scorer_b19_version",
                      "tier1_conf_b19"):
                cols[k] = row.get(k) or ""
            cols.update({"score_b19": int(float(row["score_b19"])), "tier1_score_b19": row.get("tier1_score_b19", ""),
                         "reasoning_b19": "carried from %s" % row.get("run_utc", "previous run"), "tier_b19": "1",
                         "credible_b19": row.get("credible_b19", ""), "b19_notes": "carried"})
            if not cols["confidence_b19"]:
                cols["confidence_b19"] = "low"
            return cols
    return dict(BLANK)


def _day_caps(rows: Sequence[dict], now: datetime) -> Caps:
    """Escalations and tier 2 spend so far today (UTC day), from the logged rows."""
    day = now.strftime("%Y-%m-%d")
    caps = Caps()
    for r in rows:
        if str(r.get("run_utc", ""))[:10] != day:
            continue
        if "bull_in=" in str(r.get("b19_notes", "")):          # the panel was called this hour (billed even if it failed)
            caps.escalations_today += 1
            caps.spend_today += max(0.0, (outcomes.to_float(r.get("cost_b19")) or 0.0) - _tier1_cost(r))
    return caps


def _tier1_cost(row: dict) -> float:
    """The tier 1 share of a logged hour's cost, read back from its notes (tier1_in and tier1_out tokens)."""
    notes = str(row.get("b19_notes", ""))
    m_in, m_out = re.search(r"tier1_in=(\d+)", notes), re.search(r"tier1_out=(\d+)", notes)
    if not (m_in and m_out):
        return 0.0
    return scorer.Usage(input_tokens=int(m_in.group(1)), output_tokens=int(m_out.group(1))).cost_usd


def live_fields(client, now_utc: datetime, fresh: Sequence, all_signals: Sequence[dict], price: Optional[float], window: int,
                dry_run: bool, score_a=None, conf_a=None, started: Optional[float] = None, ask_clients: Optional[dict] = None,
                edge_root: Optional[Path] = None) -> dict:
    """The Bot 19 columns for this run. NEVER raises, never touches anything but its own columns: a failure of any kind
    returns blank columns with a short reason in b19_notes."""
    try:
        if not config.BOT19_ENABLED:
            return dict(BLANK)
        from . import rolls
        t0 = time.monotonic()
        if started is not None and t0 - started > config.BOT19_SKIP_IF_RUN_OLDER_THAN_SECONDS:
            cols = dict(BLANK)       # the hourly job has a 10 minute limit: a slow run gives up Bot 19 first
            cols["b19_notes"] = "skipped:run_already_%ds" % int(t0 - started)
            return cols
        rows = list(all_signals)
        try:
            rows = rolls.adjust_rows(rows)
        except Exception:  # noqa: BLE001
            pass
        log: List[Event] = []
        try:
            from .sheets import BOT17_EVENTS
            log = events.from_records(client.records(BOT17_EVENTS))      # Bot 17's log, read only
        except Exception:  # noqa: BLE001 - tab missing or unreadable: no event log this hour
            log = []
        mil_state, mil_pub, mil_source = edge18.load_military_readonly(client)
        mil_text = military.render(mil_state, now_utc, mil_pub, "" if mil_state else mil_source)
        inputs = edge18.live_inputs(now_utc, rows, price, score_a, conf_a, edge_root)
        try:
            pm_store = edge18.load_pm_live(now_utc, None, root=edge_root)
        except Exception:  # noqa: BLE001
            pm_store = None
        alert = pm_alert(pm_store, now_utc)
        position, open_info = None, None
        try:
            from scripts import bot19
            info: dict = {}
            _t, position, _s = bot19.replay(rows, info=info)
            open_info = info.get("open")
        except Exception:  # noqa: BLE001
            position = None
        pos_text = position_text(position, open_info, price, now_utc)

        clients = ask_clients if ask_clients is not None else {"tier1": make_client(config.BOT19_TIER1_TIMEOUT_SECONDS, 1),
                                                                "bull": make_client(config.BOT19_DEBATER_TIMEOUT_SECONDS, 0),
                                                                "bear": make_client(config.BOT19_DEBATER_TIMEOUT_SECONDS, 0),
                                                                "judge": make_client(config.BOT19_JUDGE_TIMEOUT_SECONDS, 0)}

        def ask(kind, system, user, parse):
            if time.monotonic() - t0 > config.BOT19_BUDGET_SECONDS:
                return None, Usage(error="budget_exhausted"), ""
            cfg = call_config(kind)
            return call_json(clients[kind], system, user, parse, cfg["model"], cfg["effort"], cfg["max_tokens"])

        def time_ok(need: float) -> bool:
            return (time.monotonic() - t0) + need <= config.BOT19_BUDGET_SECONDS

        headlines = [h.as_dict() if hasattr(h, "as_dict") else dict(h) for h in fresh]
        res = run_hour(now_utc, headlines, log, rows, mil_text, price, inputs, alert, pos_text, ask, _day_caps(rows, now_utc), window,
                       time_ok=time_ok, position_open=bool(position is not None and getattr(position, "is_open", False)))
        if not res.cols and "no_news_no_events" in res.notes:
            cols = carry_forward(rows)
            cols["b19_notes"] = "carried; " + "; ".join(res.notes)
            return cols
        cols = res.cols
        cols["b19_notes"] = ("%s; usni=%s; log=%d" % (cols.get("b19_notes", ""), mil_source[:30], len(log)))[:900]
        return cols
    except Exception as exc:  # noqa: BLE001 - never fail the run over Bot 19
        cols = dict(BLANK)
        cols["b19_notes"] = ("failed:%s:%s" % (type(exc).__name__, str(exc)[:100])).replace("\n", " ")
        return cols
