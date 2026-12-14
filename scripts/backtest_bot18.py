"""Bot 18 "Edge" on the banked month (2 Nov to 1 Dec 2026), before and beside going live.

    python -m scripts.backtest_bot18 --run --hours 24      # a 24 hour smoke run first (measures cost an hour)
    python -m scripts.backtest_bot18 --run                 # the whole month (resumable: cached answers are reused)
    python -m scripts.backtest_bot18 --ablation            # forecasts of the second half WITHOUT the prediction market block
    python -m scripts.backtest_bot18 --report              # no network: rebuild the report from the caches

It replays the same hours as the feed B / scorer B / Bot 17 backtests (backtest/feedb_30d_rows.csv and
feedb_30d_headlines.csv: the banked NewsAPI.ai headlines, scorer A's cached scores, the saved prices, roll layer
on). Zero NewsAPI.ai requests. At each hour, in order, it runs the LIVE code (src/edge18): read that hour's new
headlines into Bot 18's strict event log, build the prediction market, OVX, room to run and track record blocks
from the banked history (data/edge/history, data/edge/selfgrade_track.csv) with every value limited to what was
known by that hour, then forecast. Only the clock, the stores and the model call are injected.

Caps (counted in files BEFORE each call): at most 2,000 model calls and USD 40 of usage in total. The key
reaches the code only as the environment variable the existing scorers read. Nothing here touches the sheet.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import statistics
import sys
import threading
import time
from datetime import timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from scripts import backtest_bot17 as b17
from scripts import backtest_feedb as bf
from scripts import bot17, bot18, hypotheses, leaderboard
from src import anticipation, config, edge18, events, military, outcomes, rolls, rules, scorer, stats
from src.signals import selfgrade

BACKTEST = bf.BACKTEST
ROWS_IN, HEADLINES_IN = b17.ROWS_IN, b17.HEADLINES_IN
CALLS_PATH = os.path.join(BACKTEST, "bot18_calls_used.txt")
CACHE_PATH = os.path.join(BACKTEST, "bot18_30d_calls.jsonl")
ROWS_OUT = os.path.join(BACKTEST, "bot18_30d_rows.csv")
# data/edge/markets.csv is rewritten by the live collector (volumes, end dates, active flags), and the prompts show
# market volumes and drop ended markets, so the message of a past hour would change and its cached answer would stop
# matching. The list as the full run saw it (commit fb934b6) is frozen here and the backtest reads this copy.
MARKETS_FROZEN = os.path.join(BACKTEST, "bot18_markets_frozen.csv")
EVENTS_OUT = os.path.join(BACKTEST, "bot18_30d_events.csv")
TRACE_OUT = os.path.join(BACKTEST, "bot18_30d_inputs.csv")
REPORT_PATH = os.path.join(BACKTEST, "bot18_30d_report.txt")
BOT17_ROWS = os.path.join(BACKTEST, "bot17_30d_rows.csv")

MAX_CALLS = 2000
MAX_SPEND_USD = 40.0
MAX_RUNTIME_MINUTES = 128
MAX_FAILED_IN_A_ROW = 5
SPLIT = b17.SPLIT                       # first half 2 to 16 Nov (training), second half 17 Nov to 1 Dec (out of sample)
EXTRACT_EVERY = 1                       # 2 would reuse one extraction for two hours (the cost fallback); recorded in the report
ABLATION_KIND = "forecast_nopm"
TRACE_COLUMNS = ["run_utc", "pm_n", "pm_max_asof", "ovx_asof", "track_max_graded", "priced_rows_max", "pm_chars", "ovx_chars",
                 "priced_chars", "track_chars"]

say = bf.say


def prediction_lines(rows, col, label):
    """Bot 17's prediction_lines, with a negative r marked: a p below 0.05 with the wrong sign is a forecast that pointed
    the wrong way, not a signal."""
    out = []
    for line in b17.prediction_lines(rows, col, label):
        if "SIGNAL" in line and " r=-" in line:
            line = line.replace("SIGNAL", "SIGNIFICANT BUT NEGATIVE r: the forecast pointed the WRONG way")
        out.append(line)
    return out


# ------------------------------------------------------------------- inputs --

def load_rows(path: str = ROWS_IN) -> List[dict]:
    return b17.load_rows(path)


def load_stores():
    """The banked history, loaded once: prediction markets, OVX, the graded track record."""
    from pathlib import Path
    return edge18.load_pm_history(markets_path=Path(MARKETS_FROZEN)), edge18.load_ovx_history(), selfgrade.load_track()


def msg_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


# -------------------------------------------------------------- call cache ----

class CallCache:
    """Every model answer, raw text, one JSON line each, appended as it arrives. An answer is reused only when
    it was made with the same prompt version AND the same user message (so a change in any block invalidates it
    instead of silently replaying a stale answer). Failed attempts are kept for the spend figure but not reused."""

    def __init__(self, path: Optional[str] = None):
        path = path or CACHE_PATH
        self.path = path
        self.hits: Dict[Tuple[str, str], dict] = {}
        self.entries: List[dict] = []
        label = edge18.prompt_label()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        e = json.loads(line)
                        self.entries.append(e)
                        if e.get("ok") and e.get("prompt") == label:
                            self.hits[(e["run_utc"], e["kind"])] = e

    def record(self, run_utc: str, kind: str, ok: bool, text: str, usage: scorer.Usage, h: str) -> None:
        entry = {"run_utc": run_utc, "kind": kind, "ok": ok, "prompt": edge18.prompt_label(), "h": h, "text": bf.redact(text),
                 "usage": {"in": usage.input_tokens, "out": usage.output_tokens, "attempts": usage.attempts,
                           "error": bf.redact(usage.error)[:160]}}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.entries.append(entry)
        if ok:
            self.hits[(run_utc, kind)] = entry

    def spend_usd(self) -> float:
        return sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd for e in self.entries)

    def mine(self) -> List[dict]:
        label = edge18.prompt_label()
        return [e for e in self.entries if e.get("prompt") == label]


def make_ask(cache: CallCache, current, client, calls: Optional[bf.RequestCounter], strict: bool = False):
    """The ask that the steps are given. A cached answer for the same hour, kind and message is parsed again and
    replayed; otherwise, when a client is allowed, the real model is called (every attempt counted in a file first)."""
    streak = {"failed": 0}
    lock = threading.Lock()

    def ask(kind, system, user, parse):
        run_utc = current["run_utc"]
        h = msg_hash(user)
        hit = cache.hits.get((run_utc, kind))
        if hit is not None and hit.get("h") == h:
            try:
                return parse(hit["text"]), scorer.Usage(input_tokens=hit["usage"]["in"], output_tokens=hit["usage"]["out"],
                                                         attempts=hit["usage"]["attempts"]), hit["text"]
            except (ValueError, json.JSONDecodeError):
                pass
        if client is None or calls is None:
            if strict:
                raise bf.StopSimulation("no cached answer for %s %s and scoring is off" % (run_utc, kind))
            return None, scorer.Usage(error="not_cached"), ""
        with lock:
            if calls.remaining < 2:
                raise bf.StopSimulation("model call cap reached: %d of %d calls used" % (calls.used, calls.cap))
            if cache.spend_usd() >= MAX_SPEND_USD:
                raise bf.StopSimulation("spend cap reached: $%.2f of $%.2f" % (cache.spend_usd(), MAX_SPEND_USD))
        parsed, usage, text = anticipation.call_json(client, system, user, parse)
        with lock:
            cache.record(run_utc, kind, parsed is not None, text, usage, h)
            streak["failed"] = 0 if parsed is not None else streak["failed"] + 1
            if streak["failed"] >= MAX_FAILED_IN_A_ROW:
                raise bf.StopSimulation("%d model calls failed in a row (%s)" % (streak["failed"], bf.redact(usage.error)[:100]))
        return parsed, usage, text
    return ask


# --------------------------------------------------------------- the replay ----

class Replay:
    def __init__(self):
        self.rows_out: List[dict] = []
        self.trace: List[dict] = []
        self.log: List[events.Event] = []
        self.history: Dict[str, events.Event] = {}
        self.mil_by_run: Dict[str, str] = {}
        self.counts = {"added": 0, "merged": 0, "dropped": 0, "undated": 0, "window_too_long": 0}
        self.stopped = ""
        self.done = 0


def hour_inputs(now, rows_before: Sequence[dict], row: dict, stores, include_pm: bool = True) -> edge18.Inputs:
    pm, ovx, track = stores
    return edge18.build_inputs(now, rows_before, outcomes.to_float(row.get("brent_price")), row.get("score"), row.get("confidence"),
                               pm, ovx, track, "", include_pm)


def trace_row(run_utc: str, inp: edge18.Inputs) -> dict:
    t = inp.trace
    return {"run_utc": run_utc, "pm_n": t.get("pm_n", 0), "pm_max_asof": t.get("pm_max_asof", ""), "ovx_asof": t.get("ovx_asof", ""),
            "track_max_graded": t.get("track_max_graded", ""), "priced_rows_max": t.get("priced_rows_max", ""),
            "pm_chars": len(inp.pm), "ovx_chars": len(inp.ovx), "priced_chars": len(inp.priced), "track_chars": len(inp.track)}


def replay_pipelined(rows: List[dict], by_run: Dict[str, List[dict]], states: List[dict], ask, current, stores,
                     limit: Optional[int] = None, deadline: Optional[float] = None, lead: int = 8,
                     extract_every: int = EXTRACT_EVERY) -> Replay:
    """Two threads: one reads each hour's headlines into the event log (every hour needs the log of the hour
    before), the other makes the forecast once its hour's log is ready (every forecast needs the forecasts
    before it). Every prompt is exactly what a sequential replay builds, so the answers are interchangeable
    and the cache is shared; this only halves the wall clock time. With extract_every above 1 the extraction
    runs on every Nth hour only, over the headlines of all the hours since the last one (the cost fallback)."""
    out = Replay()
    adj = rolls.adjust_rows(rows)
    n = len(rows) if limit is None else min(limit, len(rows))
    ext: Dict[int, tuple] = {}
    cond = threading.Condition()
    halt = {"msg": "", "done": 0}

    def extractor():
        try:
            log: List[events.Event] = []
            pending: List[dict] = []
            for i in range(n):
                with cond:
                    while i - halt["done"] > lead and not halt["msg"]:
                        cond.wait(0.5)
                    if halt["msg"]:
                        return
                if deadline is not None and time.monotonic() > deadline:
                    raise bf.StopSimulation("runtime budget reached, rerun to continue")
                current["run_utc"] = rows[i]["run_utc"]
                now = outcomes.parse_utc(rows[i]["run_utc"])
                pending += by_run.get(rows[i]["run_utc"], [])
                if i % extract_every == 0:
                    res = edge18.extract_step(now, pending, log, ask, b17.window_minutes_of(rows[i]))
                    pending = []
                else:
                    cur = events.expire(list(log), now, stale_hours=config.BOT18_STALE_HOURS)
                    res = (cur, {"added": 0, "merged": 0, "updated": 0, "dropped": 0, "undated": 0, "window_too_long": 0},
                           ["extract_reused"], {}, {}, {})
                log = res[0]
                with cond:
                    ext[i] = res
                    cond.notify_all()
        except bf.StopSimulation as exc:
            with cond:
                halt["msg"] = halt["msg"] or str(exc)
                cond.notify_all()
        except Exception as exc:  # noqa: BLE001
            with cond:
                halt["msg"] = halt["msg"] or "extractor crashed: %s: %s" % (type(exc).__name__, str(exc)[:120])
                cond.notify_all()

    thread = threading.Thread(target=extractor, daemon=True)
    thread.start()
    last: List[dict] = []
    try:
        for i in range(n):
            with cond:
                while i not in ext and not halt["msg"]:
                    cond.wait(0.5)
                if i not in ext:
                    break
                log, counts, notes, usages, raw, messages = ext[i]
            row, arow = rows[i], adj[i]
            now = outcomes.parse_utc(row["run_utc"])
            current["run_utc"] = row["run_utc"]
            state = military.latest_before(states, now)
            mil_text = military.render(state, now, state.get("published_utc", "") if state else "", "not fetched")
            out.mil_by_run[row["run_utc"]] = state["published_utc"] if state else ""
            fresh = by_run.get(row["run_utc"], [])
            inputs = hour_inputs(now, adj[:i], arow, stores)
            try:
                forecast, f_usages, f_notes, f_raw, f_msgs = edge18.forecast_step(
                    now, fresh, log, adj[:i], mil_text, outcomes.to_float(row.get("brent_price")), last, ask, inputs,
                    b17.window_minutes_of(row))
            except bf.StopSimulation as exc:
                with cond:
                    halt["msg"] = halt["msg"] or str(exc)
                break
            result = anticipation.StepResult(log, forecast, counts, dict(usages, **f_usages), notes + f_notes, {}, {})
            for ev in log:
                out.history[ev.id] = ev
            for k in out.counts:
                out.counts[k] += counts.get(k, 0)
            cols = edge18.forecast_columns(result, ("usni:%s" % state["published_utc"][:10]) if state else "none", inputs.trace)
            out.rows_out.append(dict(arow, **cols))
            out.trace.append(trace_row(row["run_utc"], inputs))
            out.log = log
            if cols["score_b18"] != "":
                last.append({"run_utc": row["run_utc"], "score_b18": cols["score_b18"], "driver_event_b18": cols["driver_event_b18"]})
            out.done += 1
            with cond:
                halt["done"] = out.done
                cond.notify_all()
    finally:
        with cond:
            if out.done < n and not halt["msg"]:
                halt["msg"] = "stopped"
            cond.notify_all()
        thread.join(timeout=30)
    if limit is not None and out.done >= n and n < len(rows):
        out.stopped = "hour limit %d" % limit
    elif out.done < n:
        out.stopped = halt["msg"]
    return out


def load_all():
    rows, by_run, (states, _used) = load_rows(), b17.load_headlines(), b17.load_usni_states()
    return rows, by_run, states


def run_main(limit: Optional[int], extract_every: int = EXTRACT_EVERY) -> int:
    rows, by_run, states = load_all()
    cache = CallCache()
    calls = b17.LockedCounter(CALLS_PATH, MAX_CALLS, "model call")
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        say("NO KEY: only cached answers can be used")
        client = None
    else:
        client = bf.CountedClient(anticipation.make_client(timeout=60.0), calls)
    current = b17.ThreadCurrent()
    say("plan: %d hours (limit %s), extraction every %d hour(s), model calls used %d of %d, spend so far $%.2f of $%.2f, cached answers %d, prompt %s"
        % (len(rows), limit, extract_every, calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD, len(cache.hits), edge18.prompt_label()))
    ask = make_ask(cache, current, client, calls)
    res = replay_pipelined(rows, by_run, states, ask, current, load_stores(), limit=limit,
                           deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60, extract_every=extract_every)
    mine = cache.mine()
    hours = len({e["run_utc"] for e in mine}) or 1
    mine_cost = sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd for e in mine)
    say("replay: %d of %d hours%s; model calls %d of %d; spend $%.2f (this prompt version $%.2f over %d hours = $%.4f an hour, "
        "projected for all %d hours $%.2f)" % (res.done, len(rows), ("; stopped: %s" % res.stopped) if res.stopped else "",
                                               calls.used, calls.cap, cache.spend_usd(), mine_cost, hours, mine_cost / hours,
                                               len(rows), mine_cost / hours * len(rows)))
    write_outputs(res)
    return 0


def run_ablation() -> int:
    """The second half's forecasts again, with the prediction market block replaced by '(not provided this hour)'.
    The event log is rebuilt from the cached extraction answers (no extraction call), the forecast is asked again
    (kind forecast_nopm), with its own chain of last forecasts. Counted and capped like the main run."""
    rows, by_run, states = load_all()
    cache = CallCache()
    calls = b17.LockedCounter(CALLS_PATH, MAX_CALLS, "model call")
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        say("NO KEY: only cached answers can be used")
        client = None
    else:
        client = bf.CountedClient(anticipation.make_client(timeout=60.0), calls)
    current = b17.ThreadCurrent()
    ask = make_ask(cache, current, client, calls, strict=False)
    ask_cached = make_ask(cache, current, None, None, strict=True)
    stores = load_stores()
    adj = rolls.adjust_rows(rows)
    log: List[events.Event] = []
    last: List[dict] = []
    done = 0
    deadline = time.monotonic() + MAX_RUNTIME_MINUTES * 60
    say("ablation: %d model calls used of %d, spend so far $%.2f of $%.2f" % (calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD))
    for i, row in enumerate(rows):
        if time.monotonic() > deadline:
            say("runtime budget reached, rerun to continue")
            break
        now = outcomes.parse_utc(row["run_utc"])
        current["run_utc"] = row["run_utc"]
        try:
            log = edge18.extract_step(now, by_run.get(row["run_utc"], []), log, ask_cached, b17.window_minutes_of(row))[0]
        except bf.StopSimulation as exc:
            say("stop: %s (the main run has not covered this hour yet)" % exc)
            break
        if row["run_utc"] < SPLIT:
            continue
        state = military.latest_before(states, now)
        mil_text = military.render(state, now, state.get("published_utc", "") if state else "", "not fetched")
        inputs = hour_inputs(now, adj[:i], adj[i], stores, include_pm=False)
        try:
            forecast, _u, _n, _r, _m = edge18.forecast_step(now, by_run.get(row["run_utc"], []), log, adj[:i], mil_text,
                                                            outcomes.to_float(row.get("brent_price")), last, ask, inputs,
                                                            b17.window_minutes_of(row), kind=ABLATION_KIND)
        except bf.StopSimulation as exc:
            say("stop: %s" % exc)
            break
        if forecast is not None:
            last.append({"run_utc": row["run_utc"], "score_b18": forecast.score, "driver_event_b18": forecast.driver_event})
        done += 1
    say("ablation: %d second half hours answered; model calls %d of %d; spend $%.2f" % (done, calls.used, calls.cap, cache.spend_usd()))
    return 0


def write_outputs(res: Replay) -> None:
    if res.rows_out:
        cols = ["run_utc", "run_chicago", "rules_version", "market_open", "brent_price", "price_time_utc", "score",
                "confidence", "price_1h", "price_4h", "price_24h", "price_72h", "move_1h_pct", "move_4h_pct",
                "move_24h_pct", "move_72h_pct", "roll_gap"] + list(edge18.BLANK)
        os.makedirs(BACKTEST, exist_ok=True)
        with open(ROWS_OUT, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(res.rows_out)
        with open(TRACE_OUT, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=TRACE_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(res.trace)
    if res.history:
        with open(EVENTS_OUT, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            for r in events.to_table(list(res.history.values())):
                w.writerow(r)


# ------------------------------------------------------------------ analysis ----

def bot18_run(rows: Sequence[dict], c: Optional[dict] = None, prime: Optional[Sequence[dict]] = None, **override) -> dict:
    c = dict(bot18.CHOSEN if c is None else c, **override)
    balance, trades, position, info = bot18.ending_balance(list(rows), c, prime)
    return {"config": c, "trades": trades, "position": position, "balance_now": balance, "info": info,
            "wins": sum(1 for t in trades if t["pnl_usd"] > 0)}


def bot17_on(rows17: Sequence[dict], lo: str, hi: Optional[str]) -> Optional[dict]:
    part = [r for r in rows17 if r["run_utc"] >= lo and (hi is None or r["run_utc"] <= hi)]
    if not part:
        return None
    return b17.bot17_run(part, bot17.BAR)


def bot_scorer_b(bot: dict, rows: Sequence[dict], b_cache) -> dict:
    """One of the registered bots over the rows with scorer B's cached scores (what Bot 1 and Bot 6 read live)."""
    use = []
    for r in rows:
        hit = b_cache.hits.get(r["run_utc"]) if b_cache is not None else None
        if hit is None:
            use.append(dict(r, score="", confidence=""))
        else:
            s = hit["score"]
            use.append(dict(r, score=str(s["score"]), confidence=s["confidence"]))
    trades, position = leaderboard.run_bot(bot, use, use_scorer_b=False)
    balance = leaderboard.compound(trades)
    last = leaderboard.last_price(list(rows))
    if position.is_open and last is not None and position.entry_price:
        _, pnl_pct = rules.trade_pnl(position.side, position.entry_price, last, outcomes.parse_utc(position.entry_utc or ""),
                                     outcomes.parse_utc(str(rows[-1]["run_utc"])) if rows else None)
        balance *= 1 + pnl_pct / 100.0
    return {"trades": trades, "balance": balance}


def strong_vs_prior(rows: Sequence[dict], bar: int, pct: float, all_rows: Optional[Sequence[dict]] = None) -> List[str]:
    """Descriptive evidence for the fade decision: after a forecast of |score| at or above the bar, the next 24h Brent
    move signed in the forecast's direction (positive = the forecast was right), split by whether Brent had ALREADY
    moved that way by at least pct over the prior 24 hours."""
    pts = []
    for r in (all_rows if all_rows is not None else rows):
        t, p = outcomes.parse_utc(r["run_utc"]), outcomes.to_float(r.get("brent_price"))
        if t and p:
            pts.append((t, p))
    view = [dict(r, score=r.get("score_b18", "")) for r in rows]
    clean = {r["run_utc"] for r in hypotheses.clean_rows(view, "24h")}
    groups: Dict[str, List[float]] = {"already moved that way": [], "not already moved": [], "unknown prior": []}
    for r in rows:
        s = outcomes.to_float(r.get("score_b18"))
        mv = outcomes.to_float(r.get("move_24h_pct"))
        if s is None or mv is None or abs(s) < bar or r["run_utc"] not in clean:
            continue
        prior = bot18.prior_move_24h(pts[:], outcomes.parse_utc(r["run_utc"]), outcomes.to_float(r.get("brent_price")))
        signed = mv if s > 0 else -mv
        if prior is None:
            groups["unknown prior"].append(signed)
        elif (s > 0 and prior >= pct) or (s < 0 and prior <= -pct):
            groups["already moved that way"].append(signed)
        else:
            groups["not already moved"].append(signed)
    out = []
    for k, v in groups.items():
        out.append("     %-24s n=%-3d mean next 24h move in the forecast's direction %s" % (
            k + ":", len(v), ("%+.2f%%" % statistics.mean(v)) if v else "n/a"))
    return out


def lookahead_checks(res: Replay, rows_out: Sequence[dict], trace: Sequence[dict]) -> List[str]:
    """Time stamps of the prediction market, OVX and track record inputs against the hour that used them."""
    bad_pm = bad_ovx = bad_track = bad_priced = 0
    for t in trace:
        run = outcomes.parse_utc(t["run_utc"])
        for col, name in (("pm_max_asof", "pm"), ("ovx_asof", "ovx"), ("track_max_graded", "track"), ("priced_rows_max", "priced")):
            v = t.get(col, "")
            if v and outcomes.parse_utc(v) > run:
                if name == "pm":
                    bad_pm += 1
                elif name == "ovx":
                    bad_ovx += 1
                elif name == "track":
                    bad_track += 1
                else:
                    bad_priced += 1
    with_pm = sum(1 for t in trace if int(t.get("pm_n") or 0) > 0)
    with_ovx = sum(1 for t in trace if t.get("ovx_asof"))
    return [
        "hours checked: %d; hours with a prediction market block: %d; with an OVX reading: %d" % (len(trace), with_pm, with_ovx),
        "hours whose newest prediction market as of time is AFTER the hour: %d" % bad_pm,
        "hours whose OVX as of time is AFTER the hour: %d" % bad_ovx,
        "hours whose newest graded forecast in the track record was graded AFTER the hour: %d" % bad_track,
        "hours whose room to run block used a price row AFTER the hour: %d" % bad_priced,
    ]


def build_report(res: Replay, rows_in: List[dict], headlines: Dict[str, List[dict]], states: List[dict], cache: CallCache,
                 calls_used: int, extract_every: int) -> str:
    out: List[str] = []
    w = out.append
    rows = res.rows_out
    n = len(rows)
    complete = n >= len(rows_in)
    w("BOT 18 EDGE ON THE BANKED MONTH")
    w("=" * 100)
    w("")
    w("WHAT THIS IS")
    w("A rebuild of what Bot 18 would have forecast and done, hour by hour, over the %d hours of the feed B backtest (%s to %s UTC)%s. It runs the live "
      "code (src/edge18) with the banked NewsAPI.ai headlines (zero new NewsAPI.ai requests), the saved prices (roll layer applied), scorer A's cached "
      "scores (for the trend and the room to run measure), the weekly USNI pages published before each hour, the banked prediction market and OVX "
      "history (data/edge/history) and the self grading track record (data/edge/selfgrade_track.csv), every value limited to what was known by that "
      "hour. Model %s, effort %s, the same as the other scorers (max tokens %d). It is not a record of anything that happened."
      % (n, rows[0]["run_utc"][:16] if rows else "?", rows[-1]["run_utc"][:16] if rows else "?",
         "" if complete else " (PARTIAL: %d of %d hours so far)" % (n, len(rows_in)),
         config.ANTHROPIC_MODEL, config.ANTHROPIC_EFFORT, config.BOT18_MAX_TOKENS))
    w("ONE MONTH, AND FEW TRADES, CANNOT PROVE AN EDGE. Nothing below is evidence that Bot 18 works or does not work. It is one regime (a fall from about "
      "111 to about 91 with an Iran war narrative), a handful of independent weeks, a handful of trades, and several knobs tuned on 15 days.")
    if extract_every != 1:
        w("COST FALLBACK IN USE: the event extraction ran on every %d hours only (over the headlines of all the hours since the last one); the forecast ran every hour." % extract_every)
    else:
        w("Every hour ran both calls (extraction and forecast); the extraction was not thinned.")
    w("THE PROMPT IS NOT TUNED ON THE RESULT: the forecast prompt mentions a 'about 2%' prior 24 hour move as its meaning of already priced; that number "
      "was written into the prompt before any result existed. The hard trading rule's threshold is a different thing: it is chosen below on the first half only.")
    w("")
    if not rows:
        return "\n".join(out) + "\nno hours replayed yet\n"

    scored = [r for r in rows if r["score_b18"] != ""]
    vals = b17.ivals(rows, "score_b18")
    spend = cache.spend_usd()
    mine = cache.mine()
    mine_cost = sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd for e in mine)
    main_entries = [e for e in mine if e["kind"] in ("extract", "forecast")]
    main_cost = sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd for e in main_entries)
    ext = [e for e in mine if e["kind"] == "extract"]
    fc = [e for e in mine if e["kind"] == "forecast"]
    abl = [e for e in mine if e["kind"] == ABLATION_KIND]
    w("COST AND CAPS")
    w("model calls (from the counter file, every attempt counted before it was made): %d of %d; usage cost from the logged tokens, all answers ever cached: "
      "$%.2f of $%.2f; new NewsAPI.ai requests: 0" % (calls_used, MAX_CALLS, spend, MAX_SPEND_USD))
    hours_main = len({e["run_utc"] for e in main_entries}) or 1
    w("this prompt version: extraction %d ok of %d, forecast %d ok of %d, ablation forecasts %d ok of %d; main run cost $%.2f over %d hours = $%.4f an hour "
      "(extraction in/out per call %d/%d, forecast %d/%d); live target is under $0.03 an hour" % (
          sum(1 for e in ext if e["ok"]), len(ext), sum(1 for e in fc if e["ok"]), len(fc), sum(1 for e in abl if e["ok"]), len(abl),
          main_cost, hours_main, main_cost / hours_main,
          statistics.mean([e["usage"]["in"] for e in ext]) if ext else 0, statistics.mean([e["usage"]["out"] for e in ext]) if ext else 0,
          statistics.mean([e["usage"]["in"] for e in fc]) if fc else 0, statistics.mean([e["usage"]["out"] for e in fc]) if fc else 0))
    w("hours with a forecast: %d of %d" % (len(scored), n))
    w("")

    w("1. SCORE DISTRIBUTION AND UP / DOWN SYMMETRY (Bot 18's -10 to +10 forecast)")
    w("   mean %+.2f  sd %.2f  min %+d  max %+d   hours with no forecast: %d" % (statistics.mean(vals), statistics.pstdev(vals), min(vals), max(vals), n - len(scored)))
    w("   counts: %s" % b17.dist_line(vals))
    for bar in (2, 3, 4, 5, 6):
        pos, neg = sum(1 for v in vals if v >= bar), sum(1 for v in vals if v <= -bar)
        w("   at or beyond +/-%d: %3d hours (%d up, %d down, %.1f%% of hours)" % (bar, pos + neg, pos, neg, 100.0 * (pos + neg) / len(vals)))
    pos4, neg4 = sum(1 for v in vals if v >= 4), sum(1 for v in vals if v <= -4)
    pos2, neg2 = sum(1 for v in vals if v >= 2), sum(1 for v in vals if v <= -2)
    w("   Bot 17 on its 505 hours for comparison (backtest/bot17_30d_report.txt): mean +1.57, hours at +/-2 or beyond 282 up and 47 down, at +/-4 or beyond 74 up and 0 down (it leaned long).")
    w("   Bot 18: hours at +/-2 or beyond: %d up and %d down; at +/-4 or beyond: %d up and %d down; mean %+.2f in a month when Brent fell." % (pos2, neg2, pos4, neg4, statistics.mean(vals)))
    if pos2 > 3 * max(1, neg2):
        w("   VERDICT: Bot 18 STILL LEANS LONG (more than 3 up forecasts for every down one at +/-2). It is not shown to be a prompt bias, and not shown to be absent.")
    elif neg2 > 3 * max(1, pos2):
        w("   VERDICT: Bot 18 leans SHORT (more than 3 down forecasts for every up one at +/-2), in a month when Brent fell.")
    else:
        w("   VERDICT: Bot 18 does NOT show Bot 17's long lean (up and down forecasts are within 3 to 1 of each other at +/-2).")
    horizons = [int(float(r["horizon_b18"])) for r in scored if r["horizon_b18"] != ""]
    if horizons:
        w("   stated horizon: median %dh, 24h or less in %.0f%% of forecasts" % (statistics.median(horizons), 100.0 * sum(h <= 24 for h in horizons) / len(horizons)))
    with_time = sum(1 for r in scored if r["expected_timing_b18"] != "")
    w("   forecasts that name a dated driving event: %d of %d (%.0f%%)" % (with_time, len(scored), 100.0 * with_time / max(1, len(scored))))
    w("")

    first = b17.race_view(rows, None, SPLIT)
    second = b17.race_view(rows, SPLIT, None)
    chosen, table, why = bot18.select(first)
    w("2. THE THRESHOLDS: CHOSEN ON THE FIRST HALF ONLY (2 to 16 Nov), BY A RULE WRITTEN BEFORE THE SECOND HALF WAS COMPUTED")
    w("   Rules: Bot 17's (enter at |score| of the bar with the confidence filter, leave 2 hours after the stated catalyst or at the horizon, 3% trailing stop, "
      "Friday close, no reversal exit, costs through src.rules.trade_pnl, roll layer on) plus the contrarian rule: do not enter in the direction of a move "
      "already made when the prior 24 hour move in that direction is at least the threshold; with fade on the opposite side is entered instead.")
    w("   Candidates: bar %s, minimum confidence %s, contrarian threshold %s percent over 24h (off, 1.5, 3.0), fade off or on (fade only exists with the rule on): %d configurations."
      % (", ".join(map(str, bot18.BARS)), " or ".join(bot18.CONFIDENCES), "/".join("off" if p is None else str(p) for p in bot18.CONTRARIAN), len(table)))
    w("   Selection rule (scripts/bot18.py select()): among configurations with at least %d first half trades, the highest first half ending balance; ties go to the simpler one "
      "(fewer rule switches), then the higher bar; if none qualifies, the default %s." % (bot18.MIN_TRADES_TO_CHOOSE, bot18.DEFAULT))
    w("   OVERFITTING WARNING: %d configurations were tried on about 15 days and a dozen trades each; the best of that many is likely to be luck. The spread below is the honest picture." % len(table))
    ranked_table = sorted([t for t in table if t["trades"] >= bot18.MIN_TRADES_TO_CHOOSE], key=lambda t: -round(t["balance"], 6))
    w("   First half, the 12 best configurations with enough trades (start $100), and the worst:")
    for t in ranked_table[:12]:
        w("     bar %d  conf>=%-6s contrarian %-4s fade %-5s: $%.2f, %2d trades, %d winners, %d entries blocked, %d faded"
          % (t["bar"], t["min_confidence"], "off" if t["contrarian_pct"] is None else str(t["contrarian_pct"]), t["fade"], t["balance"], t["trades"], t["winners"], t["blocked"], t["faded"]))
    if ranked_table:
        t = ranked_table[-1]
        w("     worst: bar %d  conf>=%s contrarian %s fade %s: $%.2f, %d trades" % (t["bar"], t["min_confidence"], "off" if t["contrarian_pct"] is None else t["contrarian_pct"], t["fade"], t["balance"], t["trades"]))
        vals_b = [t["balance"] for t in ranked_table]
        w("     across the %d qualifying configurations: median $%.2f, best $%.2f, worst $%.2f" % (len(vals_b), statistics.median(vals_b), max(vals_b), min(vals_b)))
    same_bar = [t for t in table if t["bar"] == chosen["bar"] and t["min_confidence"] == chosen["min_confidence"] and t["contrarian_pct"] is None]
    if same_bar:
        w("     same bar and confidence with the contrarian rule OFF: $%.2f, %d closed trades (an open position is counted at the last price)" % (same_bar[0]["balance"], same_bar[0]["trades"]))
    fade_rows = [t for t in table if t["trades"] >= bot18.MIN_TRADES_TO_CHOOSE and t["fade"]]
    skip_rows = [t for t in table if t["trades"] >= bot18.MIN_TRADES_TO_CHOOSE and t["contrarian_pct"] is not None and not t["fade"]]
    if fade_rows and skip_rows:
        w("     best with FADE on: $%.2f; best with the rule on but fade OFF (skip only): $%.2f" % (max(t["balance"] for t in fade_rows), max(t["balance"] for t in skip_rows)))
    w("   CHOSEN: bar %d, minimum confidence %s, contrarian threshold %s, fade %s (%s)." % (
        chosen["bar"], chosen["min_confidence"], "off" if chosen["contrarian_pct"] is None else "%s%%" % chosen["contrarian_pct"], "ON" if chosen["fade"] else "off", why))
    w("   Does Bot 18 fade strong scores? %s (decided by the first half only)." % ("YES: when the contrarian rule fires the opposite side is entered" if chosen["fade"] else
      "NO: when the contrarian rule fires the entry is skipped" if chosen["contrarian_pct"] is not None else "NO: the contrarian rule is off in the chosen configuration"))
    w("   scripts/bot18.py CHOSEN (used by the live leaderboard) is %s: %s." % (bot18.CHOSEN, "it agrees with the selection above" if bot18.config_key(bot18.CHOSEN) == bot18.config_key(chosen) else "IT DOES NOT AGREE with the selection above, update CHOSEN"))
    w("   Evidence for the fade decision, descriptive (first half): next 24h move in the forecast's direction for |score| >= 3, by whether Brent had already moved that way by %s%% over the prior 24h:" % (chosen["contrarian_pct"] or 1.5))
    for line in strong_vs_prior(first, 3, chosen["contrarian_pct"] or 1.5, rows):
        w(line)
    w("   The same for the second half (out of sample, descriptive only, not used for any choice):")
    for line in strong_vs_prior(second, 3, chosen["contrarian_pct"] or 1.5, rows):
        w(line)
    w("")

    rows17 = []
    if os.path.exists(BOT17_ROWS):
        with open(BOT17_ROWS, newline="", encoding="utf-8") as fh:
            rows17 = sorted(csv.DictReader(fh), key=lambda r: r["run_utc"])
    b_cache = bf.ScoreCache(b17.SCORER_B_CACHE) if os.path.exists(b17.SCORER_B_CACHE) else None
    a_adj = rolls.adjust_rows(list(rows_in))
    bots = {"bot1": leaderboard.BOTS[0], "bot6": leaderboard.BOTS[5]}
    w("3. IN SAMPLE AND OUT OF SAMPLE: $100 NOW (the chosen configuration; the second half started flat and was never used for any choice)")
    hdr = "   %-44s %9s %7s %7s"
    first_adj, second_adj = b17.race_view(a_adj, None, SPLIT), b17.race_view(a_adj, SPLIT, None)
    for name, part, a_part in (("FIRST HALF (in sample)", first, first_adj), ("SECOND HALF (OUT OF SAMPLE)", second, second_adj),
                               ("WHOLE MONTH (for the record)", b17.race_view(rows), b17.race_view(a_adj))):
        if not part:
            continue
        w("   %s: %s to %s, %d hours" % (name, part[0]["run_utc"][:16], part[-1]["run_utc"][:16], len(part)))
        w(hdr % ("", "$100 is now", "trades", "winners"))
        prime = first if part is second else None
        r18 = bot18_run(part, prime=prime)
        w(hdr % ("Bot 18 Edge (chosen configuration)", "%.2f" % r18["balance_now"], len(r18["trades"]), r18["wins"]))
        off = bot18_run(part, prime=prime, contrarian_pct=None, fade=False)
        w(hdr % ("  same forecasts, contrarian rule OFF", "%.2f" % off["balance_now"], len(off["trades"]), off["wins"]))
        w(hdr % ("Buy and hold (roll adjusted)", "%.2f" % (b17.buy_hold(part) or 0.0), "-", "-"))
        if b_cache is not None:
            b1 = bot_scorer_b(bots["bot1"], a_part, b_cache)
            w(hdr % ("Bot 1 (scorer B, as it trades live)", "%.2f" % b1["balance"], len(b1["trades"]), sum(1 for t in b1["trades"] if t["pnl_usd"] > 0)))
            b6 = bot_scorer_b(bots["bot6"], a_part, b_cache)
            w(hdr % ("Bot 6 Opposite (scorer B negated)", "%.2f" % b6["balance"], len(b6["trades"]), sum(1 for t in b6["trades"] if t["pnl_usd"] > 0)))
        lo, hi = part[0]["run_utc"], part[-1]["run_utc"]
        r17 = bot17_on(rows17, lo, hi)
        if r17 is not None and any(lo <= r["run_utc"] <= hi for r in rows17):
            covered = [r for r in rows17 if lo <= r["run_utc"] <= hi]
            w(hdr % ("Bot 17 (bar 2) on the %d hours it covers" % len(covered), "%.2f" % r17["balance_now"], len(r17["trades"]), r17["wins"]))
            if len(covered) < len(part):
                p2 = [r for r in part if r["run_utc"] <= covered[-1]["run_utc"]]
                r18c = bot18_run(p2)
                w(hdr % ("Bot 18 on those same %d hours" % len(p2), "%.2f" % r18c["balance_now"], len(r18c["trades"]), r18c["wins"]))
                w(hdr % ("Buy and hold on those same hours", "%.2f" % (b17.buy_hold(p2) or 0.0), "-", "-"))
        else:
            w("   (Bot 17 has no rows in this window: it ran 2 to 23 Nov only)")
        w("")
    w("   How much to read into the second half: Bot 17's second half was 6 days, Bot 18's is 15, the trades are few, and every bot's result moves by a few dollars on one trade.")
    w("")

    w("4. EVERY TRADE AT THE CHOSEN CONFIGURATION, WITH THE DRIVER BOT 18 STATED AT ENTRY (whole month, one run from $100)")
    full = bot18_run(b17.race_view(rows))
    by_run = {r["run_utc"]: r for r in rows}
    if not full["trades"] and not full["position"].is_open:
        w("   no trades")
    for t in full["trades"]:
        e = by_run.get(t["entry_utc"], {})
        w("   %s %-5s in %.2f (%s) out %.2f (%s, %s) %+.2f%% after costs, held %sh  [%s half]%s" % (
            t["entry_utc"][:16], t["side"].upper(), t["entry_price"], "forecast %s%s" % (t.get("forecast_score"), ", FADED" if t.get("faded") else ""), t["exit_price"],
            t["exit_utc"][:16], t["reason"], t["pnl_pct"], t["hours"], "first" if t["entry_utc"] < SPLIT else "second",
            ("  prior 24h move %+.2f%%" % t["prior_24h_pct"]) if t.get("prior_24h_pct") is not None else ""))
        w("      driver: %s | stated time: %s | horizon %sh" % (t.get("driver", "") or "none", t.get("catalyst_utc", "") or "none", e.get("horizon_b18", "")))
        w("      reasoning: %s" % (e.get("reasoning_b18", "")[:260]))
    if full["position"].is_open:
        p = full["position"]
        w("   still open at the end: %s from %s (%s)" % (p.side, p.entry_price, p.entry_utc[:16]))
    w("   entries refused by the contrarian rule over the month: %d; entries faded: %d" % (full["info"].get("blocked_entries", 0), full["info"].get("faded_entries", 0)))
    w("")

    w("5. DOES THE SCORE PREDICT THE NEXT MOVE? (market open rows with a fresh quote; circular shift test as in the live analysis and the scorer B report)")
    for line in prediction_lines(rows, "score_b18", "Bot 18"):
        w(line)
    for part, label in ((first, "first half"), (second, "second half")):
        for line in prediction_lines(part, "score_b18", "Bot 18 %s" % label[:6]):
            w(line.replace("Bot 18 first h", "Bot 18 1st half").replace("Bot 18 second", "Bot 18 2nd half"))
    w("   Scorer A and scorer B on the same month, from backtest/scorer_b_30d_report.txt:")
    for line in b17.read_scorer_b_numbers():
        w("   " + line.strip())
    if rows17:
        w("   Bot 17 on the same month, from backtest/bot17_30d_report.txt: next 24h move r about -0.19 (see that report for each horizon and its shift p).")
    w("   Bot 18 " + b17.after_strong(rows, "score_b18", 4))
    w("   Bot 18 " + b17.after_strong(rows, "score_b18", 3))
    w("   (Bot 17 for reference: after +4 or more, mean next 24h move -2.17% over 19 hours.)")
    w("   Several tests are run here; a lone p below 0.05 would not be a finding.")
    w("")

    w("6. THE PREDICTION MARKET BLOCK: HOW MUCH DID IT CONTRIBUTE?")
    abl_hits = {e["run_utc"]: e for e in abl if e["ok"]}
    if abl_hits:
        ab_rows = []
        for r in second:
            hit = abl_hits.get(r["run_utc"])
            if hit is None:
                continue
            try:
                f = anticipation.parse_forecast(hit["text"])
            except (ValueError, json.JSONDecodeError):
                continue
            ab_rows.append(dict(r, score_b18=str(f.score), confidence_b18=f.confidence, expected_timing_b18=f.expected_timing,
                                horizon_b18=str(f.horizon_hours), driver_event_b18=f.driver_event))
        main_same = [r for r in second if r["run_utc"] in abl_hits]
        w("   Ablation on the out of sample half only: the same forecast prompt and the same inputs, but the prediction market block replaced by '(not provided this hour)'. "
          "%d of %d second half hours were answered (the event log comes from the cached extractions)." % (len(ab_rows), len(second)))
        hdr2 = "   %-52s %9s %7s %7s"
        if ab_rows:
            a = bot18_run(ab_rows, prime=first)
            m = bot18_run(main_same, prime=first)
            w(hdr2 % ("", "$100 is now", "trades", "winners"))
            w(hdr2 % ("with the prediction market block (main run)", "%.2f" % m["balance_now"], len(m["trades"]), m["wins"]))
            w(hdr2 % ("WITHOUT the prediction market block", "%.2f" % a["balance_now"], len(a["trades"]), a["wins"]))
            for line in prediction_lines(main_same, "score_b18", "with PM"):
                w(line)
            for line in prediction_lines(ab_rows, "score_b18", "without PM"):
                w(line)
            sa = [outcomes.to_float(r["score_b18"]) for r in main_same]
            sb = [outcomes.to_float(r["score_b18"]) for r in ab_rows]
            paired = [(x, y) for x, y in zip(sa, sb) if x is not None and y is not None]
            if paired:
                same_dir = sum(1 for x, y in paired if (x > 0) == (y > 0) and (x < 0) == (y < 0))
                w("   forecasts with the same sign with and without the block: %d of %d (%.0f%%); mean absolute difference in score %.2f"
                  % (same_dir, len(paired), 100.0 * same_dir / len(paired), statistics.mean(abs(x - y) for x, y in paired)))
            w("   Two runs of a model on the same prompt also differ a little by chance, so a small difference here is not evidence the block matters. The ablation changes only this block.")
    else:
        w("   NOT DONE: the ablation (second half without the block) was not run or not budgeted. No claim is made about the contribution of the prediction market block.")
    pm_hours = sum(1 for t in res.trace if int(t.get("pm_n") or 0) > 0)
    w("   Hours in which the prediction market block carried data: %d of %d." % (pm_hours, len(res.trace)))
    w("")

    w("7. NO LOOKAHEAD CHECKS")
    for line in b17.lookahead_audit(res, headlines, states):
        w("   " + line)
    for line in lookahead_checks(res, rows, res.trace):
        w("   " + line)
    w("   By construction: the event log at an hour is rebuilt only from headlines the banked archive had indexed by that hour (an item whose source headline is not in that hour's input is dropped, "
      "an item whose window had already ended is dropped); prediction market points are used from the moment they were logged or, in this backtest, from the end of their hourly bar (Kalshi) or "
      "one hour after their stamp (Polymarket); OVX bars from their end, FRED values from 14:00 UTC the day after their date; the track record counts only forecasts whose 24 hour grade was complete; "
      "the room to run measure scales with earlier rows only; the trend and price path read only rows logged before the hour; the USNI page is the newest one published before the hour.")
    w("   Not controlled: (a) the list of tracked prediction markets (data/edge/markets.csv, built on 2026-12-11) and its listed volumes are as of today, so WHICH markets appear is hindsight, "
      "though their values are point in time; (b) the model's own knowledge (its training ends before November 2026, so it cannot know how this month went); (c) data/opec_meetings.csv and "
      "data/recurring_events.csv are static files applied at every hour; (d) the Polymarket one hour lag is a conservative guess, the bucket convention is undocumented.")
    w("")

    w("8. THE EVENT LOG (stricter extraction than Bot 17)")
    by_cat: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    all_events = list(res.history.values())
    for e in all_events:
        by_cat[e.category] = by_cat.get(e.category, 0) + 1
        by_status[e.status] = by_status.get(e.status, 0) + 1
    w("   events logged over the month: %d (Bot 17 logged 390 in 505 hours); by status: %s" % (len(all_events), ", ".join("%s %d" % kv for kv in sorted(by_status.items()))))
    w("   by category: %s" % ", ".join("%s %d" % kv for kv in sorted(by_cat.items(), key=lambda kv: -kv[1])))
    ult = by_cat.get("ultimatum", 0)
    w("   ultimatum category: %d of %d events (%.0f%%); Bot 17's log had 39%% of its events in that category" % (ult, len(all_events), 100.0 * ult / max(1, len(all_events))))
    w("   items the model proposed that the strict rule dropped in code: %d in all (%d undated, %d with a window longer than %d hours); the rest were dropped for a source headline not in the input or a window already past"
      % (res.counts["dropped"], res.counts["undated"], res.counts["window_too_long"], config.BOT18_MAX_WINDOW_HOURS))
    dated = [e for e in all_events if events.parse_time(e.start_utc) and events.parse_time(e.first_seen_utc)]
    if dated:
        lead = [(events.parse_time(e.start_utc) - events.parse_time(e.first_seen_utc)).total_seconds() / 3600.0 for e in dated]
        w("   dated events: %d; median lead time from logging to the event window start: %.1f hours; logged 24h or more ahead: %d" % (len(dated), statistics.median(lead), sum(1 for l in lead if l >= 24)))
    for line in b17.event_study(res, rows):
        w("   " + line)
    w("")
    w("   A sample of real extracted events (the first 12 logged, then every 6th, up to 30), with first seen time, window, direction, probability and source headline:")
    ordered = sorted(all_events, key=lambda e: (e.first_seen_utc, e.id))
    sample = ordered[:12] + ordered[12::6]
    for e in sample[:30]:
        w("   - seen %s | %s | %s to %s | brent %s p=%.2f | %s | source: %s" % (e.first_seen_utc[:16], e.category, e.start_utc[:16], e.end_utc[:16], e.direction, e.probability, e.text[:110], e.source_headline[:90]))
    w("")
    w("9. WHAT IS UNCERTAIN, SKIPPED OR RISKY")
    w("   - One month, one regime, about %d trades: a single trade moves a result by several dollars. This cannot prove an edge, and a result in either direction is noise at this size." % len(full["trades"]))
    w("   - %d configurations were searched on the first half. The chosen one is the luckiest of them on 15 days, so its in sample number is biased up; only the second half is out of sample, and it is short." % len(table))
    w("   - Aviation, airspace, fast feed and shipping inputs have no November history, so they were not in the backtest at all (the live prompt shows them only when fresh).")
    w("   - Prediction market coverage is limited to markets that existed and had history; many markets near expiry move by time decay.")
    w("   - Live prompts show up to %d nearest events and %d open events to the extraction call, as in this backtest; the backtest and live differ only in where the blocks are read from (history files against the live collector's log)." % (config.BOT18_NEAR_EVENTS_MAX, config.BOT18_OPEN_EVENTS_FOR_EXTRACTION))
    w("")
    w("10. THE PROMPTS AS RUN (prompt version %s)" % edge18.prompt_label())
    w("---- prompts/edge_extract_system.md ----")
    out.extend(edge18.load_extract_prompt().rstrip().splitlines())
    w("---- prompts/edge_system.md ----")
    out.extend(edge18.load_forecast_prompt().rstrip().splitlines())
    return "\n".join(out) + "\n"


def run_report(extract_every: int = EXTRACT_EVERY) -> int:
    rows_in, headlines, states = load_all()
    cache = CallCache()
    current = b17.ThreadCurrent()
    ask = make_ask(cache, current, None, None)
    # Only hours whose extraction and forecast answers are cached (no gap: every hour depends on the hours before it).
    limit = next((i for i, r in enumerate(rows_in) if (r["run_utc"], "forecast") not in cache.hits), None)
    res = replay_pipelined(rows_in, headlines, states, ask, current, load_stores(), limit=limit, extract_every=extract_every)
    calls = bf.RequestCounter(CALLS_PATH, MAX_CALLS, "model call")
    text = build_report(res, rows_in, headlines, states, cache, calls.used, extract_every)
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write(text)
    write_outputs(res)
    say("report written: %s (%d lines)" % (REPORT_PATH, text.count("\n")))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", action="store_true", help="ask the model (counted and capped), resumable")
    p.add_argument("--hours", type=int, default=None, help="only the first N hours (a smoke run)")
    p.add_argument("--ablation", action="store_true", help="second half forecasts without the prediction market block (counted and capped)")
    p.add_argument("--report", action="store_true", help="rebuild the report from the caches, no network")
    p.add_argument("--extract-every", type=int, default=EXTRACT_EVERY, help="extract every Nth hour only (cost fallback), default 1")
    a = p.parse_args(argv)
    if a.run:
        return run_main(a.hours, a.extract_every)
    if a.ablation:
        return run_ablation()
    if a.report:
        return run_report(a.extract_every)
    say("nothing to do: use --run, --ablation or --report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
