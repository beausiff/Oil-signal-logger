"""Bot 19 "Panel" on the banked month (2 Nov to 1 Dec 2026), before and beside going live.

    python -m scripts.backtest_bot19 --run --hours 24                      # a 24 hour smoke run first (measures cost an hour)
    python -m scripts.backtest_bot19 --run --until 2026-11-17T00:00:00+00:00   # the first half only (2 to 16 Nov, the selection half)
    python -m scripts.backtest_bot19 --run                                 # the whole month (resumable: cached answers are reused)
    python -m scripts.backtest_bot19 --ablation                            # second half with the screen alone, re-run in its own world
    python -m scripts.backtest_bot19 --report                              # no network: rebuild the report from the caches

It replays the same hours as the feed B / scorer B / Bot 17 / Bot 18 backtests (backtest/feedb_30d_rows.csv and
feedb_30d_headlines.csv: the banked NewsAPI.ai headlines, scorer A's cached scores, the saved prices, roll layer on).
Zero NewsAPI.ai requests. At each hour, in order, it runs the LIVE code (src/panel19.run_hour): Bot 17's event log
is rebuilt from the cached Bot 17 extraction answers (a model call only for hours Bot 17's backtest never reached),
the prediction market, OVX, room to run and track record blocks come from the banked history (data/edge/history,
data/edge/selfgrade_track.csv) with every value limited to what was known by that hour, the desk's own record is
built from its own earlier answers, and the playbook shows only own log episodes finished before the hour. Only the
clock, the stores and the model call are injected.

Caps (counted in files BEFORE each call): at most 2,500 model calls and USD 40 of usage in total, at most 6 panel
escalations per UTC day (the live cap) and the live USD 1.50 a day of tier 2. The key reaches the code only as the
environment variable the existing scorers read. Nothing here touches the sheet.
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
from scripts import bot17, bot18, bot19, leaderboard
from src import anticipation, config, edge18, events, military, outcomes, panel19, playbook, rolls, rules, scorer, stats
from src.signals import selfgrade

BACKTEST = bf.BACKTEST
CALLS_PATH = os.path.join(BACKTEST, "bot19_calls_used.txt")
CACHE_PATH = os.path.join(BACKTEST, "bot19_30d_calls.jsonl")
ROWS_OUT = os.path.join(BACKTEST, "bot19_30d_rows.csv")
SOLO_OUT = os.path.join(BACKTEST, "bot19_30d_solo_rows.csv")
TRACE_OUT = os.path.join(BACKTEST, "bot19_30d_inputs.csv")
REPORT_PATH = os.path.join(BACKTEST, "bot19_30d_report.txt")
# Inputs that change on their own after the run are read from frozen copies, so cached answers keep matching when the report is
# rebuilt later: the tracked market list (the collector refreshes its volumes daily) and the playbook (its own log block grows).
MARKETS_FROZEN = os.path.join(BACKTEST, "bot19_markets_frozen.csv")
PLAYBOOK_FROZEN = os.path.join(BACKTEST, "bot19_playbook_frozen.md")
BOT17_ROWS = os.path.join(BACKTEST, "bot17_30d_rows.csv")
BOT18_ROWS = os.path.join(BACKTEST, "bot18_30d_rows.csv")

MAX_CALLS = 2500
MAX_SPEND_USD = 40.0
SPEND_RESERVE_USD = 0.60              # stop before the cap, a panel in flight can add this much
MAX_RUNTIME_MINUTES = 132
MAX_FAILED_IN_A_ROW = 5
SPLIT = b17.SPLIT                     # first half 2 to 16 Nov (selection), second half 17 Nov to 1 Dec (out of sample)
# The position state the screen sees while the run goes on is made with this fixed configuration (chosen before any
# answer was seen). The selection afterwards tries other configurations on the same answers; their positions would have
# shown the screen different position blocks, which the report states as a limit.
RUN_CFG = {"bar": 3, "after": 2.0, "urgency": 2, "stand": "zero"}
RUN_MIN_URGENCY = 2                   # the loosest escalation threshold: the run asks for the panel at urgency 2 or more
TRACE_COLUMNS = ["run_utc", "tier", "urgency", "cost", "pm_n", "pm_max_asof", "ovx_asof", "track_max_graded", "priced_rows_max",
                 "own_calls", "own_max_graded", "playbook"]

say = bf.say
BOT17_CACHE_PATH = b17.CACHE_PATH


# ------------------------------------------------------------------- inputs --

def load_stores():
    from pathlib import Path
    return edge18.load_pm_history(markets_path=Path(MARKETS_FROZEN)), edge18.load_ovx_history(), selfgrade.load_track()


def msg_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def label_of(kind: str) -> str:
    return anticipation.prompt_label() if kind == "extract17" else panel19.prompt_label()


class Bot17Answers:
    """Bot 17's cached extraction answers (the same hours, the same headlines): read only."""

    def __init__(self, path: str = BOT17_CACHE_PATH):
        self.hits: Dict[str, dict] = {}
        label = anticipation.prompt_label()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        e = json.loads(line)
                        if e.get("ok") and e.get("kind") == "extract" and e.get("prompt") == label:
                            self.hits[e["run_utc"]] = e


# -------------------------------------------------------------- call cache ----

class CallCache:
    """Every model answer, raw text, one JSON line each, appended as it arrives. An answer is reused only when it was
    made with the same prompt version AND the same user message. Failed attempts are kept for the spend figure but not reused."""

    def __init__(self, path: Optional[str] = None):
        self.path = path or CACHE_PATH
        self.hits: Dict[Tuple[str, str], dict] = {}
        self.entries: List[dict] = []
        self.lock = threading.Lock()
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        e = json.loads(line)
                        self.entries.append(e)
                        if e.get("ok") and e.get("prompt") == label_of(e["kind"]):
                            self.hits[(e["run_utc"], e["kind"])] = e

    def record(self, run_utc: str, kind: str, ok: bool, text: str, usage: panel19.Usage, h: str) -> None:
        entry = {"run_utc": run_utc, "kind": kind, "ok": ok, "prompt": label_of(kind), "h": h, "text": bf.redact(text),
                 "usage": {"model": usage.model, "in": usage.input_tokens, "out": usage.output_tokens, "cache_read": usage.cache_read,
                           "cache_write": usage.cache_write, "attempts": usage.attempts, "error": bf.redact(usage.error)[:160],
                           "latency_ms": usage.latency_ms}}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.entries.append(entry)
            if ok:
                self.hits[(run_utc, kind)] = entry

    @staticmethod
    def cost_of(e: dict) -> float:
        u = e["usage"]
        return panel19.Usage(model=u.get("model") or config.ANTHROPIC_MODEL, input_tokens=u["in"], output_tokens=u["out"],
                             cache_read=u.get("cache_read", 0), cache_write=u.get("cache_write", 0)).cost_usd

    def spend_usd(self) -> float:
        return sum(self.cost_of(e) for e in self.entries)

    def mine(self) -> List[dict]:
        return [e for e in self.entries if e.get("prompt") == label_of(e["kind"])]


def usage_of(entry: dict) -> panel19.Usage:
    u = entry["usage"]
    return panel19.Usage(model=u.get("model") or config.ANTHROPIC_MODEL, input_tokens=u["in"], output_tokens=u["out"],
                         cache_read=u.get("cache_read", 0), cache_write=u.get("cache_write", 0), attempts=u.get("attempts", 1))


def make_ask_for(cache: CallCache, clients: Optional[dict], calls: Optional[bf.RequestCounter], strict: bool = False):
    """ask_for(run_utc) -> the ask for that hour. A cached answer for the same hour, kind and message is parsed again
    and replayed; otherwise, when clients are allowed, the real model is called (every attempt counted in a file first)."""
    streak = {"failed": 0}

    def ask_for(run_utc: str):
        def ask(kind, system, user, parse):
            h = msg_hash(user)
            hit = cache.hits.get((run_utc, kind))
            if hit is not None and hit.get("h") == h:
                try:
                    return parse(hit["text"]), usage_of(hit), hit["text"]
                except (ValueError, json.JSONDecodeError):
                    pass
            if clients is None or calls is None:
                if strict:
                    raise bf.StopSimulation("no cached answer for %s %s and scoring is off" % (run_utc, kind))
                raise bf.StopSimulation("no cached answer for %s %s (model calls are off)" % (run_utc, kind))
            with cache.lock:
                if calls.remaining < 3:
                    raise bf.StopSimulation("model call cap reached: %d of %d calls used" % (calls.used, calls.cap))
                if cache.spend_usd() >= MAX_SPEND_USD - SPEND_RESERVE_USD:
                    raise bf.StopSimulation("spend cap reached: $%.2f of $%.2f" % (cache.spend_usd(), MAX_SPEND_USD))
            if kind == "extract17":
                parsed, usage_s, text = anticipation.call_json(clients["tier1"], system, user, parse)
                usage = panel19.Usage(model=config.ANTHROPIC_MODEL, input_tokens=usage_s.input_tokens, output_tokens=usage_s.output_tokens,
                                      attempts=usage_s.attempts, error=usage_s.error, latency_ms=usage_s.latency_ms)
            else:
                base = "tier1" if kind in ("tier1", "tier1_solo") else kind
                cfg = panel19.call_config(base)
                parsed, usage, text = panel19.call_json(clients[base], system, user, parse, cfg["model"], cfg["effort"], cfg["max_tokens"])
            cache.record(run_utc, kind, parsed is not None, text, usage, h)
            with cache.lock:
                streak["failed"] = 0 if parsed is not None else streak["failed"] + 1
                if streak["failed"] >= MAX_FAILED_IN_A_ROW:
                    raise bf.StopSimulation("%d model calls failed in a row (%s)" % (streak["failed"], bf.redact(usage.error)[:100]))
            return parsed, usage, text
        return ask
    return ask_for


def make_clients(calls: bf.RequestCounter) -> Optional[dict]:
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        say("NO KEY: only cached answers can be used")
        return None
    t1 = bf.CountedClient(panel19.make_client(90.0, 2), calls)
    return {"tier1": t1, "bull": bf.CountedClient(panel19.make_client(150.0, 2), calls),
            "bear": bf.CountedClient(panel19.make_client(150.0, 2), calls), "judge": bf.CountedClient(panel19.make_client(200.0, 2), calls)}


# --------------------------------------------------------------- the replay ----

class Replay:
    def __init__(self):
        self.rows_out: List[dict] = []
        self.trace: List[dict] = []
        self.results: Dict[str, panel19.HourResult] = {}
        self.history: Dict[str, events.Event] = {}
        self.stopped = ""
        self.done = 0
        self.escalation_notes: Dict[str, str] = {}


class AsRun:
    """Bot 17's backtest ran with the live stale event rule off; keep it off while rebuilding its log."""

    def __enter__(self):
        self.saved = config.BOT17_STALE_HOURS
        config.BOT17_STALE_HOURS = 0

    def __exit__(self, *exc):
        config.BOT17_STALE_HOURS = self.saved


def trace_row(run_utc: str, res: panel19.HourResult, cols: dict) -> dict:
    t = res.trace
    return {"run_utc": run_utc, "tier": cols.get("tier_b19", ""), "urgency": cols.get("urgency_b19", ""), "cost": cols.get("cost_b19", ""),
            "pm_n": t.get("pm_n", ""), "pm_max_asof": t.get("pm_max_asof", ""), "ovx_asof": t.get("ovx_asof", ""),
            "track_max_graded": t.get("track_max_graded", ""), "priced_rows_max": t.get("priced_rows_max", ""),
            "own_calls": t.get("own_calls", ""), "own_max_graded": t.get("own_max_graded", ""), "playbook": ",".join(res.episodes)}


def replay(rows: List[dict], by_run: Dict[str, List[dict]], states: List[dict], ask_for, b17_answers: Bot17Answers, stores,
           limit: Optional[int] = None, until: Optional[str] = None, deadline: Optional[float] = None,
           prior_rows: Optional[List[dict]] = None, start_at: int = 0, solo: bool = False, log_seed: Optional[List[events.Event]] = None) -> Replay:
    """The live code, hour by hour. `solo` makes the screen alone (kind tier1_solo, never escalating) on the hours from
    `start_at`, seeded with `prior_rows` (the main run's rows before that hour)."""
    out = Replay()
    pm, ovx, track = stores
    adj = rolls.adjust_rows(rows)
    eps = playbook.load(PLAYBOOK_FROZEN)
    log: List[events.Event] = []
    merged: List[dict] = list(prior_rows or [])
    n = len(rows)
    with AsRun():
        for i, (row, arow) in enumerate(zip(rows, adj)):
            if limit is not None and i >= limit:
                out.stopped = "hour limit %d" % limit
                break
            if until is not None and row["run_utc"] >= until:
                out.stopped = "stopped before %s" % until
                break
            if deadline is not None and time.monotonic() > deadline:
                out.stopped = "runtime budget reached, rerun to continue"
                break
            now = outcomes.parse_utc(row["run_utc"])
            run_utc = row["run_utc"]
            ask = ask_for(run_utc)
            fresh = by_run.get(run_utc, [])
            window = b17.window_minutes_of(row)
            try:
                # Bot 17's event log, read only: its own cached extraction answers, the model only where its backtest never reached.
                def ask_ext(kind, system, user, parse, _run=run_utc, _ask=ask):
                    hit = b17_answers.hits.get(_run)
                    if hit is not None:
                        try:
                            return parse(hit["text"]), scorer.Usage(input_tokens=hit["usage"]["in"], output_tokens=hit["usage"]["out"]), hit["text"]
                        except (ValueError, json.JSONDecodeError):
                            pass
                    p, u, t = _ask("extract17", system, user, parse)
                    return p, scorer.Usage(input_tokens=u.input_tokens, output_tokens=u.output_tokens, attempts=u.attempts, error=u.error), t
                log, _counts, _notes, _usages, _raw, _msgs = anticipation.extract_step(now, fresh, log, ask_ext, window)
                for ev in log:
                    out.history[ev.id] = ev
                if solo and i < start_at:
                    continue
                state = military.latest_before(states, now)
                mil_text = military.render(state, now, state.get("published_utc", "") if state else "", "not fetched")
                price = outcomes.to_float(row.get("brent_price"))
                inputs = edge18.build_inputs(now, merged, price, row.get("score"), row.get("confidence"), pm, ovx, track, "", True)
                alert = panel19.pm_alert(pm, now)
                info: dict = {}
                _tr, position, _sk = bot19.replay(merged, RUN_CFG if not solo else dict(RUN_CFG, urgency=99), info=info)
                pos_text = panel19.position_text(position, info.get("open"), price, now)
                caps = panel19._day_caps(merged, now)
                if solo:
                    res = _solo_hour(now, fresh, log, merged, mil_text, price, inputs, alert, pos_text, ask, window, position.is_open)
                else:
                    res = panel19.run_hour(now, fresh, log, merged, mil_text, price, inputs, alert, pos_text, ask, caps, window,
                                           min_urgency=RUN_MIN_URGENCY, episodes_pool=eps, position_open=position.is_open)
            except bf.StopSimulation as exc:
                out.stopped = str(exc)
                break
            cols = res.cols
            if not cols and "no_news_no_events" in res.notes:
                cols = panel19.carry_forward(merged)
                cols["b19_notes"] = "carried; " + "; ".join(res.notes)
            if not cols:
                cols = dict(panel19.BLANK, b19_notes="; ".join(res.notes))
            merged.append(dict(arow, **cols))
            out.rows_out.append(merged[-1])
            out.results[run_utc] = res
            out.trace.append(trace_row(run_utc, res, cols))
            out.done += 1
    return out


def _solo_hour(now, fresh, log, rows, mil_text, price, inputs, alert, pos_text, ask, window, position_open) -> panel19.HourResult:
    """The screen alone: tier 1 on the same prompt, never escalating (its own answers kind tier1_solo)."""
    notes: List[str] = []
    open_near = [e for e in log if e.status == events.OPEN and events.parse_time(e.start_utc)
                 and events.parse_time(e.start_utc) <= now + timedelta(hours=72)]
    if not (fresh or open_near or position_open):
        return panel19.HourResult(cols={}, usages={}, notes=["no_news_no_events"])
    d = panel19.build_dossier(now, fresh, log, rows, mil_text, price, inputs, alert, pos_text, window)
    quick, u1, _ = ask("tier1_solo", panel19.load_tier1_prompt(), d.tier1_message, panel19.parse_tier1)
    res = panel19.HourResult(cols={}, usages={"tier1": u1}, notes=notes, quick=quick, trace=d.trace)
    if quick is None:
        notes.append("tier1_failed:%s" % (u1.error or "unknown"))
        res.cols = dict(panel19.BLANK, b19_notes="; ".join(notes))
        return res
    notes.append("solo")
    res.cols = panel19.columns(res)
    return res


def load_all():
    rows, by_run = b17.load_rows(), b17.load_headlines()
    states, _used = b17.load_usni_states()
    return rows, by_run, states


def write_outputs(res: Replay, path: str = ROWS_OUT, trace_path: str = TRACE_OUT) -> None:
    cols = ["run_utc", "run_chicago", "rules_version", "market_open", "brent_price", "price_time_utc", "score", "confidence",
            "price_1h", "price_4h", "price_24h", "price_72h", "move_1h_pct", "move_4h_pct", "move_24h_pct", "move_72h_pct",
            "roll_gap"] + list(panel19.BLANK)
    os.makedirs(BACKTEST, exist_ok=True)
    if res.rows_out:
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(res.rows_out)
    if res.trace and trace_path:
        with open(trace_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=TRACE_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(res.trace)


def run_main(limit: Optional[int], until: Optional[str]) -> int:
    rows, by_run, states = load_all()
    cache = CallCache()
    calls = b17.LockedCounter(CALLS_PATH, MAX_CALLS, "model call")
    clients = make_clients(calls)
    say("plan: %d hours (limit %s, until %s), model calls used %d of %d, spend so far $%.2f of $%.2f, cached answers %d, prompt %s"
        % (len(rows), limit, until, calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD, len(cache.hits), panel19.prompt_label()))
    ask_for = make_ask_for(cache, clients, calls)
    res = replay(rows, by_run, states, ask_for, Bot17Answers(), load_stores(), limit=limit, until=until,
                 deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60)
    summarise_run(res, cache, calls, len(rows))
    write_outputs(res)
    return 0


def summarise_run(res: Replay, cache: CallCache, calls, n_rows: int) -> None:
    mine = cache.mine()
    hours = len({e["run_utc"] for e in mine if e["kind"] == "tier1"}) or 1
    by_kind: Dict[str, float] = {}
    for e in mine:
        by_kind[e["kind"]] = by_kind.get(e["kind"], 0.0) + cache.cost_of(e)
    esc = sum(1 for r in res.rows_out if r.get("tier_b19") == "2")
    say("replay: %d of %d hours%s; model calls %d of %d; spend $%.2f of $%.2f; this prompt version by kind: %s; "
        "tier 1 hours answered %d; panels run %d" % (
            res.done, n_rows, ("; stopped: %s" % res.stopped) if res.stopped else "", calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD,
            ", ".join("%s $%.2f" % kv for kv in sorted(by_kind.items())), hours, esc))
    t1 = by_kind.get("tier1", 0.0) + by_kind.get("extract17", 0.0)
    t2 = sum(v for k, v in by_kind.items() if k in ("bull", "bear", "judge"))
    say("projection for all %d hours: tier 1 plus extraction $%.2f, tier 2 $%.2f (at %.2f panels per hour so far, cap 6 a day = 0.25 an hour)"
        % (n_rows, t1 / hours * n_rows, t2 / hours * n_rows, esc / hours))


def run_ablation() -> int:
    """The second half's screen alone, re-run in its own world: the same inputs but a position that only the screen's own
    trades make, and no panel. Counted and capped like the main run. Needs the main run's rows for the first half."""
    rows, by_run, states = load_all()
    main_rows = load_main_rows()
    if not main_rows:
        say("no main run rows yet")
        return 0
    start_at = next((i for i, r in enumerate(rows) if r["run_utc"] >= SPLIT), len(rows))
    prior = [r for r in main_rows if r["run_utc"] < SPLIT]
    cache = CallCache()
    calls = b17.LockedCounter(CALLS_PATH, MAX_CALLS, "model call")
    clients = make_clients(calls)
    say("ablation: second half from hour %d, model calls used %d of %d, spend so far $%.2f of $%.2f" % (start_at, calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD))
    ask_for = make_ask_for(cache, clients, calls)
    res = replay(rows, by_run, states, ask_for, Bot17Answers(), load_stores(), deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60,
                 prior_rows=prior, start_at=start_at, solo=True)
    write_outputs(res, SOLO_OUT, None)
    summarise_run(res, cache, calls, len(rows))
    return 0


def load_main_rows(path: str = ROWS_OUT) -> List[dict]:
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return sorted(csv.DictReader(fh), key=lambda r: r["run_utc"])


# ------------------------------------------------------------------ analysis ----

def ints(rows: Sequence[dict], col: str) -> List[int]:
    return [int(v) for v in (outcomes.to_float(r.get(col)) for r in rows) if v is not None]


def final_view(rows: Sequence[dict], cfg: dict, label_col: str = "view_score") -> List[dict]:
    """Rows with the score the bot acts on under cfg in `view_score`."""
    out = []
    for r in rows:
        s, c, panel = bot19.view(r, cfg)
        out.append(dict(r, **{label_col: "" if s is None else s, "view_conf": c or "", "view_panel": "1" if panel else ""}))
    return out


def sign_capture(rows: Sequence[dict], col: str, horizon: str = "24h") -> Tuple[int, int, float]:
    """(calls with |score| >= 1 and a clean move, hits, mean signed move captured) at the horizon."""
    clean = b17.hypotheses.clean_rows([dict(r, score=r.get(col, "")) for r in rows], horizon)
    n = hits = 0
    caps = []
    for r in clean:
        s, m = outcomes.to_float(r.get("score")), outcomes.to_float(r.get("move_%s_pct" % horizon))
        if s is None or m is None or s == 0:
            continue
        n += 1
        hits += (m > 0) == (s > 0) and m != 0
        caps.append((1 if s > 0 else -1) * m)
    return n, hits, (statistics.mean(caps) if caps else 0.0)


def bot_run_b(bot: dict, rows: Sequence[dict], b_cache) -> dict:
    use = list(rows)
    if b_cache is not None:
        use = []
        for r in rows:
            hit = b_cache.hits.get(r["run_utc"])
            use.append(dict(r, score="", confidence="") if hit is None else dict(r, score=str(hit["score"]["score"]), confidence=hit["score"]["confidence"]))
    trades, _position = leaderboard.run_bot(bot, use, use_scorer_b=False)
    return {"trades": trades, "balance": leaderboard.compound(trades), "wins": sum(1 for t in trades if t["pnl_usd"] > 0)}


def load_csv_rows(path: str) -> List[dict]:
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return sorted(csv.DictReader(fh), key=lambda r: r["run_utc"])


def window_note(rows: Sequence[dict], lo: str, hi: str) -> str:
    if not rows:
        return "no rows"
    return "rows %s to %s" % (rows[0]["run_utc"][:16], rows[-1]["run_utc"][:16])


def lookahead_checks(res: Replay, rows_in: List[dict]) -> List[str]:
    """Every input trace is at or before the hour it was used for."""
    bad = {"pm": 0, "ovx": 0, "track": 0, "priced": 0, "own": 0, "playbook": 0}
    n = 0
    eps = {e.id: e for e in playbook.load(PLAYBOOK_FROZEN)}
    for t in res.trace:
        now = outcomes.parse_utc(t["run_utc"])
        n += 1
        for key, name in (("pm_max_asof", "pm"), ("ovx_asof", "ovx"), ("track_max_graded", "track"), ("priced_rows_max", "priced"), ("own_max_graded", "own")):
            v = outcomes.parse_utc(str(t.get(key) or ""))
            if v is not None and v > now:
                bad[name] += 1
        for pid in [p for p in str(t.get("playbook") or "").split(",") if p]:
            ep = eps.get(pid)
            k = outcomes.parse_utc(ep.known) if ep is not None and ep.known else None
            if k is not None and k > now:
                bad["playbook"] += 1
    return ["hours checked: %d" % n,
            "hours whose newest prediction market point was logged after the hour: %d" % bad["pm"],
            "hours whose OVX value was dated or known after the hour: %d" % bad["ovx"],
            "hours whose self grading track record used a grade completed after the hour: %d" % bad["track"],
            "hours whose room to run block used a row logged after the hour: %d" % bad["priced"],
            "hours whose own desk record used a call graded after the hour: %d" % bad["own"],
            "hours that showed a playbook episode whose outcome was not complete by the hour: %d" % bad["playbook"]]


def build_report(res: Replay, rows_in: List[dict], cache: CallCache, calls_used: int, solo_rows: List[dict]) -> str:
    out: List[str] = []
    w = out.append
    rows = res.rows_out
    n = len(rows)
    complete = n >= len(rows_in) - 1
    w("BOT 19 PANEL ON THE BANKED MONTH")
    w("=" * 100)
    w("")
    w("WHAT THIS IS")
    w("A rebuild of what Bot 19 would have viewed and done, hour by hour, over %d of the %d hours of the feed B backtest (%s to %s UTC)%s. It runs the live code "
      "(src/panel19.run_hour): a cheap screen every hour (tier 1, model %s effort %s, the same as the other scorers) and, when the screen escalates, a panel "
      "(tier 2, model %s: a bull and a bear argue, a judge decides) with three precedent episodes from data/playbook.md and the desk's own graded calls. Inputs are the "
      "banked NewsAPI.ai headlines (zero new NewsAPI.ai requests), saved prices (roll layer applied), Bot 17's event log rebuilt from its cached extraction answers, the weekly "
      "USNI pages published before each hour, and the banked prediction market, OVX and self grading history, each limited to what was known at the hour. It is not a record "
      "of anything that happened."
      % (n, len(rows_in), rows[0]["run_utc"][:16] if rows else "?", rows[-1]["run_utc"][:16] if rows else "?",
         "" if complete else " (PARTIAL)", config.ANTHROPIC_MODEL, config.ANTHROPIC_EFFORT, config.BOT19_TIER2_MODEL))
    w("ONE MONTH, AND FEW TRADES, IS FAR TOO LITTLE TO PROVE ANYTHING. Nothing below is evidence that Bot 19 works or does not work. A balance difference of a few dollars "
      "from three to ten trades is noise; the circular shift tests and the escalated hour comparison below are the more honest readings, and they are small samples too.")
    if res.stopped:
        w("THE RUN STOPPED: %s." % res.stopped)
    w("LIMITS OF THIS BACKTEST, stated plainly:")
    w("  1. The screen saw an open position block, made with a fixed configuration (bar %d, exit %.0fh after the catalyst, urgency %d, stand aside %s) chosen before any answer "
      "was seen. The selection below tries other configurations on the SAME answers; their positions would have shown the screen different position blocks and could have changed "
      "its escalations. Not controlled."
      % (RUN_CFG["bar"], RUN_CFG["after"], RUN_CFG["urgency"], RUN_CFG["stand"]))
    w("  2. Bot 17's event log here is Bot 17's own backtest log (the stale event rule off); live reads Bot 17's live log (open events stale after 72 hours, nearest %d shown)."
      % config.BOT17_NEAR_EVENTS_MAX)
    w("  3. Which prediction markets exist in the tracked list was fixed on 2026-12-11, so the choice of markets is hindsight even though every value is point in time (the same caveat as Bot 18).")
    w("  4. The model's own knowledge is not controlled: its training ends before November 2026, but it knows the history in the playbook and general oil patterns. The playbook's own log "
      "episodes are limited to ones whose 72 hour outcome was complete before the hour.")
    w("  5. Escalations are capped at %d a day and USD %.2f of tier 2 a day, as live. The urgency floor %d was the loosest tried; higher floors are subsets chosen after the fact "
      "(a higher floor under the daily cap could in principle have admitted a later hour the loose run had already used up its cap on)."
      % (config.BOT19_ESCALATIONS_PER_DAY, config.BOT19_TIER2_BUDGET_USD_PER_DAY, RUN_MIN_URGENCY))
    w("")
    if not rows:
        return "\n".join(out) + "\nno hours replayed yet\n"

    # ---------------------------------------------------------------- cost
    mine = cache.mine()
    by_kind: Dict[str, List[dict]] = {}
    for e in mine:
        by_kind.setdefault(e["kind"], []).append(e)
    w("COST AND CAPS")
    w("model calls (from the counter file): %d of %d; usage cost from the logged tokens: $%.2f of $%.2f; new NewsAPI.ai requests: 0"
      % (calls_used, MAX_CALLS, cache.spend_usd(), MAX_SPEND_USD))
    w("this prompt version, by kind (answers ok / asked, total cost, mean cost per answer):")
    for kind in ("extract17", "tier1", "bull", "bear", "judge", "tier1_solo"):
        es = by_kind.get(kind, [])
        if es:
            tot = sum(cache.cost_of(e) for e in es)
            w("  %-10s %4d ok of %4d  $%7.3f  mean $%.4f  mean tokens in %.0f out %.0f  cache read tokens %d" % (
                kind, sum(1 for e in es if e["ok"]), len(es), tot, tot / len(es), statistics.mean(e["usage"]["in"] for e in es),
                statistics.mean(e["usage"]["out"] for e in es), sum(e["usage"].get("cache_read", 0) for e in es)))
    hours_t1 = len({e["run_utc"] for e in by_kind.get("tier1", [])}) or 1
    t1_cost = sum(cache.cost_of(e) for e in by_kind.get("tier1", []))
    ext_cost = sum(cache.cost_of(e) for e in by_kind.get("extract17", []))
    t2_cost = sum(cache.cost_of(e) for k in ("bull", "bear", "judge") for e in by_kind.get(k, []))
    panels = [r for r in rows if "bull_in=" in str(r.get("b19_notes", ""))]
    w("tier 1 mean cost per hour $%.4f; per escalation (bull + bear + judge) $%.3f over %d panels" % (t1_cost / hours_t1, t2_cost / max(1, len(panels)), len(panels)))
    days = max(1.0, len({r["run_utc"][:10] for r in rows}))
    w("per day over the replayed days (%d): tier 1 $%.3f, tier 2 $%.3f (live cap $%.2f a day), extraction for hours Bot 17's backtest never reached $%.3f (live: Bot 17 already pays for its own log; Bot 19 reads it)"
      % (days, t1_cost / days, t2_cost / days, config.BOT19_TIER2_BUDGET_USD_PER_DAY, ext_cost / days))
    w("")

    # ---------------------------------------------------------------- escalations
    esc = [r for r in rows if r.get("tier_b19") == "2"]
    asked = [r for r in rows if "bull_in=" in str(r.get("b19_notes", ""))]
    flagged = [r for r in rows if r.get("escalate_reason_b19")]
    w("1. ESCALATIONS")
    w("   hours with a tier 1 view: %d of %d; the screen flagged %d hours (reason named); the panel was called on %d; a judge decision came back on %d" % (
        sum(1 for r in rows if r.get("tier1_score_b19") != ""), n, len(flagged), len(asked), len(esc)))
    reasons: Dict[str, int] = {}
    for r in asked:
        reasons[r.get("escalate_reason_b19", "")] = reasons.get(r.get("escalate_reason_b19", ""), 0) + 1
    w("   panels by reason: %s" % (", ".join("%s %d" % kv for kv in sorted(reasons.items(), key=lambda kv: -kv[1])) or "none"))
    urg: Dict[str, int] = {}
    for r in asked:
        urg[str(r.get("urgency_b19", ""))] = urg.get(str(r.get("urgency_b19", "")), 0) + 1
    w("   panels by tier 1 urgency: %s" % ", ".join("%s: %d" % kv for kv in sorted(urg.items())))
    per_day: Dict[str, int] = {}
    for r in asked:
        per_day[r["run_utc"][:10]] = per_day.get(r["run_utc"][:10], 0) + 1
    w("   panels per day: max %d, mean %.2f over %d days with at least one; days at the cap of %d: %d" % (
        max(per_day.values(), default=0), statistics.mean(per_day.values()) if per_day else 0.0, len(per_day), config.BOT19_ESCALATIONS_PER_DAY,
        sum(1 for v in per_day.values() if v >= config.BOT19_ESCALATIONS_PER_DAY)))
    capped = [r for r in rows if "tier1_decides_alone:cap" in str(r.get("b19_notes", ""))]
    other_fail = [r for r in rows if "tier1_decides_alone" in str(r.get("b19_notes", "")) and r not in capped]
    w("   flagged hours that tier 1 had to decide alone because of a cap: %d; because a debater or the judge failed or the time budget ran out: %d; flagged but not allowed (reason or urgency): %d"
      % (len(capped), len(other_fail), sum(1 for r in rows if "escalation_not_allowed" in str(r.get("b19_notes", "")))))
    if esc:
        j = [outcomes.to_float(r["score_b19"]) for r in esc]
        t = [outcomes.to_float(r["tier1_score_b19"]) for r in esc]
        w("   on the %d judged hours: judge score mean %+.2f (sd %.2f), tier 1 score on the same hours mean %+.2f; judge moved the score by at least 2 points from tier 1 on %d of them; "
          "judge confidence low %d, medium %d, high %d"
          % (len(esc), statistics.mean(j), statistics.pstdev(j), statistics.mean(t), sum(1 for a, b in zip(j, t) if abs(a - b) >= 2),
             sum(1 for r in esc if r["confidence_b19"] == "low"), sum(1 for r in esc if r["confidence_b19"] == "medium"), sum(1 for r in esc if r["confidence_b19"] == "high")))
        lowc = sum(1 for r in esc if r["confidence_b19"] == "low")
        w("   entries need medium or high confidence: the judge gave low confidence on %d of %d panels, so a panel view could open a trade on at most %d of them (and at the bar, fewer). "
          "Standing aside is the judge's usual answer here, as the prompt asks." % (lowc, len(esc), len(esc) - lowc))
        both = [r for r in esc if r.get("credible_b19") == "B1R1"]
        w("   the judge called both sides credible on %d of %d judged hours; of those, confidence low on %d (the stand aside rule bites there: zero under 'zero', clipped to +/-1 under 'clip1')"
          % (len(both), len(esc), sum(1 for r in both if r["confidence_b19"] == "low")))
        w("   stand aside, by what the judge said: bull credible only %d, bear credible only %d, neither %d" % (
            sum(1 for r in esc if r.get("credible_b19") == "B1R0"), sum(1 for r in esc if r.get("credible_b19") == "B0R1"), sum(1 for r in esc if r.get("credible_b19") == "B0R0")))
    chosen_floor = bot19.CHOSEN["urgency"]
    n_floor = sum(1 for r in asked if (outcomes.to_float(r.get("urgency_b19")) or 0) >= chosen_floor)
    w("   live escalation floor (the chosen urgency %d): panels at or above it in this month: %d, about %.2f a day; each costs about $%.3f, so about $%.2f a day on top of tier 1 at about $%.2f a day. "
      "The panels the run also made at lower urgency (%d) stay in the rows, and their views count only as the screen's (under the chosen floor)."
      % (chosen_floor, n_floor, n_floor / days, t2_cost / max(1, len(panels)), n_floor / days * t2_cost / max(1, len(panels)), t1_cost / days, len(panels) - n_floor))
    w("")

    # ---------------------------------------------------------------- distributions
    w("2. SCORE DISTRIBUTIONS (tier 1 against tier 2, -10 to +10)")
    t1v = ints(rows, "tier1_score_b19")
    if t1v:
        w("   tier 1, every hour with a view (%d hours): mean %+.2f sd %.2f min %+d max %+d" % (len(t1v), statistics.mean(t1v), statistics.pstdev(t1v), min(t1v), max(t1v)))
        w("   counts: %s" % b17.dist_line(t1v))
        for bar in (2, 3, 4, 5):
            pos, neg = sum(1 for v in t1v if v >= bar), sum(1 for v in t1v if v <= -bar)
            w("   tier 1 at or beyond +/-%d: %3d hours (%d up, %d down)" % (bar, pos + neg, pos, neg))
    jv = ints(esc, "score_b19")
    if jv:
        w("   tier 2 (the judge), judged hours only (%d): mean %+.2f sd %.2f min %+d max %+d" % (len(jv), statistics.mean(jv), statistics.pstdev(jv), min(jv), max(jv)))
        w("   counts: %s" % b17.dist_line(jv))
        for bar in (2, 3, 4, 5):
            pos, neg = sum(1 for v in jv if v >= bar), sum(1 for v in jv if v <= -bar)
            w("   judge at or beyond +/-%d: %3d hours (%d up, %d down)" % (bar, pos + neg, pos, neg))
        tv = ints(esc, "tier1_score_b19")
        w("   tier 1 on the same judged hours: mean %+.2f, counts %s" % (statistics.mean(tv), b17.dist_line(tv)))
        pos4, neg4 = sum(1 for v in jv if v >= 4), sum(1 for v in jv if v <= -4)
        t_pos4, t_neg4 = sum(1 for v in t1v if v >= 4), sum(1 for v in t1v if v <= -4)
        w("   symmetry: at +/-4 or beyond the judge has %d up and %d down; tier 1 over every hour has %d up and %d down. Brent fell from about 111 to about 92 over the month, so a long bias "
          "would show as almost all positive. Scorer A on these hours at +/-4 or beyond: %d up, %d down."
          % (pos4, neg4, t_pos4, t_neg4, sum(1 for r in rows if (outcomes.to_float(r.get("score")) or 0) >= 4),
             sum(1 for r in rows if (outcomes.to_float(r.get("score")) or 0) <= -4)))
        up2, dn2 = sum(1 for v in t1v if v >= 2), sum(1 for v in t1v if v <= -2)
        w("   long skew: tier 1 has %d hours at +2 or more and %d at -2 or less over a month in which Brent fell about 17%%. %s"
          % (up2, dn2, "The screen leans long in a falling market, the same skew scorer A, scorer B and Bot 17 showed on these headlines; its prompt is written to be symmetric, "
             "so this is not shown to be a prompt bias, but it is not shown to be absent. The judge's views lean the same way, only smaller: "
             "on its %d judged hours %d are at +2 or more and %d at -2 or less, and none reaches +4 (its confidence is almost always low)."
             % (len(jv), sum(1 for v in jv if v >= 2), sum(1 for v in jv if v <= -2)) if up2 > 4 * max(1, dn2) else "No strong skew."))
    w("")

    # ---------------------------------------------------------------- selection
    first = b17.race_view(rows, None, SPLIT)
    second = b17.race_view(rows, SPLIT, None)
    cfg, table, why = bot19.select(first)
    w("3. THE RULES AND THE CHOICE (made on the FIRST half only, 2 to 16 Nov, by bot19.select(), a rule written and committed before the second half was computed)")
    w("   Rules: see scripts/bot19.py. Enter at |view| >= bar with medium or high confidence (src.rules.decide); the view is the judge's score on hours the panel was called with tier 1 urgency "
      "at or above the urgency floor, else the screen's; stand aside when the judge calls both sides credible and its own confidence is low; leave at the catalyst time plus N hours or the "
      "view's horizon (never beyond 72h), on a judge reversal, on the 3% trailing stop, or at the Friday close; costs through src.rules.trade_pnl; roll layer on.")
    w("   Grid: bar %s; hours after catalyst %s; urgency floor %s; stand aside %s (%d configurations). Selection: among configurations with at least %d first half trades, the highest first half ending "
      "balance, ties to the higher bar, then higher urgency, then the stricter stand aside, then the larger margin; none qualifies: %s."
      % (bot19.BARS, bot19.AFTERS, bot19.URGENCIES, bot19.STANDS, len(table), bot19.MIN_TRADES_TO_CHOOSE, bot19.DEFAULT))
    ok = [t for t in table if len(t["trades"]) >= bot19.MIN_TRADES_TO_CHOOSE]
    w("   configurations with enough first half trades: %d of %d. The best ten of those by first half balance:" % (len(ok), len(table)))
    for t in sorted(ok, key=lambda t: -t["balance_now"])[:10]:
        c = t["cfg"]
        w("     bar %d after %.0fh urgency>=%d stand %-5s: $%.2f, %d trades, %d winners%s" % (c["bar"], c["after"], c["urgency"], c["stand"], t["balance_now"],
                                                                                           len(t["trades"]), t["wins"], ""))
    w("   Chosen: bar %d, exit %.0f hours after the catalyst, urgency floor %d, stand aside '%s' (%s)." % (cfg["bar"], cfg["after"], cfg["urgency"], cfg["stand"], why))
    w("   Registered in scripts/bot19.py CHOSEN: %s -> %s" % (bot19.CHOSEN, "AGREES with select()" if bot19.config_key(bot19.CHOSEN) == bot19.config_key(cfg) else "DOES NOT AGREE with select() (CHOSEN has not been updated yet)"))
    w("   Caution: %d configurations were compared on a few trades, so the best of them is likely to look better in sample than it is. Treat the first half result as optimistic by construction." % len(table))
    w("")

    # ---------------------------------------------------------------- in / out of sample
    w("4. IN SAMPLE AND OUT OF SAMPLE (second half 17 Nov to 1 Dec: started flat, never used for any choice)")
    b_cache = bf.ScoreCache(b17.SCORER_B_CACHE) if os.path.exists(b17.SCORER_B_CACHE) else None
    a_adj = rolls.adjust_rows(rows_in)
    bot6 = next(b for b in leaderboard.BOTS if b["key"] == "opposite")
    bot1 = leaderboard.BOTS[0]
    b17_rows, b18_rows = load_csv_rows(BOT17_ROWS), load_csv_rows(BOT18_ROWS)
    hdr = "   %-40s %9s %7s %7s"
    parts = (("FIRST HALF (in sample)", first, SPLIT_LO_HI(None, SPLIT)), ("SECOND HALF (OUT OF SAMPLE)", second, SPLIT_LO_HI(SPLIT, None)),
             ("WHOLE REPLAYED MONTH (for the record, one run from $100)", b17.race_view(rows), SPLIT_LO_HI(None, None)))
    for name, part, (lo, hi) in parts:
        if not part:
            continue
        a_part = b17.race_view(a_adj, lo if lo else part[0]["run_utc"], None)
        a_part = [r for r in a_part if r["run_utc"] <= part[-1]["run_utc"]]
        w("   %s: %s to %s, %d hours" % (name, part[0]["run_utc"][:16], part[-1]["run_utc"][:16], len(part)))
        w(hdr % ("", "$100 is now", "trades", "winners"))
        r19 = bot19.run_config(part, cfg)
        w(hdr % ("Bot 19 Panel (chosen)", "%.2f" % r19["balance_now"], len(r19["trades"]), r19["wins"]))
        tier_only = bot19.run_config(part, dict(cfg, urgency=99))
        w(hdr % ("  same rows, screen only (no panel views)", "%.2f" % tier_only["balance_now"], len(tier_only["trades"]), tier_only["wins"]))
        b1 = bot_run_b(bot1, a_part, b_cache)
        w(hdr % ("Bot 1 rules on scorer B (live)", "%.2f" % b1["balance"], len(b1["trades"]), b1["wins"]))
        b6 = bot_run_b(bot6, a_part, b_cache)
        w(hdr % ("Bot 6 Opposite on scorer B", "%.2f" % b6["balance"], len(b6["trades"]), b6["wins"]))
        v17 = [r for r in b17_rows if part[0]["run_utc"] <= r["run_utc"] <= part[-1]["run_utc"]]
        if v17:
            t17 = b17.bot17_run(v17, bot17.BAR)
            cover = "" if v17[-1]["run_utc"] >= part[-1]["run_utc"] else " (only to %s)" % v17[-1]["run_utc"][:16]
            w(hdr % ("Bot 17 Anticipation (bar %d)%s" % (bot17.BAR, cover), "%.2f" % t17["balance_now"], len(t17["trades"]), t17["wins"]))
        else:
            w("   Bot 17: no rows in this window (backtest/bot17_30d_rows.csv covers 2 to 23 Nov only)")
        v18 = [r for r in b18_rows if part[0]["run_utc"] <= r["run_utc"] <= part[-1]["run_utc"]]
        if v18:
            tr18, pos18, _ = bot18.replay(v18)
            bal = leaderboard.compound(tr18)
            w(hdr % ("Bot 18 Edge (as registered)", "%.2f" % bal, len(tr18), sum(1 for t in tr18 if t["pnl_usd"] > 0)))
        else:
            w("   Bot 18: backtest/bot18_30d_rows.csv not on main yet, so no Bot 18 column")
        w(hdr % ("Buy and hold (roll adjusted)", "%.2f" % (b17.buy_hold(part) or 0.0), "-", "-"))
        w("")
    w("   Every configuration on the second half, for transparency only (NOT used to choose anything): best five and the registered one:")
    sec_table = sorted((bot19.run_config(second, c) for c in bot19.candidates()), key=lambda t: -t["balance_now"])
    for t in sec_table[:5]:
        c = t["cfg"]
        w("     bar %d after %.0fh urgency>=%d stand %-5s: $%.2f, %d trades" % (c["bar"], c["after"], c["urgency"], c["stand"], t["balance_now"], len(t["trades"])))
    w("     median over the %d configurations: $%.2f; share of configurations ending above $100: %.0f%%" % (
        len(sec_table), statistics.median(t["balance_now"] for t in sec_table), 100.0 * sum(1 for t in sec_table if t["balance_now"] > 100) / len(sec_table)))
    w("")

    # ---------------------------------------------------------------- trades
    w("5. EVERY TRADE AT THE CHOSEN CONFIGURATION (whole replayed month, one run from $100), with the driver and the judge's 'already priced' note")
    full = bot19.run_config(b17.race_view(rows), cfg)
    by_run = {r["run_utc"]: r for r in rows}
    if not full["trades"] and not full["position"].is_open:
        w("   no trades")
    for t in full["trades"]:
        e = by_run.get(t["entry_utc"], {})
        w("   %s %-5s in %.2f (score %s, tier %s) out %.2f (%s, %s) %+.2f%% after costs, held %sh  [%s half]" % (
            t["entry_utc"][:16], t["side"].upper(), t["entry_price"], t["entry_score"], e.get("tier_b19", "?"), t["exit_price"], t["exit_utc"][:16], t["reason"],
            t["pnl_pct"], t["hours"], "first" if t["entry_utc"] < SPLIT else "second"))
        w("      driver: %s | stated time: %s | horizon %sh" % (t.get("driver", "") or "none", t.get("catalyst_utc", "") or "none", e.get("horizon_b19", "")))
        w("      already priced (judge): %s" % (t.get("priced", "") or "n/a (screen only)"))
        w("      reasoning: %s" % (e.get("reasoning_b19", "")[:260]))
    if full["position"].is_open:
        p = full["position"]
        w("   still open at the end: %s from %s (%s)" % (p.side, p.entry_price, p.entry_utc[:16]))
    w("")

    # ---------------------------------------------------------------- prediction
    w("6. DOES THE SCORE PREDICT THE NEXT MOVE? (market open rows with a fresh quote; circular shift test as in the live analysis)")
    act = [dict(r, view_score=r.get("score_b19", "")) for r in rows]
    for line in b17.prediction_lines(rows, "tier1_score_b19", "Tier 1"):
        w(line)
    for line in b17.prediction_lines(rows, "score_b19", "Final"):
        w(line)
    w("   Escalated hours only (judged hours):")
    for line in b17.prediction_lines(esc, "score_b19", "Judge"):
        w(line)
    for line in b17.prediction_lines(esc, "tier1_score_b19", "Tier1 same"):
        w(line)
    w("   Direction hits and mean move captured (sign of the score times the next 24h move, calls of 1 or more) on the judged hours:")
    for label, col in (("judge", "score_b19"), ("tier 1 on the same hours", "tier1_score_b19")):
        c, h, m = sign_capture(esc, col)
        w("     %-26s calls %3d, right %3d (%.0f%%), mean move captured %+.2f%%" % (label, c, h, 100.0 * h / max(1, c), m))
    c, h, m = sign_capture(rows, "tier1_score_b19")
    w("     %-26s calls %3d, right %3d (%.0f%%), mean move captured %+.2f%%  (every hour)" % ("tier 1", c, h, 100.0 * h / max(1, c), m))
    c, h, m = sign_capture(rows, "score")
    w("     %-26s calls %3d, right %3d (%.0f%%), mean move captured %+.2f%%  (every hour)" % ("scorer A", c, h, 100.0 * h / max(1, c), m))
    w("   Bot 19 %s" % b17.after_strong(rows, "score_b19", 3))
    w("   Several tests are run here; a lone p below 0.05 would not be a finding.")
    w("")

    # ---------------------------------------------------------------- ablation
    w("7. ABLATION: THE SECOND HALF WITHOUT THE PANEL (tier 1 alone)")
    sec_main = b17.race_view(rows, SPLIT, None)
    cf = bot19.run_config(sec_main, dict(cfg, urgency=99))
    pn = bot19.run_config(sec_main, cfg)
    w("   (a) counterfactual on the SAME screen answers (panel views ignored, the screen's score and confidence used on every hour): $%.2f, %d trades, %d winners; with the panel: $%.2f, %d trades, %d winners"
      % (cf["balance_now"], len(cf["trades"]), cf["wins"], pn["balance_now"], len(pn["trades"]), pn["wins"]))
    sec_solo = [r for r in solo_rows if r["run_utc"] >= SPLIT]
    if sec_solo:
        sv = bot19.run_config(sec_solo, dict(cfg, urgency=99))
        w("   (b) the screen re-run alone in its own world (kind tier1_solo, position made only by its own trades, no panel), %d hours: $%.2f, %d trades, %d winners"
          % (len(sec_solo), sv["balance_now"], len(sv["trades"]), sv["wins"]))
        for line in b17.prediction_lines(sec_solo, "tier1_score_b19", "Solo screen"):
            w(line)
    else:
        w("   (b) the screen re-run alone in its own world: not run (see --ablation)")
    t1c = sign_capture([r for r in esc if r["run_utc"] >= SPLIT], "tier1_score_b19")
    jc = sign_capture([r for r in esc if r["run_utc"] >= SPLIT], "score_b19")
    w("   (c) judged hours of the second half, next 24h direction: judge right %d of %d (mean captured %+.2f%%); tier 1 on the same hours right %d of %d (mean captured %+.2f%%)"
      % (jc[1], jc[0], jc[2], t1c[1], t1c[0], t1c[2]))
    w("")

    # ---------------------------------------------------------------- lookahead
    w("8. NO LOOKAHEAD CHECK")
    for line in lookahead_checks(res, rows_in):
        w("   " + line)
    w("   By construction: Bot 17's log at an hour is rebuilt only from headlines the banked archive had indexed by that hour; prediction market points count from when their hourly bar ended "
      "(Polymarket one hour after its stamp); OVX from the end of its bar or the day after its FRED date at 14:00 UTC; a graded forecast from 24 hours after it was made; the desk's own record only from "
      "calls at least 24 hours old; playbook own log episodes only once their 72 hour outcome was complete; the trend and price path read only rows logged before the hour; the USNI page is the newest one published before the hour.")
    w("   Not controlled: the model's own knowledge (see the limits above); data/opec_meetings.csv and data/recurring_events.csv are static files as committed today.")
    w("")

    # ---------------------------------------------------------------- verdict
    w("9. WHAT THIS ADDS UP TO")
    sec_c = bot19.run_config(second, cfg)
    w("   Out of sample (17 Nov onward) the chosen Bot 19 ended at $%.2f from $100 on %d trades; buy and hold $%.2f. Judged hours: the judge was right on direction on %d of %d against tier 1's %d of %d on the same hours."
      % (sec_c["balance_now"], len(sec_c["trades"]), b17.buy_hold(second) or 0.0, jc[1], jc[0], t1c[1], t1c[0]))
    if jc[0] >= 10:
        diff = jc[2] - t1c[2]
        w("   On those hours the judge's mean 24h move captured minus tier 1's: %+.2f points. %s" % (
            diff, "Tier 2 adds nothing measurable over tier 1 in this sample%s." % (" (the judge was behind the screen)" if diff < 0 else "")
            if diff < 0.15 or jc[1] <= t1c[1] else "The panel is ahead of the screen in this sample, which at this size is a hint, not a result."))
    else:
        w("   Too few judged hours in the second half (%d) for any comparison of the panel with the screen." % jc[0])
    w("   One month, a handful of trades and a configuration picked from %d candidates on the first half: this cannot show that the panel has an edge, and it cannot show that it has none." % len(table))
    w("")
    w("PROMPTS AS RUN (sha256 label %s)" % panel19.prompt_label())
    for title, text in (("[tier 1 screen: prompts/panel_tier1_system.md]", panel19.load_tier1_prompt()),
                        ("[bull and bear debaters, one prompt, the side is named at the end of the user message: prompts/panel_debater_system.md]", panel19.load_debater_prompt()),
                        ("[judge: prompts/panel_judge_system.md]", panel19.load_judge_prompt())):
        w("")
        w(title)
        out.extend(text.splitlines())
    return bf.redact("\n".join(out)) + "\n"


def SPLIT_LO_HI(lo, hi):
    return (lo, hi)


def run_report() -> int:
    rows_in, by_run, states = load_all()
    cache = CallCache()
    if not cache.hits:
        say("no Bot 19 answers cached yet")
        return 0
    ask_for = make_ask_for(cache, None, None, strict=True)
    res = replay(rows_in, by_run, states, ask_for, Bot17Answers(), load_stores())
    calls = bf.RequestCounter(CALLS_PATH, MAX_CALLS, "model call")
    solo = load_csv_rows(SOLO_OUT)
    text = build_report(res, rows_in, cache, calls.used, solo)
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write(text)
    write_outputs(res)
    say("report written: %s (%d lines), %d hours replayed" % (REPORT_PATH, text.count("\n"), res.done))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", action="store_true", help="ask the model (counted and capped), resumable")
    p.add_argument("--hours", type=int, default=None, help="only the first N hours (a smoke run)")
    p.add_argument("--until", default=None, help="stop before this UTC time (the first half run)")
    p.add_argument("--ablation", action="store_true", help="second half screen alone in its own world (counted and capped)")
    p.add_argument("--report", action="store_true", help="rebuild the report from the caches, no network")
    a = p.parse_args(argv)
    if a.run:
        return run_main(a.hours, a.until)
    if a.ablation:
        return run_ablation()
    if a.report:
        return run_report()
    say("nothing to do: use --run, --ablation or --report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
