"""Week four analysis. Reads the sheet, prints statistics, writes nothing.

    python -m scripts.analyse

Runs where the credentials already are, so only the summary numbers travel.
"""

from __future__ import annotations

import re
import sys
from typing import List, Optional

from src import config, stats
from src import rolls
from src.outcomes import is_clean, to_float
from src.sheets import SIGNALS, WEEKEND_GAPS, SheetsClient

HORIZONS = ["1h", "4h", "24h", "72h"]
COST = re.compile(r"cost_usd=([0-9.]+)")


def truthy(value) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def pairs(rows: List[dict], horizon: str):
    """(score, forward move) for every row that has both."""
    out = []
    for row in rows:
        score = to_float(row.get("score"))
        move = to_float(row.get("move_%s_pct" % horizon))
        if score is not None and move is not None:
            out.append((score, move))
    return out


def correlate(rows: List[dict], horizon: str, label: str) -> None:
    data = pairs(rows, horizon)
    if len(data) < 4:
        print("  %-28s n=%-4d too few to correlate" % (label, len(data)))
        return
    xs = [d[0] for d in data]
    ys = [d[1] for d in data]
    r = stats.pearson(xs, ys)
    if r is None:
        print("  %-28s n=%-4d undefined (no variance)" % (label, len(data)))
        return
    neff = stats.effective_n(xs, ys)
    lo, hi = stats.fisher_ci(r, int(neff))
    straddles = "crosses zero" if lo <= 0 <= hi else "excludes zero"
    print(
        "  %-28s n=%-4d n_eff=%-6.1f r=%+.3f  95%% CI [%+.3f, %+.3f]  %s"
        % (label, len(data), neff, r, lo, hi, straddles)
    )


def clean_rows(rows: List[dict], horizon: str) -> List[dict]:
    """Rows whose forward move is a real one (see outcomes.is_clean).

    Closed market rows log the last quote, so their moves are fake zeros or
    mislabelled. The clean sample is the one to trust.
    """
    hours = config.OUTCOME_HORIZONS_HOURS[horizon]
    return [r for r in rows if is_clean(r, hours)]


def score_distribution(rows: List[dict]) -> None:
    counts = {}
    for row in rows:
        score = to_float(row.get("score"))
        if score is not None:
            counts[int(score)] = counts.get(int(score), 0) + 1
    total = sum(counts.values())
    print("  score  count  share")
    for score in sorted(counts):
        n = counts[score]
        bar = "#" * max(1, round(40 * n / total))
        print("  %+5d  %5d  %5.1f%%  %s" % (score, n, 100 * n / total, bar))
    print("  total %5d" % total)


def threshold_sweep(rows: List[dict], require_confidence: bool) -> None:
    gate = "medium/high confidence only" if require_confidence else "any confidence"
    print("\n  Entry threshold sweep, %s, market open rows only" % gate)
    print("  %-6s %-7s %-22s %-22s" % ("thresh", "entries", "24h signed return", "72h signed return"))

    for threshold in (3, 4, 5, 6):
        entries = []
        for row in rows:
            if not truthy(row.get("market_open")):
                continue
            score = to_float(row.get("score"))
            if score is None or abs(score) < threshold:
                continue
            if require_confidence and str(row.get("confidence", "")).strip() not in config.ENTRY_CONFIDENCES:
                continue
            entries.append(row)

        cells = []
        for horizon in ("24h", "72h"):
            signed = []
            for row in entries:
                score = to_float(row.get("score"))
                move = to_float(row.get("move_%s_pct" % horizon))
                if score and move is not None:
                    signed.append(move if score > 0 else -move)
            d = stats.describe(signed)
            if d["n"] == 0:
                cells.append("%-22s" % "no data")
            else:
                cells.append(
                    "%-22s" % ("mean %+.3f%%  hit %.0f%% (n=%d)" % (d["mean"], 100 * d["hit"], d["n"]))
                    if d["hit"] is not None
                    else "%-22s" % ("mean %+.3f%% (n=%d)" % (d["mean"], d["n"]))
                )
        print("  %-6s %-7d %s %s" % ("+/-%d" % threshold, len(entries), cells[0], cells[1]))


def split(rows: List[dict], field: str, buckets) -> None:
    for name, test in buckets:
        subset = [r for r in rows if test(r)]
        correlate(subset, "24h", "%s (24h)" % name)
        correlate(subset, "72h", "%s (72h)" % name)


def main() -> int:
    client = SheetsClient()
    rows = rolls.adjust_rows(client.records(SIGNALS))   # contract roll layer, see src/rolls.py
    weekends = client.records(WEEKEND_GAPS)

    print("=" * 78)
    print("OIL SIGNAL LOGGER, WEEK FOUR ANALYSIS")
    print("=" * 78)
    print("\nsignals rows: %d" % len(rows))
    print("market open rows: %d" % sum(1 for r in rows if truthy(r.get("market_open"))))
    print("rules versions: %s" % sorted({str(r.get("rules_version", "")) for r in rows}))

    total_cost = 0.0
    for row in rows:
        match = COST.search(str(row.get("notes", "")))
        if match:
            total_cost += float(match.group(1))
    print("total anthropic spend: $%.2f" % total_cost)

    print("\n--- 1. SCORE DISTRIBUTION ---")
    score_distribution(rows)

    print("\n--- 2. DOES THE SCORE PREDICT THE MOVE? ---")
    print("  CLEAN sample (market open at run and horizon, fresh quote): the one to trust.")
    for horizon in HORIZONS:
        correlate(clean_rows(rows, horizon), horizon, "CLEAN, %s" % horizon)
    print("\n  all rows (closed market rows included, treat with care):")
    for horizon in HORIZONS:
        correlate(rows, horizon, "all rows, %s" % horizon)
    print("\n  market open rows only:")
    open_rows = [r for r in rows if truthy(r.get("market_open"))]
    for horizon in HORIZONS:
        correlate(open_rows, horizon, "market open, %s" % horizon)

    print("\n--- 3. THRESHOLD SWEEP (post hoc, no rule was changed) ---")
    threshold_sweep(rows, require_confidence=True)
    threshold_sweep(rows, require_confidence=False)

    print("\n--- 4. BY CONFIDENCE ---")
    split(rows, "confidence", [
        ("low", lambda r: str(r.get("confidence", "")).strip() == "low"),
        ("medium", lambda r: str(r.get("confidence", "")).strip() == "medium"),
        ("high", lambda r: str(r.get("confidence", "")).strip() == "high"),
    ])

    print("\n--- 5. BY NEW INFORMATION ---")
    split(rows, "new_information", [
        ("new_information TRUE", lambda r: truthy(r.get("new_information"))),
        ("new_information FALSE", lambda r: not truthy(r.get("new_information"))),
    ])

    print("\n--- 6. WEEKENDS ---")
    for w in weekends:
        print(
            "  %s  fri %s -> sun %s -> mon %s | gap %s%% | implied %s | matched %s | signal pnl %s%%"
            % (
                w.get("weekend_start_date"),
                w.get("friday_last_price"),
                w.get("sunday_reopen_price"),
                w.get("monday_12utc_price") or "-",
                w.get("gap_pct") or "-",
                w.get("weekend_implied_action"),
                w.get("gap_direction_matched_weekend_score"),
                w.get("weekend_signal_pnl_pct") or "-",
            )
        )

    print("\n--- 7. WHAT THE RULES ACTUALLY DID ---")
    # "flat" and "hold" are no-ops. Only these four mean something happened.
    acted = [r for r in rows if str(r.get("action", "")).strip() in ("buy", "sell", "close", "error")]
    print("  rows where the rules acted: %d" % len(acted))
    for r in acted:
        print("  %s  score %+3s  %-6s  open=%-5s  action=%-5s  pos=%-5s  brent %s"
              % (str(r.get("run_utc"))[:16], r.get("score"), r.get("confidence"),
                 r.get("market_open"), r.get("action"), r.get("position_after"),
                 r.get("brent_price")))

    near = [r for r in rows if abs(to_float(r.get("score")) or 0) >= abs(config.ENTRY_SHORT_SCORE) - 1]
    print("\n  rows at |score| >= %d (threshold is %d):"
          % (abs(config.ENTRY_SHORT_SCORE) - 1, config.ENTRY_LONG_SCORE))
    for r in near:
        print("  %s  score %+3s  %-6s  open=%-5s  action=%-5s"
              % (str(r.get("run_utc"))[:16], r.get("score"), r.get("confidence"),
                 r.get("market_open"), r.get("action")))

    print("\n  current state tab:")
    state = client.get_state()
    for k in ("position", "entry_price", "entry_utc", "entry_score", "best_price",
              "trade_id", "last_run_utc"):
        print("    %-12s %s" % (k, state.get(k)))
    last_price = None
    for r in reversed(rows):
        last_price = to_float(r.get("brent_price"))
        if last_price is not None:
            break
    entry = to_float(state.get("entry_price"))
    if entry and last_price:
        side = str(state.get("position", "")).strip()
        move = (last_price - entry) / entry * 100.0
        print("    unrealised   %s from %.2f to %.2f = %+.3f%% (%s)"
              % (side, entry, last_price, move if side == "long" else -move, side))

    print("\n--- 8. TRADES ---")
    from src.sheets import TRADES
    trades = client.records(TRADES)
    print("  closed paper trades: %d" % len(trades))
    for t in trades:
        print("  %s" % t)

    print("\n--- 9. CAN THE GAP BE BACKFILLED? ---")
    # The scorer died on 17 Oct. Everything else kept running. Whether the gap
    # can be rescored depends entirely on whether the raw headlines survived,
    # because the model needs the same input it would have had live.
    from src.sheets import HEADLINES
    heads = client.records(HEADLINES)
    print("  headline rows total: %d" % len(heads))

    def day(row, field):
        return str(row.get(field, ""))[:10]

    # Rows still needing a score are the blank ones. action stays "error" on a
    # row after backfill, so it cannot say whether the gap is still open.
    def needs_score(r):
        return str(r.get("score", "")).strip() == "" and to_float(r.get("new_headline_count")) not in (None, 0.0)

    gap_days = {}
    for r in rows:
        if not needs_score(r):
            continue
        gap_days.setdefault(day(r, "run_utc"), {"rows": 0, "runs": set()})
        gap_days[day(r, "run_utc")]["rows"] += 1
        gap_days[day(r, "run_utc")]["runs"].add(str(r.get("run_utc")))

    head_by_run = {}
    for h in heads:
        head_by_run.setdefault(str(h.get("run_utc")), 0)
        head_by_run[str(h.get("run_utc"))] += 1

    print("  %-12s %-10s %-10s %s" % ("day", "no score", "headlines", "runs with 0 headlines"))
    total_err = total_head = 0
    for d in sorted(gap_days):
        runs = gap_days[d]["runs"]
        hc = sum(head_by_run.get(u, 0) for u in runs)
        empty = sum(1 for u in runs if head_by_run.get(u, 0) == 0)
        total_err += gap_days[d]["rows"]
        total_head += hc
        print("  %-12s %-10d %-10d %d" % (d, gap_days[d]["rows"], hc, empty))
    print("  %-12s %-10d %-10d" % ("TOTAL", total_err, total_head))

    have_price = sum(1 for r in rows
                     if needs_score(r) and to_float(r.get("brent_price")) is not None)
    print("  rows still needing a score that logged a Brent price: %d of %d" % (have_price, total_err))

    print("\n--- 10. LIVE ROWS vs BACKFILLED ROWS ---")
    # Backfilled rows were scored after the fact. The model could not see what
    # Brent did next, so they are not contaminated, but they are not
    # prospective either. Report both so the difference is visible rather than
    # buried in the pooled number.
    live = [r for r in rows if not str(r.get("score_source", "")).startswith("backfilled")]
    back = [r for r in rows if str(r.get("score_source", "")).startswith("backfilled")]
    print("  live rows: %d    backfilled rows: %d" % (len(live), len(back)))
    if not back:
        print("  nothing backfilled yet, pooled figures above are all live")
    else:
        for horizon in ("24h", "72h"):
            correlate(live, horizon, "live only, %s" % horizon)
            correlate(back, horizon, "backfilled only, %s" % horizon)
            correlate(rows, horizon, "pooled, %s" % horizon)

    print("\n--- 11. PERMUTATION TEST ---")
    # "The interval crosses zero" is a weak sentence. This gives the result
    # something concrete to beat. The verdict p slides the moves round the
    # clock (circular shift), which keeps their autocorrelation; the plain
    # shuffle p is printed beside it because plain shuffling destroys the
    # autocorrelation and so overstates significance on overlapping 24h and 72h
    # moves.
    print("  2000 shifts per horizon. p = share of shifts that matched or beat the real correlation.")
    for label, sample_for in (
        ("CLEAN (trust)", lambda h: clean_rows(rows, h)),
        ("all rows", lambda h: rows),
        ("market open", lambda h: open_rows),
    ):
        for horizon in HORIZONS:
            data = pairs(sample_for(horizon), horizon)
            xs, ys = [d[0] for d in data], [d[1] for d in data]
            result = stats.circular_shift_test(xs, ys)
            if result is None:
                print("  %-22s %-5s n=%-4d too few or no variance" % (label, horizon, len(data)))
                continue
            plain = stats.permutation_test(xs, ys)
            verdict = "SIGNAL" if result["p"] < 0.05 else "indistinguishable from chance"
            print("  %-22s %-5s n=%-4d r=%+.3f  p=%.3f (plain shuffle p=%.3f)  %s"
                  % (label, horizon, len(data), result["observed"], result["p"],
                     plain["p"] if plain else float("nan"), verdict))

    print("\n" + "=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
