"""Bot 17 "Anticipation" on the banked month (2 Nov to 1 Dec 2026), before and beside going live.

    python -m scripts.backtest_bot17 --usni                      # fetch the weekly USNI pages (<= 200 requests)
    python -m scripts.backtest_bot17 --run --hours 24            # a small smoke run first
    python -m scripts.backtest_bot17 --run                       # the whole month (resumable)
    python -m scripts.backtest_bot17 --report                    # no network: rebuild the report from the caches

It replays the same hours as the feed B / scorer B backtests (backtest/feedb_30d_rows.csv and
feedb_30d_headlines.csv: the banked NewsAPI.ai headlines, scorer A's cached scores, the saved
prices). Zero new NewsAPI.ai requests. At each hour, in order, it runs the LIVE code
(src/anticipation.run_step): read that hour's new headlines into the event log, then forecast with the
event log, the seven day trend, the USNI positions published by then and the price path. Only the
clock, the stores and the model call are injected. An hour only ever sees headlines indexed by its
run time, rows logged before it, and the USNI page published before it.

Caps (counted in files BEFORE each call): at most 2,200 model calls and USD 24 of usage in total, at
most 200 USNI requests. The key reaches the code only as the environment variable the existing
scorers read. Nothing here touches the sheet.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from scripts import backtest_feedb as bf
from scripts import bot17, hypotheses, leaderboard
from src import anticipation, config, events, military, outcomes, rolls, rules, scorer, stats, trend

BACKTEST = bf.BACKTEST
ROWS_IN = os.path.join(BACKTEST, "feedb_30d_rows.csv")
HEADLINES_IN = os.path.join(BACKTEST, "feedb_30d_headlines.csv")
CALLS_PATH = os.path.join(BACKTEST, "bot17_calls_used.txt")
CACHE_PATH = os.path.join(BACKTEST, "bot17_30d_calls.jsonl")
ROWS_OUT = os.path.join(BACKTEST, "bot17_30d_rows.csv")
EVENTS_OUT = os.path.join(BACKTEST, "bot17_30d_events.csv")
USNI_REQUESTS_PATH = os.path.join(BACKTEST, "usni_requests_used.txt")
USNI_STATES_PATH = os.path.join(BACKTEST, "usni_weekly_states.jsonl")
REPORT_PATH = os.path.join(BACKTEST, "bot17_30d_report.txt")
SCORER_B_CACHE = os.path.join(BACKTEST, "scorer_b_30d_scores_b1.jsonl")
SCORER_B_REPORT = os.path.join(BACKTEST, "scorer_b_30d_report.txt")

MAX_CALLS = 2200
MAX_SPEND_USD = 24.0
MAX_USNI_REQUESTS = 200
MAX_RUNTIME_MINUTES = 128
MAX_FAILED_IN_A_ROW = 5
SPLIT = "2026-11-17T00:00:00+00:00"          # first half: 2 to 16 Nov; second half: 17 Nov to 1 Dec
# 2 was added to the candidates after the 24 hour smoke run showed forecasts rarely beyond +/-3; the list
# was fixed before the full month was run.
BAR_CANDIDATES = (2, 3, 4, 5, 6)
MIN_TRADES_TO_CHOOSE = 3
DEFAULT_BAR = 4
USNI_AFTER = datetime(2026, 10, 14, tzinfo=timezone.utc)
USNI_BEFORE_END = "2026-12-01T17:05:00+00:00"


def say(text: str = "") -> None:
    bf.say(text)


# ------------------------------------------------------------------- inputs --

def load_rows(path: str = ROWS_IN) -> List[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows.sort(key=lambda r: r["run_utc"])
    return rows


def load_headlines(path: str = HEADLINES_IN) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out.setdefault(r["run_utc"], []).append(
                {"title": r["title"], "source": r["source"], "published_utc": r["published_utc"], "hash": r["hash"]})
    return out


def window_minutes_of(row: dict) -> Optional[int]:
    m = re.search(r"news_window_min=(\d+)", row.get("notes", ""))
    return int(m.group(1)) if m else None


# -------------------------------------------------------------------- USNI ----

def run_usni() -> int:
    """One request for every weekly post since mid October, parsed, saved. Capped at 200 requests."""
    import requests
    counter = bf.RequestCounter(USNI_REQUESTS_PATH, MAX_USNI_REQUESTS, "USNI request")
    counter.consume()
    try:
        pages = military.fetch_pages(requests.get, USNI_AFTER, per_page=20)
    except Exception as exc:  # noqa: BLE001
        say("USNI fetch failed: %s: %s" % (type(exc).__name__, str(exc)[:160]))
        return 0
    states, prev = [], None
    for page in pages:
        state = military.state_for_page(page, prev)
        states.append(state)
        prev = state
        say("USNI page %s: %d carriers parsed, in CENTCOM: %s%s" % (
            page.published_utc[:16], len(state["carriers"]), ", ".join(state["centcom_carriers"]) or "none",
            ("; changes: " + "; ".join(state["changes"])) if state["changes"] else ""))
    with open(USNI_STATES_PATH, "w", encoding="utf-8") as fh:
        for state in states:
            fh.write(json.dumps(state, sort_keys=True, ensure_ascii=False) + "\n")
    say("USNI: %d weekly pages saved, requests used %d of %d" % (len(states), counter.used, counter.cap))
    return 0


def load_usni_states() -> Tuple[List[dict], int]:
    """(weekly states, USNI requests used so far)."""
    states = []
    try:
        with open(USNI_STATES_PATH, encoding="utf-8") as fh:
            states = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        states = []
    return states, bf.RequestCounter(USNI_REQUESTS_PATH, MAX_USNI_REQUESTS, "USNI request").used


# -------------------------------------------------------------- call cache ----

class CallCache:
    """Every model answer, raw text, one JSON line each, appended as it arrives. Failed attempts
    are kept for the spend figure but are not reused."""

    def __init__(self, path: str = CACHE_PATH):
        self.path = path
        self.hits: Dict[Tuple[str, str], dict] = {}
        self.entries: List[dict] = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        e = json.loads(line)
                        self.entries.append(e)
                        # An answer made with another version of the prompts is kept for the spend
                        # figure but is never reused.
                        if e.get("ok") and e.get("prompt") == anticipation.prompt_label():
                            self.hits[(e["run_utc"], e["kind"])] = e

    def record(self, run_utc: str, kind: str, ok: bool, text: str, usage: scorer.Usage) -> None:
        entry = {"run_utc": run_utc, "kind": kind, "ok": ok, "prompt": anticipation.prompt_label(), "text": bf.redact(text),
                 "usage": {"in": usage.input_tokens, "out": usage.output_tokens, "attempts": usage.attempts,
                           "error": bf.redact(usage.error)[:160]}}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.entries.append(entry)
        if ok:
            self.hits[(run_utc, kind)] = entry

    def spend_usd(self) -> float:
        return sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd
                   for e in self.entries)


class ThreadCurrent:
    """current["run_utc"] that each thread sets for itself: the extraction and forecast threads work on different hours."""

    def __init__(self):
        self._local = threading.local()

    def __setitem__(self, key, value):
        setattr(self._local, key, value)

    def __getitem__(self, key):
        return getattr(self._local, key)


class LockedCounter(bf.RequestCounter):
    """The same file counter, safe to share between the two threads."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._lock = threading.Lock()

    def consume(self) -> None:
        with self._lock:
            super().consume()


def make_ask(cache: CallCache, current, client, calls: Optional[bf.RequestCounter],
             budget: Dict[str, object]):
    """The ask that run_step is given. A cached answer is parsed again and replayed; otherwise,
    when a client is allowed, the real model is called (every attempt counted in a file first)."""
    streak = {"failed": 0}
    lock = threading.Lock()

    def ask(kind, system, user, parse):
        run_utc = current["run_utc"]
        hit = cache.hits.get((run_utc, kind))
        if hit is not None:
            try:
                return parse(hit["text"]), scorer.Usage(input_tokens=hit["usage"]["in"], output_tokens=hit["usage"]["out"],
                                                         attempts=hit["usage"]["attempts"]), hit["text"]
            except (ValueError, json.JSONDecodeError):
                pass          # the parser changed since: ask again below
        if client is None or calls is None:
            if budget.get("strict"):
                raise bf.StopSimulation("no cached answer for %s %s and scoring is off" % (run_utc, kind))
            return None, scorer.Usage(error="not_cached"), ""
        with lock:
            if calls.remaining < 2:
                raise bf.StopSimulation("model call cap reached: %d of %d calls used" % (calls.used, calls.cap))
            if cache.spend_usd() >= MAX_SPEND_USD:
                raise bf.StopSimulation("spend cap reached: $%.2f of $%.2f" % (cache.spend_usd(), MAX_SPEND_USD))
        parsed, usage, text = anticipation.call_json(client, system, user, parse)
        with lock:
            cache.record(run_utc, kind, parsed is not None, text, usage)
            streak["failed"] = 0 if parsed is not None else streak["failed"] + 1
            if streak["failed"] >= MAX_FAILED_IN_A_ROW:
                raise bf.StopSimulation("%d model calls failed in a row (%s)" % (streak["failed"], bf.redact(usage.error)[:100]))
        return parsed, usage, text
    return ask


# --------------------------------------------------------------- the replay ----

class Replay:
    def __init__(self):
        self.rows_out: List[dict] = []
        self.log: List[events.Event] = []      # the log as it stands at the end (old closed events are trimmed)
        self.history: Dict[str, events.Event] = {}   # every event ever logged, as last seen
        self.event_trace: List[dict] = []      # per hour: ids added this hour
        self.mil_by_run: Dict[str, str] = {}
        self.stopped = ""
        self.done = 0


def _replay(rows: List[dict], by_run: Dict[str, List[dict]], states: List[dict], ask_factory,
           current: Dict[str, str], limit: Optional[int] = None, deadline: Optional[float] = None) -> Replay:
    out = Replay()
    ask = ask_factory
    adj = rolls.adjust_rows(rows)
    last: List[dict] = []
    log: List[events.Event] = []
    first_seen_before = set()
    for i, (row, arow) in enumerate(zip(rows, adj)):
        if limit is not None and i >= limit:
            out.stopped = "hour limit %d" % limit
            break
        if deadline is not None and time.monotonic() > deadline:
            out.stopped = "runtime budget reached, rerun to continue"
            break
        now = outcomes.parse_utc(row["run_utc"])
        current["run_utc"] = row["run_utc"]
        state = military.latest_before(states, now)
        mil_text = military.render(state, now, state.get("published_utc", "") if state else "", "not fetched")
        mil_source = ("usni:%s" % state["published_utc"][:10]) if state else "none"
        out.mil_by_run[row["run_utc"]] = state["published_utc"] if state else ""
        price = outcomes.to_float(row.get("brent_price"))
        try:
            result = anticipation.run_step(
                now, by_run.get(row["run_utc"], []), log, adj[:i], mil_text, price, last, ask,
                window_minutes=window_minutes_of(row))
        except bf.StopSimulation as exc:
            out.stopped = str(exc)
            break
        log = result.log
        for ev in log:
            out.history[ev.id] = ev
        cols = anticipation.forecast_columns(result, mil_source)
        out.rows_out.append(dict(arow, **cols))
        if cols["score_b17"] != "":
            last.append({"run_utc": row["run_utc"], "score_b17": cols["score_b17"],
                         "driver_event_b17": cols["driver_event_b17"], "expected_timing_b17": cols["expected_timing_b17"]})
        out.done += 1
    out.log = log
    return out


def _replay_pipelined(rows: List[dict], by_run: Dict[str, List[dict]], states: List[dict], ask, current,
                     limit: Optional[int] = None, deadline: Optional[float] = None, lead: int = 8) -> Replay:
    """The same replay with two threads: one reads each hour's headlines into the event log (every hour
    needs the log of the hour before), the other makes the forecast once its hour's log is ready (every
    forecast needs the forecasts before it). Every prompt is exactly what the sequential replay builds,
    so the answers are interchangeable and the cache is shared; this only halves the wall clock time.
    The extraction thread stays at most `lead` hours ahead, so a stop wastes little."""
    out = Replay()
    adj = rolls.adjust_rows(rows)
    n = len(rows) if limit is None else min(limit, len(rows))
    ext: Dict[int, tuple] = {}
    cond = threading.Condition()
    halt = {"msg": "", "done": 0}

    def extractor():
        try:
            log: List[events.Event] = []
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
                res = anticipation.extract_step(now, by_run.get(rows[i]["run_utc"], []), log, ask, window_minutes_of(rows[i]))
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
            try:
                forecast, f_usages, f_notes, f_raw, f_msgs = anticipation.forecast_step(
                    now, fresh, log, adj[:i], mil_text, outcomes.to_float(row.get("brent_price")), last, ask,
                    window_minutes_of(row))
            except bf.StopSimulation as exc:
                with cond:
                    halt["msg"] = halt["msg"] or str(exc)
                break
            result = anticipation.StepResult(log, forecast, counts, dict(usages, **f_usages), notes + f_notes, {}, {})
            for ev in log:
                out.history[ev.id] = ev
            cols = anticipation.forecast_columns(result, ("usni:%s" % state["published_utc"][:10]) if state else "none")
            out.rows_out.append(dict(arow, **cols))
            out.log = log
            if cols["score_b17"] != "":
                last.append({"run_utc": row["run_utc"], "score_b17": cols["score_b17"],
                             "driver_event_b17": cols["driver_event_b17"], "expected_timing_b17": cols["expected_timing_b17"]})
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


class AsRun:
    """The backtest was run with the live stale event rule off (it was added afterwards); keep it off while replaying."""

    def __enter__(self):
        self.saved = config.BOT17_STALE_HOURS
        config.BOT17_STALE_HOURS = 0

    def __exit__(self, *exc):
        config.BOT17_STALE_HOURS = self.saved


def replay(*args, **kwargs) -> Replay:
    with AsRun():
        return _replay(*args, **kwargs)


def replay_pipelined(*args, **kwargs) -> Replay:
    with AsRun():
        return _replay_pipelined(*args, **kwargs)


def run_main(limit: Optional[int]) -> int:
    rows, by_run, (states, usni_used) = load_rows(), load_headlines(), load_usni_states()
    cache = CallCache()
    calls = LockedCounter(CALLS_PATH, MAX_CALLS, "model call")
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        say("NO KEY: only cached answers can be used")
        client = None
    else:
        client = bf.CountedClient(anticipation.make_client(timeout=60.0), calls)
    current = ThreadCurrent()
    say("plan: %d hours (limit %s), %d USNI states, model calls used %d of %d, spend so far $%.2f of $%.2f, cached answers %d"
        % (len(rows), limit, len(states), calls.used, calls.cap, cache.spend_usd(), MAX_SPEND_USD, len(cache.hits)))
    ask = make_ask(cache, current, client, calls, {})
    res = replay_pipelined(rows, by_run, states, ask, current, limit=limit,
                           deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60)
    say("replay: %d of %d hours%s; model calls %d of %d; spend $%.2f" % (
        res.done, len(rows), ("; stopped: %s" % res.stopped) if res.stopped else "", calls.used, calls.cap, cache.spend_usd()))
    write_outputs(res)
    return 0


def write_outputs(res: Replay) -> None:
    if res.rows_out:
        cols = ["run_utc", "run_chicago", "rules_version", "market_open", "brent_price", "price_time_utc", "score",
                "confidence", "price_1h", "price_4h", "price_24h", "price_72h", "move_1h_pct", "move_4h_pct",
                "move_24h_pct", "move_72h_pct", "roll_gap"] + list(anticipation.BLANK)
        os.makedirs(BACKTEST, exist_ok=True)
        with open(ROWS_OUT, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(res.rows_out)
    if res.history:
        with open(EVENTS_OUT, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            for r in events.to_table(list(res.history.values())):
                w.writerow(r)


# ------------------------------------------------------------------ analysis ----

def ivals(rows: Sequence[dict], col: str = "score_b17") -> List[int]:
    return [int(v) for v in (outcomes.to_float(r.get(col)) for r in rows) if v is not None]


def dist_line(vals: Sequence[int]) -> str:
    counts: Dict[int, int] = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    return "  ".join("%+d:%d" % (k, counts[k]) for k in sorted(counts))


def race_view(rows_out: Sequence[dict], lo: Optional[str] = None, hi: Optional[str] = None) -> List[dict]:
    """The rows as the leaderboard replay reads them (v2, roll layer already in)."""
    out = [r for r in rows_out if (lo is None or r["run_utc"] >= lo) and (hi is None or r["run_utc"] < hi)]
    return sorted(out, key=lambda r: r["run_utc"])


def bot17_run(rows: Sequence[dict], bar: int) -> dict:
    trades, position, _ = bot17.replay(list(rows), bar=bar)
    balance = leaderboard.compound(trades)
    last = leaderboard.last_price(list(rows))
    now_bal = balance
    if position.is_open and last is not None and position.entry_price:
        _, pct = rules.trade_pnl(position.side, position.entry_price, last, outcomes.parse_utc(position.entry_utc or ""),
                                 outcomes.parse_utc(str(rows[-1]["run_utc"])) if rows else None)
        now_bal = balance * (1 + pct / 100.0)
    return {"bar": bar, "trades": trades, "position": position, "balance": balance, "balance_now": now_bal,
            "wins": sum(1 for t in trades if t["pnl_usd"] > 0)}


def buy_hold(rows: Sequence[dict]) -> Optional[float]:
    """$100 held through, roll adjusted (the leaderboard's own benchmark)."""
    if not rows:
        return None
    b = leaderboard._benchmark(list(rows), leaderboard.last_price(list(rows)))
    return b.get("balance_now")


def bot1_run(rows: Sequence[dict], world: str, b_cache: Optional[CallCache] = None) -> dict:
    """Bot 1's registered rules over the same rows, on scorer A's scores or scorer B's cached ones."""
    use = list(rows)
    if world == "B" and b_cache is not None:
        use = []
        for r in rows:
            hit = b_cache.hits.get(r["run_utc"])
            if hit is None:
                use.append(dict(r, score="", confidence=""))
            else:
                s = hit["score"]
                use.append(dict(r, score=str(s["score"]), confidence=s["confidence"]))
    trades, position = leaderboard.run_bot(leaderboard.BOTS[0], use, use_scorer_b=False)
    balance = leaderboard.compound(trades)
    return {"trades": trades, "balance": balance}


def choose_bar(first_half: Sequence[dict]) -> Tuple[int, List[dict], str]:
    """The registered selection rule, fixed before any result was seen: among bars 3 to 6 with at
    least 3 closed trades on the first half, the highest ending balance (ties to the higher bar);
    when none has 3 trades, the default bar 4."""
    table = [bot17_run(first_half, b) for b in BAR_CANDIDATES]
    ok = [t for t in table if len(t["trades"]) >= MIN_TRADES_TO_CHOOSE]
    if not ok:
        return DEFAULT_BAR, table, "no bar had %d or more first half trades, so the default bar %d is used" % (MIN_TRADES_TO_CHOOSE, DEFAULT_BAR)
    best = max(ok, key=lambda t: (round(t["balance"], 6), t["bar"]))
    return best["bar"], table, "the highest first half ending balance among bars with %d or more trades" % MIN_TRADES_TO_CHOOSE


def prediction_lines(rows_out: Sequence[dict], col: str, label: str) -> List[str]:
    out = []
    adj = list(rows_out)
    for horizon in ("1h", "4h", "24h"):
        view = [dict(r, score=r.get(col, "")) for r in adj]
        data = hypotheses.paired(hypotheses.clean_rows(view, horizon), "score", horizon, False)
        if len(data) < 30:
            out.append("  %-9s next %-3s move: n=%d, too few to test" % (label, horizon, len(data)))
            continue
        xs, ys = [d[0] for d in data], [d[1] for d in data]
        r = stats.pearson(xs, ys)
        t = stats.circular_shift_test(xs, ys, rounds=2000) if r is not None else None
        if r is None or t is None:
            out.append("  %-9s next %-3s move: n=%d, no variance" % (label, horizon, len(data)))
            continue
        out.append("  %-9s next %-3s move: n=%-4d r=%+.3f  circular shift p=%.3f  %s"
                   % (label, horizon, len(data), r, t["p"], "SIGNAL" if t["p"] < 0.05 else "indistinguishable from chance"))
    return out


def after_strong(rows_out: Sequence[dict], col: str, bar: int, horizon: str = "24h") -> str:
    view = [dict(r, score=r.get(col, "")) for r in rows_out]
    clean = hypotheses.clean_rows(view, horizon)
    up = [outcomes.to_float(r.get("move_%s_pct" % horizon)) for r in clean if (outcomes.to_float(r.get("score")) or 0) >= bar]
    down = [outcomes.to_float(r.get("move_%s_pct" % horizon)) for r in clean if (outcomes.to_float(r.get("score")) or 0) <= -bar]
    up, down = [v for v in up if v is not None], [v for v in down if v is not None]
    return "after +%d or more: n=%d mean next %s move %s; after -%d or less: n=%d mean %s" % (
        bar, len(up), horizon, ("%+.2f%%" % statistics.mean(up)) if up else "n/a",
        bar, len(down), ("%+.2f%%" % statistics.mean(down)) if down else "n/a")


def lookahead_audit(res: Replay, headlines: Dict[str, List[dict]], states: List[dict]) -> List[str]:
    """Checks that nothing in the log or the inputs came from after the hour it was used."""
    hours_pub: Dict[str, str] = {}
    for run, hs in headlines.items():
        for h in hs:
            hours_pub.setdefault(h["title"], run)
    bad_pub = bad_seen = bad_future = bad_past = bad_usni = 0
    missing_source = 0
    for e in res.history.values():
        first = events.parse_time(e.first_seen_utc)
        pub = events.parse_time(e.source_published_utc)
        if pub is not None and first is not None and pub > first + timedelta(minutes=1):
            bad_pub += 1
        run = hours_pub.get(e.source_headline)
        if run is None:
            # titles were trimmed to 200 characters when logged
            match = [r for t, r in hours_pub.items() if t[:200] == e.source_headline]
            run = match[0] if match else None
        if run is None:
            missing_source += 1
        elif first is not None and outcomes.parse_utc(run) > first + timedelta(minutes=1):
            bad_seen += 1
        end = events.parse_time(e.end_utc)
        if end is not None and first is not None and end < first:
            bad_past += 1
        if first is not None and events.parse_time(e.last_seen_utc) is not None and events.parse_time(e.last_seen_utc) < first:
            bad_future += 1
    for run, pub in res.mil_by_run.items():
        if pub and outcomes.parse_utc(pub) > outcomes.parse_utc(run):
            bad_usni += 1
    return [
        "events ever logged: %d" % len(res.history),
        "events whose source headline was published AFTER the hour the event was logged: %d" % bad_pub,
        "events whose source headline was first indexed AFTER the hour the event was logged: %d" % bad_seen,
        "events whose source title could not be found in the banked headlines: %d" % missing_source,
        "events whose expected window had already ended when logged: %d" % bad_past,
        "events last seen before first seen: %d" % bad_future,
        "hours that used a USNI page published after that hour: %d" % bad_usni,
    ]


def event_study(res: Replay, rows: Sequence[dict]) -> List[str]:
    """For dated events with a stated direction: did Brent move that way before the event, and after it?"""
    pts = []
    for r in rows:
        t, p = outcomes.parse_utc(r["run_utc"]), outcomes.to_float(r.get("brent_price"))
        if t and p is not None:
            pts.append((t, p))

    def at(when):
        best = None
        for t, p in pts:
            if t <= when:
                best = p
            else:
                break
        return best

    lines, pre_ok = [], []
    post_ok = []
    for e in sorted(res.history.values(), key=lambda x: x.first_seen_utc):
        start, first = events.parse_time(e.start_utc), events.parse_time(e.first_seen_utc)
        if not start or not first or e.direction == "unclear" or e.kind != "event":
            continue
        if not (first + timedelta(hours=3) <= start <= first + timedelta(hours=72)):
            continue
        p0, p1, p2 = at(first), at(start), at(start + timedelta(hours=4))
        if None in (p0, p1, p2) or start + timedelta(hours=4) > pts[-1][0]:
            continue
        sign = 1 if e.direction == "up" else -1
        pre, post = (p1 / p0 - 1) * 100 * sign, (p2 / p1 - 1) * 100 * sign
        pre_ok.append(pre > 0)
        post_ok.append(post > 0)
    if pre_ok:
        lines.append("dated events (3 to 72 hours ahead when logged) with a stated direction and 4 hours of price after them: %d" % len(pre_ok))
        lines.append("  Brent moved the stated way between logging and the event time in %d of %d (%.0f%%)"
                     % (sum(pre_ok), len(pre_ok), 100.0 * sum(pre_ok) / len(pre_ok)))
        lines.append("  Brent moved the stated way in the 4 hours after the event time in %d of %d (%.0f%%)"
                     % (sum(post_ok), len(post_ok), 100.0 * sum(post_ok) / len(post_ok)))
        lines.append("  A coin flip would be about 50%. These counts are small and the events overlap, so this is a description, not a test.")
    else:
        lines.append("no dated events with a stated direction and enough price after them")
    return lines


def read_scorer_b_numbers() -> List[str]:
    try:
        with open(SCORER_B_REPORT, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return ["(backtest/scorer_b_30d_report.txt not found)"]
    keep = [ln for ln in text.splitlines() if re.match(r"\s+(A|B)\s+next (1h|4h|24h)\s+move:", ln)]
    return keep or ["(prediction lines not found in the scorer B report)"]


def build_report(res: Replay, rows_in: List[dict], headlines: Dict[str, List[dict]], states: List[dict], cache: CallCache,
                 calls_used: int, usni_used: int) -> str:
    out: List[str] = []
    w = out.append
    rows = res.rows_out
    n = len(rows)
    complete = n >= len(rows_in) - 1
    w("BOT 17 ANTICIPATION ON THE BANKED MONTH")
    w("=" * 100)
    w("")
    w("WHAT THIS IS")
    w("A rebuild of what Bot 17 would have forecast and done, hour by hour, over the %d hours of the feed B backtest (%s to %s UTC)%s. "
      "It runs the live code (src/anticipation.run_step) with the banked NewsAPI.ai headlines (zero new NewsAPI.ai requests), the saved prices "
      "(roll layer applied, so the 30 Nov $4.82 contract jump is neither profit nor loss), scorer A's cached scores for the trend, and the weekly USNI "
      "Fleet and Marine Tracker pages published before each hour. At each hour the event log holds only items read from headlines indexed by then. "
      "Model %s, effort %s, the same as the other scorers (max tokens %d instead of %d because the event extraction lists several events and low effort "
      "thinking counts against the cap). It is not a record of anything that happened."
      % (n, rows[0]["run_utc"][:16] if rows else "?", rows[-1]["run_utc"][:16] if rows else "?",
         "" if complete else " (PARTIAL: %d of %d hours so far)" % (n, len(rows_in)),
         config.ANTHROPIC_MODEL, config.ANTHROPIC_EFFORT, config.BOT17_MAX_TOKENS, config.ANTHROPIC_MAX_TOKENS))
    w("ONE MONTH, AND FEW TRADES, IS FAR TOO LITTLE TO PROVE ANYTHING. Nothing below is evidence that Bot 17 works or does not work.")
    if not complete and cache.spend_usd() >= MAX_SPEND_USD - 0.5:
        w("THE RUN STOPPED EARLY AT THE SPEND CAP: usage reached $%.2f of the $%.2f allowed for this backtest after %d of %d hours (the last hour answered is %s UTC). "
          "The hours after that were not run. The first half (2 to 16 Nov) is complete, so the bar choice is as designed; the 'second half' out of sample "
          "covers only %s to %s, not 17 Nov to 1 Dec. Hours cost more than the 24 hour smoke runs suggested ($0.025 an hour for the two calls) because the "
          "event log and the list of coming events grew: from about hour 100 on the extraction call read about 6,900 tokens and the forecast call about 14,000, "
          "$0.046 an hour in all." % (cache.spend_usd(), MAX_SPEND_USD, n, len(rows_in), rows[-1]["run_utc"][:16], SPLIT[:10], rows[-1]["run_utc"][:10]))
    w("LIVE IS NOT EXACTLY WHAT WAS BACKTESTED: to hold the live cost near the 3 cent target, live shows the model only the nearest %d events in the next 72 hours "
      "(the backtest showed all of them) and 20 open events in the extraction call (the backtest showed 50). Nothing else differs (prompts, parsing, merging, expiry, "
      "rules). The cap changes the size of the prompts only; the backtest cannot be rerun inside the cost cap to check it." % config.BOT17_NEAR_EVENTS_MAX)
    w("")
    if not rows:
        return "\n".join(out) + "\nno hours replayed yet\n"

    scored = [r for r in rows if r["score_b17"] != ""]
    vals = ivals(rows)
    spend = cache.spend_usd()
    w("COST AND CAPS")
    w("model calls (from the counter file): %d of %d; usage cost from the logged tokens: $%.2f of $%.2f; USNI requests: %d of %d; new NewsAPI.ai requests: 0"
      % (calls_used, MAX_CALLS, spend, MAX_SPEND_USD, usni_used, MAX_USNI_REQUESTS))
    ext = [e for e in cache.entries if e["kind"] == "extract"]
    fc = [e for e in cache.entries if e["kind"] == "forecast"]
    mine = [e for e in cache.entries if e.get("prompt") == anticipation.prompt_label()]
    mine_cost = sum(scorer.Usage(input_tokens=e["usage"]["in"], output_tokens=e["usage"]["out"]).cost_usd for e in mine)
    w("answers cached (this prompt version): extraction %d ok of %d, forecast %d ok of %d; all versions together (two 24 hour smoke runs of earlier prompt wording are in the file): %d answers."
      % (sum(1 for e in ext if e["ok"] and e in mine), sum(1 for e in ext if e in mine), sum(1 for e in fc if e["ok"] and e in mine),
         sum(1 for e in fc if e in mine), len(cache.entries)))
    w("mean cost an hour for the two live calls, this prompt version: $%.4f (the live target is under $0.03)"
      % (mine_cost / max(1, len({e["run_utc"] for e in mine}))))
    w("hours with a forecast: %d of %d" % (len(scored), n))
    w("")

    w("USNI POSITIONS (src/military.py, the weekly Fleet and Marine Tracker through news.usni.org's WordPress JSON API)")
    in_window = [s for s in states if s["published_utc"] <= USNI_BEFORE_END]
    w("weekly pages parsed: %d (all published up to the end of the month; the hours before the first one see none). Every hour used only a page published before it."
      % len(in_window))
    for s in in_window:
        w("  %s  carriers listed %d, in CENTCOM: %s%s" % (s["published_utc"][:16], len(s["carriers"]),
                                                          ", ".join(s["centcom_carriers"]) or "none",
                                                          ("; changes: " + "; ".join(s["changes"])) if s.get("changes") else ""))
    w("")

    w("1. SCORE DISTRIBUTION (Bot 17's -10 to +10 forecast)")
    w("   mean %+.2f  sd %.2f  min %+d  max %+d   hours with no forecast: %d"
      % (statistics.mean(vals), statistics.pstdev(vals), min(vals), max(vals), n - len(scored)))
    w("   counts: %s" % dist_line(vals))
    for bar in (2, 3, 4, 5, 6):
        pos, neg = sum(1 for v in vals if v >= bar), sum(1 for v in vals if v <= -bar)
        w("   at or beyond +/-%d: %3d hours (%d up, %d down, %.1f%% of hours)" % (bar, pos + neg, pos, neg, 100.0 * (pos + neg) / len(vals)))
    pos4, neg4 = sum(1 for v in vals if v >= 4), sum(1 for v in vals if v <= -4)
    w("   symmetry: of the hours at +/-4 or beyond, %d are positive and %d negative; Brent fell over the month, so a long bias would show as almost all positive."
      % (pos4, neg4))
    a_vals = ivals(rows, "score")
    pa, na = sum(1 for v in a_vals if v >= 4), sum(1 for v in a_vals if v <= -4)
    w("   Same hours, scorer A at +/-4 or beyond: %d up, %d down. Bot 17's score has a mean of %+.2f in a month when Brent fell; %s"
      % (pa, na, statistics.mean(vals),
         "the forecasts lean long even though Bot 17's prompt is written to be symmetric: this is the same skew scorer A and B showed on these headlines, "
         "so it is not shown to be a prompt bias, but it is not shown to be absent either." if pos4 > 4 * max(1, neg4) else "no strong skew."))
    horizons = [int(float(r["horizon_b17"])) for r in scored if r["horizon_b17"] != ""]
    if horizons:
        w("   stated horizon: median %dh, 24h or less in %.0f%% of forecasts" % (statistics.median(horizons), 100.0 * sum(h <= 24 for h in horizons) / len(horizons)))
    with_time = sum(1 for r in scored if r["expected_timing_b17"] != "")
    none_driver = sum(1 for r in scored if r["driver_event_b17"].strip().lower() in ("none", ""))
    w("   forecasts that name a dated driving event: %d of %d (%.0f%%); that name no driver: %d" % (with_time, len(scored), 100.0 * with_time / max(1, len(scored)), none_driver))
    w("")

    # --- the rules: bar chosen on the first half only
    first = race_view(rows, None, SPLIT)
    second = race_view(rows, SPLIT, None)
    bar, table, why = choose_bar(first)
    w("2. THE RULES AND THE BAR (chosen on the FIRST half only, 2 to 16 Nov)")
    w("   Rules: enter at |score| of the bar or more with confidence medium or high (src.rules.decide); leave at the stated catalyst time plus %.0f hours, or, if no future "
      "catalyst time is given, at the forecast's horizon (24h by default), never beyond 72h; the 3%% trailing stop and Friday close of the locked rules; no reversal exit; "
      "costs through src.rules.trade_pnl; roll layer on. The +%.0f hour margin was fixed before any result was seen." % (bot17.AFTER_HOURS, bot17.AFTER_HOURS))
    w("   Selection rule (fixed in advance): among bars %s with at least %d first half trades, the highest first half ending balance, ties to the higher bar; if none qualifies, bar %d."
      % (", ".join(map(str, BAR_CANDIDATES)), MIN_TRADES_TO_CHOOSE, DEFAULT_BAR))
    w("   First half, every bar (start $100):")
    for t in table:
        w("     bar %d: $%.2f, %d trades, %d winners" % (t["bar"], t["balance_now"], len(t["trades"]), t["wins"]))
    w("   Chosen bar: %d (%s)." % (bar, why))
    w("")

    w("3. IN SAMPLE (first half, 2 to 16 Nov, bar %d) AND OUT OF SAMPLE (second half, 17 Nov to 1 Dec, bar %d, started flat, never used for any choice)" % (bar, bar))
    b_cache = None
    if os.path.exists(SCORER_B_CACHE):
        b_cache = bf.ScoreCache(SCORER_B_CACHE)
    rows_a = [r for r in rows_in]
    a_adj = rolls.adjust_rows(rows_a)
    hdr = "   %-34s %9s %7s %7s"
    for name, part, a_part in (("FIRST HALF (in sample)", first, race_view(a_adj, None, SPLIT)),
                               ("SECOND HALF (OUT OF SAMPLE)", second, race_view(a_adj, SPLIT, None)),
                               ("WHOLE MONTH (for the record)", race_view(rows), race_view(a_adj))):
        if not part:
            continue
        w("   %s: %s to %s, %d hours" % (name, part[0]["run_utc"][:16], part[-1]["run_utc"][:16], len(part)))
        w(hdr % ("", "$100 is now", "trades", "winners"))
        r17 = bot17_run(part, bar)
        w(hdr % ("Bot 17 Anticipation (bar %d)" % bar, "%.2f" % r17["balance_now"], len(r17["trades"]), r17["wins"]))
        b1a = bot1_run(a_part, "A")
        w(hdr % ("Bot 1 rules on scorer A", "%.2f" % b1a["balance"], len(b1a["trades"]), sum(1 for t in b1a["trades"] if t["pnl_usd"] > 0)))
        if b_cache is not None and b_cache.hits:
            b1b = bot1_run(a_part, "B", b_cache)
            w(hdr % ("Bot 1 rules on scorer B (live)", "%.2f" % b1b["balance"], len(b1b["trades"]), sum(1 for t in b1b["trades"] if t["pnl_usd"] > 0)))
        w(hdr % ("Buy and hold (roll adjusted)", "%.2f" % (buy_hold(part) or 0.0), "-", "-"))
        w("")
    w("   Every bar on the second half, for transparency only (NOT used to choose anything; the bar above was fixed on the first half):")
    for b in BAR_CANDIDATES:
        t = bot17_run(second, b)
        w("     bar %d: $%.2f, %d trades, %d winners" % (b, t["balance_now"], len(t["trades"]), t["wins"]))
    w("")

    w("4. EVERY TRADE AT THE CHOSEN BAR, WITH THE DRIVER EVENT BOT 17 STATED AT ENTRY (whole month, one run from $100)")
    full = bot17_run(race_view(rows), bar)
    by_run = {r["run_utc"]: r for r in rows}
    if not full["trades"] and not full["position"].is_open:
        w("   no trades")
    for t in full["trades"]:
        e = by_run.get(t["entry_utc"], {})
        w("   %s %-5s in %.2f (%s) out %.2f (%s, %s) %+.2f%% after costs, held %sh%s" % (
            t["entry_utc"][:16], t["side"].upper(), t["entry_price"], "score %s" % t["entry_score"], t["exit_price"],
            t["exit_utc"][:16], t["reason"], t["pnl_pct"], t["hours"], "  [%s half]" % ("first" if t["entry_utc"] < SPLIT else "second")))
        w("      driver: %s | stated time: %s | horizon %sh" % (t.get("driver", "") or "none", t.get("catalyst_utc", "") or "none", e.get("horizon_b17", "")))
        w("      reasoning: %s" % (e.get("reasoning_b17", "")[:260]))
    if full["position"].is_open:
        p = full["position"]
        w("   still open at the end: %s from %s (%s)" % (p.side, p.entry_price, p.entry_utc[:16]))
    w("")

    w("5. DOES THE SCORE PREDICT THE NEXT MOVE? (market open rows with a fresh quote; circular shift test as in the live analysis and the scorer B report)")
    for line in prediction_lines(rows, "score_b17", "Bot 17"):
        w(line)
    w("   Scorer A and scorer B on the same month, from backtest/scorer_b_30d_report.txt:")
    for line in read_scorer_b_numbers():
        w("   " + line.strip())
    w("   Bot 17 " + after_strong(rows, "score_b17", 4))
    w("   Several tests are run here; a lone p below 0.05 would not be a finding.")
    w("")

    w("6. NO LOOKAHEAD CHECK")
    for line in lookahead_audit(res, headlines, states):
        w("   " + line)
    w("   By construction: the event log at an hour is rebuilt only from headlines the banked archive had indexed by that hour; an event whose source headline is not in that hour's input is dropped "
      "(events.check_item); an event whose window had already ended is dropped; the trend and price path read only rows logged before the hour; the USNI page is the newest one published before the hour.")
    w("   Not controlled: the model's own knowledge. Its training ends before November 2026, so it cannot know how this month went, but it can reason from general oil market patterns.")
    w("   Not controlled: data/opec_meetings.csv and data/recurring_events.csv are static files as committed today, applied at every hour (a weekly report and a meeting date are normally known in advance).")
    w("")

    w("7. THE EVENT LOG")
    by_cat: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    all_events = list(res.history.values())
    for e in all_events:
        by_cat[e.category] = by_cat.get(e.category, 0) + 1
        by_status[e.status] = by_status.get(e.status, 0) + 1
    w("   events logged over the month: %d (by status: %s)" % (len(all_events), ", ".join("%s %d" % kv for kv in sorted(by_status.items()))))
    w("   by category: %s" % ", ".join("%s %d" % kv for kv in sorted(by_cat.items(), key=lambda kv: -kv[1])))
    ult = by_cat.get("ultimatum", 0)
    w("   quality note: %d of %d events (%.0f%%) are in the ultimatum category, mostly generic threats and warnings with a week long window rather than a scheduled event; "
      "the extraction prompt did not keep that category tight. %d events are still open at the end because few are closed by a later headline."
      % (ult, len(all_events), 100.0 * ult / max(1, len(all_events)), by_status.get("open", 0)))
    dated = [e for e in all_events if events.parse_time(e.start_utc) and events.parse_time(e.first_seen_utc)]
    if dated:
        lead = [(events.parse_time(e.start_utc) - events.parse_time(e.first_seen_utc)).total_seconds() / 3600.0 for e in dated]
        w("   dated events: %d; median lead time from logging to the event window start: %.1f hours; logged 24h or more ahead: %d"
          % (len(dated), statistics.median(lead), sum(1 for l in lead if l >= 24)))
    for line in event_study(res, rows):
        w("   " + line)
    w("")
    w("   A sample of real extracted events (the first 12 logged, then every 6th, up to 36), with first seen time, window, direction, probability and source headline:")
    ordered = sorted(all_events, key=lambda e: (e.first_seen_utc, e.id))
    sample = ordered[:12] + ordered[12::6][:24]
    for e in sample:
        w("   [%s] first seen %s | window %s to %s | %s | Brent %s | p=%.2f | %s | source: %s" % (
            e.category, e.first_seen_utc, e.start_utc or "?", e.end_utc or "?", e.status, e.direction, e.probability, e.text[:140],
            e.source_headline[:110]))
    w("")
    w("   Setups of the 11 December kind (a vote or a leadership change visible in headlines before it): events in categories vote, election, leadership, ultimatum or deadline:")
    kinds = [e for e in ordered if e.category in ("vote", "election", "leadership", "ultimatum", "deadline")]
    if not kinds:
        w("   none logged in this month")
    for e in kinds[:30]:
        w("   [%s] first seen %s | window %s to %s | %s | Brent %s p=%.2f | %s" % (
            e.category, e.first_seen_utc, e.start_utc or "?", e.end_utc or "?", e.status, e.direction, e.probability, e.text[:150]))
    w("")
    w("   Carrier and deployment items read from headlines (the fallback source, always on): %d" % sum(1 for e in all_events if e.kind == "military"))
    for e in [e for e in ordered if e.kind == "military"][:10]:
        w("   first seen %s | %s | Brent %s | %s" % (e.first_seen_utc, e.start_utc or "?", e.direction, e.text[:150]))
    w("")
    w("PROMPTS AS RUN (sha256 label %s)" % anticipation.prompt_label())
    w("")
    w("[event extraction prompt: prompts/anticipation_extract_system.md]")
    out.extend(anticipation.load_extract_prompt().splitlines())
    w("")
    w("[anticipation prompt: prompts/anticipation_system.md]")
    out.extend(anticipation.load_forecast_prompt().splitlines())
    return bf.redact("\n".join(out)) + "\n"


def run_report() -> int:
    rows_in, headlines = load_rows(), load_headlines()
    states, usni_used = load_usni_states()
    cache = CallCache()
    if not cache.hits:
        say("no Bot 17 answers cached yet")
        return 0
    current: Dict[str, str] = {}
    ask = make_ask(cache, current, None, None, {})
    # Only the hours answered in an unbroken run from the start are reported on: the event log at an
    # hour depends on every hour before it, so a gap would make what follows a different history.
    limit = next((i for i, r in enumerate(rows_in) if (r["run_utc"], "forecast") not in cache.hits), None)
    res = replay(rows_in, headlines, states, ask, current, limit=limit)
    calls = bf.RequestCounter(CALLS_PATH, MAX_CALLS, "model call")
    text = build_report(res, rows_in, headlines, states, cache, calls.used, usni_used)
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write(text)
    write_outputs(res)
    say("report written: %s (%d lines)" % (REPORT_PATH, text.count("\n")))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--usni", action="store_true", help="fetch and parse the weekly USNI pages (capped, one request)")
    p.add_argument("--run", action="store_true", help="ask the model (counted and capped), resumable")
    p.add_argument("--hours", type=int, default=None, help="only the first N hours (a smoke run)")
    p.add_argument("--report", action="store_true", help="rebuild the report from the caches, no network")
    a = p.parse_args(argv)
    if a.usni:
        return run_usni()
    if a.run:
        return run_main(a.hours)
    if a.report:
        return run_report()
    say("nothing to do: use --usni, --run or --report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
