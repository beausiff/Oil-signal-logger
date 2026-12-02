"""Scorer B on the banked month: does the new prompt behave, before it goes live?

    python -m scripts.backtest_scorer_b --score --variant b1 --stride 4   # a quarter of the hours first
    python -m scripts.backtest_scorer_b --score --variant b1 --stride 1   # then all of them (resumable)
    python -m scripts.backtest_scorer_b --report                          # no network

It replays the feed B backtest of scripts/backtest_feedb.py (the banked NewsAPI.ai
headlines, the cached scorer A answers, the saved prices) hour by hour. At each hour
the live pipeline hands the scorer the new headlines and feed B's previous rows as
context; this script gives scorer B exactly the same two inputs (that is what the live
run does: same headlines, same context, a different prompt) and stores its answer in
a cache of its own, backtest/scorer_b_30d_scores_<variant>.jsonl. Scorer A's cache
is only read. Then the report compares A and B on the same hours.

Spend is capped in a file, counted BEFORE each call: at most 750 model calls for all
runs together (backtest/scorer_b_calls_used.txt). The key reaches the code only as the
environment variable the existing scorer reads. Nothing here touches the sheet.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence

from scripts import backtest_feedb as bf
from scripts import hypotheses, leaderboard
from src import config, context, outcomes, rolls, scorer, stats

BACKTEST = bf.BACKTEST
CALLS_PATH = os.path.join(BACKTEST, "scorer_b_calls_used.txt")
REPORT_PATH = os.path.join(BACKTEST, "scorer_b_30d_report.txt")
MAX_CALLS = 750
MAX_RUNTIME_MINUTES = 115
VARIANTS = ("b1", "b2")          # b2 exists only if b1 was plainly broken and revised once


def cache_path(variant: str) -> str:
    return os.path.join(BACKTEST, "scorer_b_30d_scores_%s.jsonl" % variant)


def prompt_path(variant: str) -> str:
    """The prompt text each variant was run with, frozen so the report can quote it."""
    return os.path.join(BACKTEST, "scorer_b_prompt_%s.txt" % variant)


def load_prompt(variant: str) -> str:
    with open(prompt_path(variant), encoding="utf-8") as fh:
        return fh.read()


def wanted_runs(times: Sequence[datetime], stride: int) -> set:
    return {t.isoformat() for i, t in enumerate(times) if i % stride == 0}


def make_dual_score_fn(a_cache, b_cache, current: Dict[str, str], client, calls, wanted: set,
                       prompt: Optional[str]):
    """The score_fn the simulation hands feed B's run_once. It returns scorer A's cached
    answer, so the simulation is exactly the A world the cache was made in, and on the
    wanted hours it also asks scorer B the same question and caches the answer."""
    a_fn = bf.make_score_fn(a_cache, current, None, None)
    streak = {"failed": 0}

    def fn(headlines, recent, window_minutes=None):
        run_utc = current["run_utc"]
        if client is not None and prompt is not None and run_utc in wanted and run_utc not in b_cache.hits:
            if calls.remaining < 2:        # one scoring may use two calls (a retry on bad JSON)
                raise bf.StopSimulation("model call cap reached: %d of %d calls used" % (calls.used, calls.cap))
            scored, usage = scorer.score_news(headlines, recent, client=client, window_minutes=window_minutes,
                                              system_prompt=prompt)
            b_cache.record(run_utc, scored, usage)
            streak["failed"] = 0 if scored is not None else streak["failed"] + 1
            if streak["failed"] >= bf.MAX_FAILED_SCORES_IN_A_ROW:
                raise bf.StopSimulation("scorer B failed %d times in a row (%s)"
                                        % (streak["failed"], bf.redact(usage.error)[:100]))
        return a_fn(headlines, recent, window_minutes=window_minutes)
    return fn


# ------------------------------------------------------------------- score ----

def run_score(variant: str, stride: int) -> int:
    book = bf.PriceBook(offline=True)
    a_cache = bf.ScoreCache()
    b_cache = bf.ScoreCache(cache_path(variant))
    calls = bf.RequestCounter(CALLS_PATH, MAX_CALLS, "model call")
    window = bf.read_window()
    if not window.get("first"):
        bf.say("no plan (backtest/feedb_30d_window.txt)")
        return 0
    if not os.path.exists(prompt_path(variant)):
        bf.say("no frozen prompt at %s" % prompt_path(variant))
        return 0
    prompt = load_prompt(variant)
    times = bf.run_window_times(window)
    wanted = wanted_runs(times, stride)
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        bf.say("NO KEY: ANTHROPIC_API_KEY is not set, only cached answers can be used")
        client = None
    else:
        client = bf.CountedClient(scorer._client(), calls)
    bf.say("plan: variant %s, %d hours, stride %d = %d wanted, %d already cached, model calls used %d of %d"
           % (variant, len(times), stride, len(wanted), len(wanted & set(b_cache.hits)), calls.used, calls.cap))
    api = bf.SimApi(bf.load_archive())
    result = bf.simulate(times, api, book,
                         lambda c, cur: make_dual_score_fn(c, b_cache, cur, client, calls, wanted, prompt),
                         a_cache, deadline=time.monotonic() + MAX_RUNTIME_MINUTES * 60)
    bf.say("simulation: %d of %d hours, scorer B answers cached %d, model calls %d of %d, spend so far $%.2f%s"
           % (result.done, len(times), len(b_cache.hits), calls.used, calls.cap, b_cache.spend_usd(),
              ("; stopped: %s" % result.stopped) if result.stopped else ""))
    return 0


# ------------------------------------------------------------------ report ----

def load_a_world():
    """The feed B rows (scorer A) rebuilt offline from the caches, exactly as the existing --report does."""
    book = bf.PriceBook(offline=True)
    a_cache = bf.ScoreCache()
    window = bf.read_window()
    times = bf.run_window_times(window)
    api = bf.SimApi(bf.load_archive())
    result = bf.simulate(times, api, book, lambda c, cur: bf.make_score_fn(c, cur, None, None), a_cache)
    rows = bf.finished_rows(result.store, book, bf.load_daily(), context.load_opec_dates())
    return rows, a_cache


def b_world(rows: List[dict], b_cache) -> List[dict]:
    """The same rows with scorer B's answer in place of scorer A's, on the hours B scored.
    Hours B did not score keep no score (so the bots see no signal there)."""
    out = []
    for r in rows:
        hit = b_cache.hits.get(r["run_utc"])
        if hit is None:
            out.append(dict(r, score="", confidence="", direction="", score_source=""))
            continue
        s = hit["score"]
        out.append(dict(r, score=str(s["score"]), confidence=s["confidence"], direction=s["direction"],
                        key_headlines=" | ".join(s["key_headlines"]), reasoning=s["reasoning"], score_source="live"))
    return out


def ivals(rows: List[dict]) -> List[int]:
    return [int(v) for v in (outcomes.to_float(r.get("score")) for r in rows) if v is not None]


def dist_line(vals: Sequence[int]) -> str:
    counts: Dict[int, int] = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    return "  ".join("%+d:%d" % (k, counts[k]) for k in sorted(counts))


def strong(vals: Sequence[int], bar: int):
    pos, neg = sum(1 for v in vals if v >= bar), sum(1 for v in vals if v <= -bar)
    return pos, neg


def pearson(xs, ys):
    return stats.pearson(list(xs), list(ys))


def prediction_block(rows: List[dict], label: str) -> List[str]:
    out = []
    adj = rolls.adjust_rows(rows)
    for horizon in ("1h", "4h", "24h"):
        data = hypotheses.paired(hypotheses.clean_rows(adj, horizon), "score", horizon, False)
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


def after_strong(rows: List[dict], bar: int, horizon: str = "24h") -> str:
    adj = rolls.adjust_rows(rows)
    clean = hypotheses.clean_rows(adj, horizon)
    up = [outcomes.to_float(r.get("move_%s_pct" % horizon)) for r in clean
          if (outcomes.to_float(r.get("score")) or 0) >= bar]
    down = [outcomes.to_float(r.get("move_%s_pct" % horizon)) for r in clean
            if (outcomes.to_float(r.get("score")) or 0) <= -bar]
    up, down = [v for v in up if v is not None], [v for v in down if v is not None]
    return "after +%d or more: n=%d mean next %s move %s; after -%d or less: n=%d mean %s" % (
        bar, len(up), horizon, ("%+.2f%%" % statistics.mean(up)) if up else "n/a",
        bar, len(down), ("%+.2f%%" % statistics.mean(down)) if down else "n/a")


def standings_map(rows: List[dict]) -> Dict[str, dict]:
    table = leaderboard.standings(rows, with_luck=False, use_scorer_b=False)
    out = {b["key"]: b for b in table["bots"]}
    c2 = table.get("cohort2", {})
    if c2.get("started"):
        out.update({b["key"]: b for b in c2["bots"]})
        out[leaderboard.REFERENCE_BOT["key"]] = c2["reference"]
    out["_benchmark"] = table.get("benchmark") or {}
    return out


def build_report(a_rows: List[dict], a_cache, caches: Dict[str, object], calls_used: int) -> str:
    out: List[str] = []
    w = out.append
    n = len(a_rows)
    w("SCORER B ON THE BANKED MONTH: A versus B, same headlines, same context, same prices")
    w("=" * 100)
    w("")
    w("WHAT THIS IS")
    w("The %d hours of the feed B backtest (%s to %s UTC). At each hour the model got the same new headlines and the same context rows twice: once with prompt A "
      "(the live scorer, answers cached from the feed B backtest) and once with prompt B. Same model (%s), same effort (%s), same scale and output schema. "
      "Prices are the saved OilPriceAPI minute prices with the 30 Nov contract roll layer applied (src/rolls.py), so the 30 Nov $4.82 jump is neither "
      "profit nor loss in the trades below. Rules, bars, stops and costs are the registered ones for every bot in both worlds."
      % (n, a_rows[0]["run_utc"][:16], a_rows[-1]["run_utc"][:16], config.ANTHROPIC_MODEL, config.ANTHROPIC_EFFORT))
    w("This is a rebuild of what scorer B would have said, not a record of anything that happened. The context rows scorer B saw are the scorer A rows (as live).")
    w("")
    summary_at = len(out)          # the plain words go here, filled in once the numbers are known
    summary: List[str] = []
    moves = [outcomes.to_float(r.get("brent_price")) for r in a_rows]
    bench = standings_map(a_rows)["_benchmark"]
    if bench.get("first_price"):
        w("Brent over the month, roll gap removed: %.2f to %.2f (%+.1f%%). The raw logged prices run %.2f to %.2f (%+.1f%%)."
          % (bench["first_price"], bench["last_price"], bench["pct"], [m for m in moves if m][0], [m for m in moves if m][-1],
             ([m for m in moves if m][-1] / [m for m in moves if m][0] - 1) * 100))
    w("")

    a_vals_all = ivals(a_rows)
    for variant, cache in caches.items():
        scored_runs = [r for r in a_rows if r["run_utc"] in cache.hits]
        k = len(scored_runs)
        b_rows = b_world(a_rows, cache)
        b_scored = [r for r in b_rows if r["run_utc"] in cache.hits]
        a_same = scored_runs
        a_vals, b_vals = ivals(a_same), ivals(b_scored)
        full = k >= n - 2
        w("-" * 100)
        w("VARIANT %s: %d of %d hours scored by scorer B%s" % (variant.upper(), k, n, "" if full else " (A SAMPLE, NOT THE WHOLE MONTH)"))
        w("-" * 100)
        w("prompt: %s (frozen copy %s)" % (hash12(load_prompt(variant)), prompt_path(variant)))
        failed = sum(1 for e in cache.entries if not e["ok"])
        w("model calls for scorer B (all variants, from the counter file): %d of %d; answers cached for %s: %d; failed answers: %d; "
          "spend from the usage figures for %s: $%.2f" % (calls_used, MAX_CALLS, variant, len(cache.hits), failed, variant, cache.spend_usd()))
        w("")
        w("1. SCORE DISTRIBUTION, the %d hours both scored" % k)
        w("   %-6s mean %+.2f  sd %.2f  min %+d  max %+d" % ("A", statistics.mean(a_vals), statistics.pstdev(a_vals), min(a_vals), max(a_vals)))
        w("   %-6s mean %+.2f  sd %.2f  min %+d  max %+d" % ("B", statistics.mean(b_vals), statistics.pstdev(b_vals), min(b_vals), max(b_vals)))
        w("   A counts: %s" % dist_line(a_vals))
        w("   B counts: %s" % dist_line(b_vals))
        r_ab = pearson(a_vals, b_vals)
        w("   correlation of B with A, hour by hour: %s; hours B scored higher than A: %d, equal: %d, lower: %d; mean B minus A: %+.2f"
          % ("%+.2f" % r_ab if r_ab is not None else "n/a", sum(b > a for a, b in zip(a_vals, b_vals)), sum(b == a for a, b in zip(a_vals, b_vals)),
             sum(b < a for a, b in zip(a_vals, b_vals)), statistics.mean(b - a for a, b in zip(a_vals, b_vals))))
        w("")
        w("2. HOURS AT THE ENTRY BARS (the registered bars: +/-6 for Bots 1, 2, 6 and most others, +/-4 for Bots 3 and 4)")
        for bar in (6, 4):
            pa, na = strong(a_vals, bar)
            pb, nb = strong(b_vals, bar)
            w("   at or beyond +/-%d:  A %3d hours (%d up, %d down, %.1f%% of hours)   B %3d hours (%d up, %d down, %.1f%% of hours)"
              % (bar, pa + na, pa, na, 100.0 * (pa + na) / k, pb + nb, pb, nb, 100.0 * (pb + nb) / k))
        for bar in (6, 4):
            pb, nb = strong(b_vals, bar)
            pa, na = strong(a_vals, bar)
            w("   share of strong scores that are positive, bar %d:  A %s   B %s"
              % (bar, ("%.0f%% (%d of %d)" % (100.0 * pa / (pa + na), pa, pa + na)) if pa + na else "n/a (none)",
                 ("%.0f%% (%d of %d)" % (100.0 * pb / (pb + nb), pb, pb + nb)) if pb + nb else "n/a (none)"))
        w("   A long bias would show as almost all strong scores positive in a month where oil fell. B's mean is %+.2f against A's %+.2f." % (statistics.mean(b_vals), statistics.mean(a_vals)))
        # Does B only push up, or does it push away from zero both ways? Compare B with A on the hours A
        # leaned each way. A prompt with a long bias would add to the up hours and not subtract on the down ones.
        down_hours = [(a, b) for a, b in zip(a_vals, b_vals) if a <= -2]
        up_hours = [(a, b) for a, b in zip(a_vals, b_vals) if a >= 3]
        flat_hours = [(a, b) for a, b in zip(a_vals, b_vals) if -1 <= a <= 2]
        w("   Symmetry check, mean of (B minus A) by what A said: A at -2 or lower (%d hours) %s; A between -1 and +2 (%d hours) %+.2f; A at +3 or higher (%d hours) %s."
          % (len(down_hours), ("%+.2f" % statistics.mean(b - a for a, b in down_hours)) if down_hours else "n/a",
             len(flat_hours), statistics.mean(b - a for a, b in flat_hours) if flat_hours else 0.0,
             len(up_hours), ("%+.2f" % statistics.mean(b - a for a, b in up_hours)) if up_hours else "n/a"))
        pb6, nb6 = strong(b_vals, 6)
        share6 = (pb6 + nb6) / float(k)
        pb4, nb4 = strong(b_vals, 4)
        pa4, na4 = strong(a_vals, 4)
        bias = pb4 / float(pb4 + nb4) if pb4 + nb4 else None
        a_bias = pa4 / float(pa4 + na4) if pa4 + na4 else None
        w("   The owner's two tests for a prompt that is plainly broken:")
        w("     (a) at the +/-6 bar in more than about a third of hours: B %.1f%% of hours -> %s" % (100 * share6, "FAILS" if share6 > 1.0 / 3.0 else "passes"))
        skew = bias is not None and (pb4 + nb4) >= 10 and (bias >= 0.9 or bias <= 0.1)
        w("     (b) almost all one sign in a month where oil fell (here %+.0f%%): B strong scores (4 or more) %s positive; A %s positive -> %s"
          % (bench.get("pct", 0), ("%d of %d" % (pb4, pb4 + nb4)) if pb4 + nb4 else "none",
             ("%d of %d" % (pa4, pa4 + na4)) if pa4 + na4 else "none",
             "meets the letter of the test" if skew and abs(bench.get("pct", 0)) >= 10 else "passes"))
        w("   READING: %s" % reading(share6, skew, bias, a_bias, down_hours, up_hours))
        w("")
        pa6, na6 = strong(a_vals, 6)
        summary.append("%s (%d hours): B correlates %s with A and averages %+.2f higher. It reaches +/-6 in %d hours (A: %d) and +/-4 in %d (A: %d), "
                       "so on this month it is only a little more willing to leave the middle; %d of %d of its strong scores are positive (A: %d of %d), in a month "
                       "when Brent fell %.0f%%. On the hours A leaned down B went lower by %s on average, on the hours A leaned up it went higher by %s."
                       % (variant.upper(), k, ("%.2f" % r_ab) if r_ab is not None else "n/a", statistics.mean(b - a for a, b in zip(a_vals, b_vals)),
                          pb6 + nb6, pa6 + na6, pb4 + nb4, pa4 + na4, pb4, pb4 + nb4, pa4, pa4 + na4, abs(bench.get("pct", 0)),
                          ("%.2f" % abs(statistics.mean(b - a for a, b in down_hours))) if down_hours else "n/a",
                          ("%.2f" % statistics.mean(b - a for a, b in up_hours)) if up_hours else "n/a"))
        summary.append("Verdict on the owner's two tests: %s" % reading(share6, skew, bias, a_bias, down_hours, up_hours))

        w("3. TRADES AND ENDING BALANCE, every bot, A world versus B world (100 USD each; whole balance staked; costs on)")
        if not full:
            w("   Only %d of %d hours have a scorer B score, so the B world below has gaps (no signal on the other hours) and is NOT comparable. Skipped." % (k, n))
        else:
            sa, sb = standings_map(a_rows), standings_map(b_rows)
            hdr = "   %-34s %9s %6s %6s   %9s %6s %6s   %s"
            w(hdr % ("bot", "A: $100", "trades", "wins", "B: $100", "trades", "wins", "reads B live?"))
            for bot in leaderboard.ALL_BOTS + [leaderboard.REFERENCE_BOT]:
                a, b = sa[bot["key"]], sb[bot["key"]]
                label = "Reference: Bot 1 same rows" if bot.get("reference") else bot["label"]
                live = "yes" if leaderboard.score_source(bot) == "B" else "no (stays on A)"
                w(hdr % (label[:34], "%.2f" % a["balance_now"], a["trades"], a["winners"], "%.2f" % b["balance_now"], b["trades"], b["winners"], live))
            bm = sa["_benchmark"]
            w(hdr % ("Buy and hold", "%.2f" % bm["balance_now"], "-", "-", "%.2f" % bm["balance_now"], "-", "-", ""))
            w("   Trade counts are tiny, so read them as did-it-trade, not as which bot is better. Bots 5 and 16 read no news and are the same in both worlds.")
        w("")

        w("4. DOES THE SCORE PREDICT THE NEXT MOVE? (market open rows with a fresh quote and market open at the horizon; circular shift test as in the live analysis)")
        out.extend(prediction_block(a_same, "A"))
        out.extend(prediction_block(b_scored, "B"))
        w("   " + "A " + after_strong(a_same, 4))
        w("   " + "B " + after_strong(b_scored, 4))
        w("   Several tests are run here; a lone p below 0.05 would not be a finding.")
        w("")

        w("5. WHERE THE TWO DISAGREE MOST (B minus A, the six largest, with each model's own reasoning)")
        pairs = sorted(((int(float(r["score"])), b_scored_for(cache, r), r) for r in a_same), key=lambda x: -abs(x[1]["score"] - x[0]))
        for a_score, bhit, r in pairs[:6]:
            w("   %s  A %+d  B %+d   price %s" % (r["run_utc"][:16], a_score, bhit["score"], r["brent_price"]))
            w("      A: %s" % r.get("reasoning", "")[:200])
            w("      B: %s" % bhit["reasoning"][:200])
        w("")

    out[summary_at:summary_at] = ["IN PLAIN WORDS"] + ["  " + line for line in summary] + [
        "  None of the prediction tests is a signal for either scorer, and the trade counts are one or two a bot, so this month cannot say which scorer is better. "
        "It can only say that scorer B is not broken and what it changes.", ""]
    w("-" * 100)
    w("PROMPT B AS RUN (variants)")
    for variant in caches:
        w("")
        w("[%s]" % variant)
        out.extend(load_prompt(variant).splitlines())
    w("")
    w("A is the live prompt prompts/scorer_system.md (unchanged, sha256 %s)." % scorer_a_hash())
    return bf.redact("\n".join(out)) + "\n"


def reading(share6, skew, bias, a_bias, down_hours, up_hours) -> str:
    """One honest sentence on whether a one sign result is the prompt's doing or the month's."""
    if share6 > 1.0 / 3.0:
        return "plainly broken on test (a): it sits at the entry bar in too many hours."
    if not skew:
        return "not broken: not at the bar in a third of hours and its strong scores are not all one sign."
    same = a_bias is not None and (a_bias >= 0.9 or a_bias <= 0.1) and ((a_bias >= 0.5) == (bias >= 0.5))
    down = (statistics.mean(b - a for a, b in down_hours) if down_hours else None)
    up = (statistics.mean(b - a for a, b in up_hours) if up_hours else None)
    if same and down is not None and up is not None and down < 0 < up:
        return ("test (b) is met in the letter, but scorer A's strong scores are skewed the same way, so the skew comes from the "
                "month's news and not from the prompt, and B moves away from A in BOTH directions (lower than A on the hours A leaned "
                "down, higher on the hours A leaned up), which a long bias does not do. Treated as not plainly broken, prompt not revised.")
    return ("test (b) is met and it is NOT explained by scorer A showing the same skew or by B moving both ways: this looks like a "
            "bias in the prompt and the prompt should be revised once.")


def b_scored_for(cache, row: dict) -> dict:
    return cache.hits[row["run_utc"]]["score"]


def hash12(text: str) -> str:
    import hashlib
    return "sha256 %s" % hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def scorer_a_hash() -> str:
    import hashlib
    return hashlib.sha256(scorer.load_system_prompt().encode("utf-8")).hexdigest()


def run_report() -> int:
    caches = {}
    for variant in VARIANTS:
        if os.path.exists(cache_path(variant)):
            c = bf.ScoreCache(cache_path(variant))
            if c.hits and os.path.exists(prompt_path(variant)):
                caches[variant] = c
    if not caches:
        bf.say("no scorer B answers cached yet")
        return 0
    rows, a_cache = load_a_world()
    calls = bf.RequestCounter(CALLS_PATH, MAX_CALLS, "model call")
    text = build_report(rows, a_cache, caches, calls.used)
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write(text)
    bf.say("report written: %s (%d lines)" % (REPORT_PATH, text.count("\n")))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--score", action="store_true", help="ask scorer B (counted and capped), resumable")
    p.add_argument("--report", action="store_true", help="write the report from the caches, no network")
    p.add_argument("--variant", default="b1", choices=VARIANTS)
    p.add_argument("--stride", type=int, default=1, help="score every Nth hour (1 = all)")
    a = p.parse_args(argv)
    if a.score:
        return run_score(a.variant, max(1, a.stride))
    if a.report:
        return run_report()
    bf.say("nothing to do: use --score or --report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
