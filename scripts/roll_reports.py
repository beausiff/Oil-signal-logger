"""Write the two contract roll reports from the committed data.

    python -m scripts.roll_reports

  backtest/roll_fault_report.txt        the evidence, what is and is not proven
  backtest/roll_restated_standings.txt  all 16 bots and buy and hold, before and after

Reads backup/signals.csv, backtest/feedb_prices.csv, backtest/brent_daily.csv and
data/contract_rolls.csv. No network, no sheet.
"""

from __future__ import annotations

import csv
import statistics
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from scripts import leaderboard
from src import rolls
from src.outcomes import parse_utc, to_float

REPORT = "backtest/roll_fault_report.txt"
RESTATED = "backtest/roll_restated_standings.txt"


def read(path: str) -> List[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def hourly_moves(rows: List[dict], skip_from, skip_to) -> List[float]:
    """Absolute percent moves between consecutive market open priced rows 0.5 to 2 hours
    apart, leaving out any pair that touches [skip_from, skip_to]."""
    out, prev = [], None
    for r in rows:
        p, t = to_float(r.get("brent_price")), parse_utc(r["run_utc"])
        if p is None or t is None:
            prev = None
            continue
        if prev and r["market_open"] == "TRUE" and prev[2] == "TRUE":
            hours = (t - prev[0]).total_seconds() / 3600.0
            touches = skip_from <= t <= skip_to or skip_from <= prev[0] <= skip_to
            if 0.5 <= hours <= 2 and not touches:
                out.append(abs(p / prev[1] - 1) * 100)
        prev = (t, p, r["market_open"])
    return out


def pct(values: List[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * q))]


def rows_between(rows, a: str, b: str):
    return [r for r in rows if a <= r["run_utc"][:16] <= b]


def minute_points() -> List[tuple]:
    pts = [(parse_utc(r["ts_utc"]), float(r["value"])) for r in read("backtest/feedb_prices.csv") if r["kind"] == "point"]
    return sorted(p for p in pts if p[0] is not None)


def fault_report() -> str:
    rows = read("backup/signals.csv")
    table = rolls.load_table(include_unapplied=True)
    applied = [r for r in table if r.applied]
    pts = minute_points()
    daily = {r[0]: float(r[1]) for r in (list(csv.reader(open("backtest/brent_daily.csv")))[1:])}
    out: List[str] = []
    w = out.append
    roll = applied[0]

    w("CONTRACT ROLL FAULT REPORT")
    w("=" * 78)
    w("Written by scripts/roll_reports.py from committed data. Raw logged prices are untouched.")
    w("")
    w("SHORT VERSION")
    w("On 2026-11-30, the day the front ICE Brent contract expired, the price feed switched from the "
      "expiring month to the next month, which traded $%.2f lower. For about five hours it served BOTH: the "
      "expired contract frozen at %.2f (re-served to the cent) and the live next month contract at about %.2f. "
      "Bots 3 and 4 were stopped out on a roll, not on the market. This is a data fault, not a market move." % (roll.gap, roll.old_price, roll.new_price))
    w("PROVEN for 30 Nov (two price levels interleaved in the minute feed, the old one frozen at one value). "
      "NOT proven for 30 Sep and 30 Oct: the same size step at the same moment, but no minute data and no flip flop "
      "in the hourly rows, so those are listed as suspected and are NOT adjusted.")
    w("")

    w("1. THE 30 NOV EVIDENCE, HOURLY LOG (backup/signals.csv)")
    w("  run (UTC)         logged price  price_time (UTC)")
    for r in rows_between(rows, "2026-11-30T19:00", "2026-12-01T02:10"):
        w("  %-16s  %-12s  %s" % (r["run_utc"][:16], r["brent_price"], r["price_time_utc"][5:19]))
    w("  Read: 95.62 at 20:01, 90.80 at 21:05, 95.62 again at 21:55 and 22:56, then 90.64 at 23:10 and about 90.7 after. "
      "The same value to the cent coming back after a 5 percent step is not what a market does. The exit that matters: "
      "Bots 3 and 4 were long from 96.26 with a 3 percent trailing stop from a best price of 96.78; 90.80 is below the "
      "stop level 93.88 and they closed at 90.80 for -5.8 percent (-$5.58 a barrel).")
    w("")

    w("2. THE 30 NOV EVIDENCE, MINUTE FEED (backtest/feedb_prices.csv, pulled for the feed B backtest)")
    day = [p for p in pts if datetime(2026, 11, 30, 17, tzinfo=timezone.utc) <= p[0] < datetime(2026, 12, 1, 2, tzinfo=timezone.utc)]
    old = [p for p in day if abs(p[1] - roll.old_price) <= 0.25 or (p[0] < datetime(2026, 11, 30, 19, 41, tzinfo=timezone.utc) and p[1] > 94.5)]
    new = [p for p in day if p[1] < 92.5]
    frozen = [p for p in day if p[1] == roll.old_price]
    ex = parse_utc("2026-11-30T19:30:00+00:00")
    w("  Prints from 17:00 UTC on 30 Nov to 02:00 UTC on 1 Dec: %d. At the old level (about 95 to 96): %d. At the new level (below 92.5): %d."
      % (len(day), len(old), len(new)))
    w("  Prints at exactly %.2f: %d, first at %s UTC, last at %s UTC. ICE stops trading the expiring contract at 19:30 London, "
      "which is 19:30 UTC in winter. The old series was still ticking (95.87, 95.80, 95.75, 95.78, 95.83, 95.77, 95.71, 95.68) until "
      "19:38 and then stayed at %.2f. That is a final settlement being re-served, not trading."
      % (roll.old_price, len(frozen), frozen[0][0].strftime("%H:%M:%S"), frozen[-1][0].strftime("%H:%M:%S"), roll.old_price))
    last_old = max(p[0] for p in old)
    w("  Last print at the old level: %s UTC. After %s UTC every print is at the new level." % (last_old.strftime("%H:%M:%S"), last_old.strftime("%H:%M")))
    sample = [p for p in day if datetime(2026, 11, 30, 20, 36, tzinfo=timezone.utc) <= p[0] <= datetime(2026, 11, 30, 21, 20, tzinfo=timezone.utc)]
    w("  A sample of the interleave, 20:36 to 21:20 UTC: " + ", ".join("%s %.2f" % (p[0].strftime("%H:%M:%S"), p[1]) for p in sample))
    pairs = []
    for i, (t, v) in enumerate(day):
        if v == roll.old_price:
            near = [q for q in day if q[1] < 92.5 and abs((q[0] - t).total_seconds()) <= 600]
            if near:
                q = min(near, key=lambda q: abs((q[0] - t).total_seconds()))
                pairs.append(roll.old_price - q[1])
    if pairs:
        w("  Gap between the frozen old price and the nearest new level print within 10 minutes: median %.2f, range %.2f to %.2f, %d pairs. "
          "The table uses %.2f, the logged old print against the first logged new print; the minute pairs say the true "
          "gap is within about 0.2 of that." % (statistics.median(pairs), min(pairs), max(pairs), len(pairs), roll.gap))
    w("")

    w("3. A SECOND SERIES BEFORE THE EXPIRY (not part of the adjustment, noted because it is odd)")
    lows = []
    for i, (t, v) in enumerate(pts):
        nb = [p[1] for p in pts[max(0, i - 8):i + 9]]
        m = statistics.median(nb)
        if v / m - 1 < -0.02:
            lows.append((t, m - v))
    by_day: Dict[str, List[float]] = {}
    for t, g in lows:
        by_day.setdefault(t.strftime("%m-%d"), []).append(g)
    w("  From 22 Nov 23:18 UTC the minute feed carries a second, lower series interleaved with the main one, about one print in "
      "five. Mean gap below the main series by day: " + ", ".join("%s %.2f (%d prints)" % (d, statistics.mean(v), len(v)) for d, v in sorted(by_day.items())) + ".")
    w("  The gap widens from 2.5 to 4.5 as the 30 Nov expiry nears, which is what the spread between the expiring and the next "
      "contract does in a steeply backwardated market, so this is probably the next month contract being mixed in. That is "
      "an inference, not something the data states. None of the hourly logged rows (price_time minutes :01, :26, :51 and so on) "
      "picked one up, so the logged prices before 30 Nov 18:30 are not affected, and the layer does not touch them.")
    w("")

    w("4. EARLIER MONTH ENDS (hourly rows only: the minute feed starts on 2 Nov and the vendor keeps about 30 days)")
    for key, label in (("2026-09-30", "30 Sep (Wed)"), ("2026-10-30", "30 Oct (Fri)")):
        s = next((t for t in table if t.expiry_date == key), None)
        if s is None:
            continue
        d_prev = daily.get({"2026-09-30": "2026-09-29", "2026-10-30": "2026-10-29"}[key])
        d_now = daily.get(key)
        w("  %s: logged %.2f at the last quote before, %.2f at %s UTC (price_time), a step of %.2f (%.1f percent), then it stayed there."
          % (label, s.old_price, s.new_price, s.t0.strftime("%d %b %H:%M"), s.gap, s.gap / s.old_price * 100))
        if d_prev and d_now:
            w("      Independent check: FRED/EIA Dated Brent spot (a different instrument, no contract roll) went from %.2f to %.2f that day, %+.1f percent. "
              "The futures feed fell %.1f percent at expiry while spot rose, which fits a roll to a lower next month and does not fit a market fall."
              % (d_prev, d_now, (d_now / d_prev - 1) * 100, s.gap / s.old_price * 100))
    w("  Verdict: consistent with a roll at both, because the step lands after the ICE expiry time on the expiry date and spot "
      "moved the other way. NOT proven: no flip flop was captured in the hourly rows, no minute data exists, and a real fall "
      "on expiry day would look the same. Both are kept in data/contract_rolls.csv with applied=no and are never used. They are "
      "before the race (race rows start 22 Nov), so no standing depends on them. The feed B backtest starts 2 Nov, after both.")
    w("")

    w("5. THE 2 NOV TO 4 NOV FALL (111.32 on 2 Nov to about 94 on 4 Nov) IS NOT A ROLL AND NOT BAD DATA")
    w("  - 2 Nov is the Monday after the 30 Oct expiry, and the first price of the feed B backtest is the reopen price. The "
      "hourly log has the weekend frozen at 113.40 (the feed re-serving its last quote with fresh timestamps), then 111.62 on "
      "the Sunday reopen. So 111.32 is a real first quote; the oddity is that it sits 5 percent below the 117.55 of Friday evening, "
      "of which about $4.15 is the suspected 30 Oct roll step noted above.")
    def last_print(day: int, hour: int, month: int = 11) -> float:
        end = datetime(2026, month, day, hour, 59, 59, tzinfo=timezone.utc)
        return [p for p in pts if p[0] <= end][-1][1]

    w("  - The fall that follows is gradual with one real step, not one level shift. Last print of the hour: %s."
      % "; ".join("%s %.2f" % (label, last_print(d, h)) for label, d, h in (
          ("2 Nov 05:00", 2, 5), ("2 Nov 16:00", 2, 16), ("3 Nov 12:00", 3, 12), ("4 Nov 15:00", 4, 15),
          ("4 Nov 16:00", 4, 16), ("4 Nov 23:00", 4, 23), ("6 Nov 12:00", 6, 12))))
    w("  - The largest step, 4 Nov in the 16:00 UTC hour, 100.76 to 94.83 (-5.9 percent), is not on an expiry date, the minute feed shows "
      "no return to 100 and no two level pattern, and it stays at 94 to 95 afterwards. A real move.")
    w("  - FRED Dated Brent spot, with no contract roll in it: 2 Nov %.2f, 3 Nov %.2f, 4 Nov %.2f (%+.1f percent from 2 Nov to 4 Nov), the same fall. "
      "So the fall is the market (a 2 Nov headline in the banked feed B news reads \"Oil drops 6%% as Iran signals openness to peace talks\")."
      % (daily["2026-11-02"], daily["2026-11-03"], daily["2026-11-04"], (daily["2026-11-04"] / daily["2026-11-02"] - 1) * 100))
    w("  - The layer correctly leaves it alone: it is outside every roll window and fails the flip flop test. (tests/test_rolls.py "
      "has this exact step with a flip flop shape added, outside a window, as a case that must not be adjusted.)")
    w("")

    moves = hourly_moves(rows, parse_utc("2026-11-30T18:00:00+00:00"), parse_utc("2026-12-01T02:00:00+00:00"))
    w("6. THE DETECTION RULE AND WHY THE THRESHOLD IS WHAT IT IS (src/rolls.py)")
    w("  Inside the roll window (one hour before the ICE expiry, 19:30 London on the last business day of the month, to three days "
      "after that date) all three must hold: (a) a step of at least %.1f percent between consecutive quotes no more than %.0f hours apart; "
      "(b) a later quote within %.2f dollars of the old level (the expired contract re-served), inside %.0f hours; (c) after that, a quote at "
      "the new level again. A step with no flip flop is never classed as a roll, so a real crash on expiry day is left alone."
      % (rolls.STEP_PCT, rolls.MAX_STEP_GAP_HOURS, rolls.RETURN_TOL, rolls.FLIP_HOURS))
    w("  Threshold: %d hourly spaced market open moves in the log, leaving out the roll hours: median %.2f percent, 90th %.2f, 95th %.2f, 99th %.2f, "
      "largest %.2f. Any hourly move over %.1f percent is therefore more than 1.4 times the largest ordinary one. The gaps seen at "
      "month ends are 3.5 to 5.6 percent. Nothing in the clean log gets near the threshold, and the real 4 Nov crash (5.9 percent in an hour) "
      "does clear it, which is why the threshold alone is not enough and the flip flop is required."
      % (len(moves), statistics.median(moves), pct(moves, .9), pct(moves, .95), pct(moves, .99), max(moves), rolls.STEP_PCT))
    w("  Live behaviour (hourly run): outside a window nothing changes. Inside one, a step of the right size is not acted on for "
      "that one run (no stop, no entry). If the old level then re-appears and the new level returns, the roll is confirmed, the open "
      "position's entry and best price drop by the gap once (state column roll_applied stops it happening twice) and re-served old "
      "prices are moved onto the new contract. If the step simply persists it is released as a real move on the next run, so the "
      "worst case is one hour of delay on a stop in the few days around an expiry. When a step is flagged the minute level range "
      "(one OilPriceAPI call) is read for the old level re-served, which can confirm at once. Next expiry: %s (after the race ends on 2026-12-20)."
      % rolls.last_business_day(2026, 12).isoformat())
    w("")

    w("7. WHAT IS NOT PROVEN, AND WHAT THE FIX DOES NOT DO")
    for line in (
        "The gap is an estimate. 4.82 is the logged old print minus the first logged new print. Minute pairs put it between about 4.7 and 5.0. A real roll would use the actual spread at the roll moment; every standing that spans it carries that uncertainty (about $0.2 a barrel, 0.2 percent).",
        "Sep 30 and Oct 30 are suspected rolls and are not adjusted. Anything that spans them (the v1 rows) still contains them.",
        "The vendor's metadata calls this series \"ICE Brent Crude front-month futures\". That is consistent with the diagnosis but is the vendor's own label, not proof.",
        "The feed B backtest was built from the minute feed sampled at the latest print at or before :05. That sampling showed the old level only (95.62 at 21:05, 22:05, 23:05, 00:05) and then jumped to 90.7 at 01:05, so the roll is visible there only through the committed table, not through a flip flop in its own rows.",
        "Forward move columns (price_1h to price_72h, move_*): rows whose horizon spans the roll are recomputed on the row's own contract basis in the layer (src/rolls.py adjust_rows). scripts/analyse.py, hypotheses.py, replay.py, trade_story.py and the feed B backtest's prediction section read rows through the layer. scripts/stress.py and scripts/reliability.py still read raw rows, so their tests include the few rows around 30 Nov with unadjusted moves.",
        "The ma200 and vol20_pct context columns are not adjusted (a 200 day mean moves by 5/200 percent on a 5 percent step; vol20 would see the jump as one large day). Bot 16 and the trend bots compare the price with ma200 on the contract basis in force at the time.",
        "Positions the live main run holds (the sheet state and trades tabs) were not open on 30 Nov, so no live position needed repairing. Trades already written to the sheet's trades tab were not edited.",
    ):
        w("  - " + line)
    return "\n".join(out) + "\n"


def trade_text(t: dict) -> str:
    return "%s %s at %.2f -> %s at %.2f (%s) pnl %+.2f/bbl %+.2f%%" % (
        t["side"], str(t["entry_utc"])[5:16], t["entry_price"] or 0.0, str(t["exit_utc"])[5:16], t["exit_price"] or 0.0,
        t["reason"], t["pnl_usd"], t["pnl_pct"])


def open_text(position, info) -> str:
    if not position.is_open:
        return "flat"
    shown = (info.get("open_roll") or {}).get("entry_price", position.entry_price)
    return "%s from %.2f (opened %s)%s" % (position.side, shown, str(position.entry_utc)[5:16],
                                          (", entry moved to %.2f for the roll" % position.entry_price) if info.get("open_roll") else "")


def all_runs(raw_rows: List[dict]) -> dict:
    race = leaderboard.race_rows(raw_rows)
    c2 = leaderboard.cohort2_rows(raw_rows)
    out = {}
    for bot in leaderboard.ALL_BOTS + [leaderboard.REFERENCE_BOT]:
        use = race if bot.get("cohort", 1) == 1 else c2
        trades, position, info = leaderboard.run_bot_full(bot, use, use_scorer_b=False)
        out[bot["key"]] = (bot, trades, position, info, use)
    table = leaderboard.standings(raw_rows, with_luck=False, use_scorer_b=False)
    bal = {b["key"]: b for b in table["bots"]}
    c2t = table["cohort2"]
    bal.update({b["key"]: b for b in c2t["bots"]})
    bal[leaderboard.REFERENCE_BOT["key"]] = c2t["reference"]
    return {"runs": out, "balances": bal, "table": table}


def restated() -> str:
    raw_rows = read("backup/signals.csv")
    saved = rolls._CACHE.get("rolls")
    rolls._CACHE["rolls"] = []
    before = all_runs(raw_rows)
    rolls._CACHE["rolls"] = rolls.load_table()
    after = all_runs(raw_rows)
    rolls._CACHE["rolls"] = saved if saved is not None else rolls.load_table()

    last = leaderboard.race_rows(raw_rows)[-1]["run_utc"]
    out: List[str] = []
    w = out.append
    w("CONTRACT ROLL: STANDINGS RESTATED, BEFORE AND AFTER")
    w("=" * 78)
    w("Rows: backup/signals.csv up to %s UTC (%d race rows, cohort 2 from %s). Written by scripts/roll_reports.py." % (
        last[:16], len(leaderboard.race_rows(raw_rows)), (leaderboard.cohort2_rows(raw_rows) or [{}])[0].get("run_utc", "")[:16]))
    w("BEFORE = every price as logged, the replay as it ran until now. AFTER = the roll layer on (data/contract_rolls.csv): the "
      "30 Nov roll gap of $%.2f is neither profit nor loss, no stop fires on it, re-served old contract prices are moved onto the new "
      "contract. Rules, bars, stops and costs are identical in both." % rolls.load_table()[0].gap)
    w("Each bot starts with 100 and stakes its whole balance on each trade. 'Now' marks any open position at the last logged price.")
    w("Everything here is on scorer A (the roll effect only). From 2 Dec 15:05 UTC Bots 1, 2, 6 and 7 to 15 read scorer B; none of them had traded, "
      "and none has since, so this table does not change by it.")
    w("")
    hdr = "  %-34s %9s %9s %7s %7s  %s"
    w(hdr % ("bot", "before", "after", "trades", "trades", "open position, before  ->  after"))
    w(hdr % ("", "$100 now", "$100 now", "before", "after", ""))
    for bot in leaderboard.ALL_BOTS + [leaderboard.REFERENCE_BOT]:
        k = bot["key"]
        b, a = before["balances"][k], after["balances"][k]
        _, _, pb, ib, _ = before["runs"][k]
        _, _, pa, ia, _ = after["runs"][k]
        label = ("Reference: Bot 1 same window" if bot.get("reference") else bot["label"])
        marker = "  *" if (abs(b["balance_now"] - a["balance_now"]) > 0.005 or b["trades"] != a["trades"]) else ""
        w(hdr % (label[:34], "%.2f" % b["balance_now"], "%.2f" % a["balance_now"], b["trades"], a["trades"],
                 "%s  ->  %s%s" % (open_text(pb, ib), open_text(pa, ia), marker)))
    bb, ab = before["table"]["benchmark"], after["table"]["benchmark"]
    w(hdr % ("Buy and hold (race window)", "%.2f" % bb["balance_now"], "%.2f" % ab["balance_now"], "-", "-",
             "Brent %.2f -> %.2f (%+.2f%%)  ->  %.2f -> %.2f (%+.2f%%)" % (bb["first_price"], bb["last_price"], bb["pct"], ab["first_price"], ab["last_price"], ab["pct"])))
    b2, a2 = before["table"]["cohort2"]["benchmark"], after["table"]["cohort2"]["benchmark"]
    w(hdr % ("Buy and hold (cohort 2 window)", "%.2f" % b2["balance_now"], "%.2f" % a2["balance_now"], "-", "-",
             "Brent %.2f -> %.2f (%+.2f%%)  ->  %.2f -> %.2f (%+.2f%%)" % (b2["first_price"], b2["last_price"], b2["pct"], a2["first_price"], a2["last_price"], a2["pct"])))
    w("  * = changed by the roll layer. Bots 1 to 6 race from the first v2 row; bots 7 to 16 and the reference from the first row with a context_version.")
    w("")
    w("EVERY AFFECTED TRADE (a trade is affected if its list or open position differs)")
    for bot in leaderboard.ALL_BOTS + [leaderboard.REFERENCE_BOT]:
        k = bot["key"]
        _, tb, pb, ib, _ = before["runs"][k]
        _, ta, pa, ia, _ = after["runs"][k]
        lb = [trade_text(t) for t in tb] + (["OPEN " + open_text(pb, ib)] if pb.is_open else [])
        la = [trade_text(t) for t in ta] + (["OPEN " + open_text(pa, ia)] if pa.is_open else [])
        if lb == la:
            continue
        w("  %s" % (bot["label"] if not bot.get("reference") else "Reference: Bot 1 same window"))
        # the same trades as Bot 3, shown once for bots that share them
        w("    before:")
        for line in lb:
            w("      " + line)
        w("    after:")
        for line in la:
            w("      " + line)
        if pa.is_open and after["balances"][k]["open"]:
            w("      (open now: unrealised %+.2f/bbl, $100 is now %.2f)" % (after["balances"][k]["open"]["unrealised_usd"] or 0.0, after["balances"][k]["balance_now"]))
    w("")
    w("WHAT WAS NOT ADJUSTED")
    w("  - Trades that closed before the roll, and trades that opened after it, are exactly as before (the layer only moves positions that were open at the roll).")
    w("  - Bots 7 to 15 and the reference had no trade and no open position either way, so nothing to restate for them.")
    w("  - The suspected 30 Sep and 30 Oct steps are not applied (see backtest/roll_fault_report.txt). They are before the race.")
    w("  - The sheet's `signals`, `trades`, `state` tabs keep what was logged. The live bot 1 (state and trades tabs) had no position at the roll.")
    w("  - A gap of $%.2f is an estimate (minute pairs say 4.7 to 5.0), so every restated figure carries about 0.2 percent of uncertainty on a position that spans the roll." % rolls.load_table()[0].gap)
    return "\n".join(out) + "\n"


def main() -> int:
    with open(REPORT, "w", encoding="utf-8") as fh:
        fh.write(fault_report())
    with open(RESTATED, "w", encoding="utf-8") as fh:
        fh.write(restated())
    print("wrote %s and %s" % (REPORT, RESTATED))
    return 0


if __name__ == "__main__":
    sys.exit(main())
