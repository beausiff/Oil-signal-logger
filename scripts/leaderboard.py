"""Sixteen bots, two cohorts, one leaderboard. Version 2 of the experiment.

    python -m scripts.leaderboard

Every bot reads the same logged scores and prices and differs only in its
rules. They are computed by REPLAY over the `signals` rows, so there is no new
live state: the sheet's own state and trades tabs remain bot 1. Only rows
logged under rules_version "v2" race, and every bot starts flat at the first
of them.

With six bots one will lead by luck. A winner has to repeat in a second period
before it means anything, which is why bots 1 to 4 and 6 also get a luck p: how
often the same bot, run on the same prices with the scores slid round the clock
(scripts.replay.shuffled_strategy), matches or beats its real total.

Bots 7 to 16 were registered on 2026-11-25, after bots 1 to 6 had been racing
(bots 15 and 16 before the cohort 2 race started), and need the context columns (context_version c1, vol20_pct, ma200,
event_flags). Judging them on rows logged before they existed would be
cheating, so they form cohort 2: they race only over v2 rows from the first
row that has a context_version, each starting flat there. Cohort 1 (bots 1 to
6) is untouched. Cohort 2 also gets a reference entry, Bot 1's rules over the
same rows, so every new bot can be compared like for like. With 16 bots Bot 1
will lead some of the time by luck alone.

Writes backup/leaderboard.json and the `leaderboard` sheet tab, and every
closed trade and open position of every bot to backup/bot_trades.json and the
`bot_trades` tab. Never trades.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from src import config, rolls, rules, sheets
from src.outcomes import parse_utc, to_float
from src.sheets import SIGNALS
from scripts import replay

OUT_DIR = "backup"
TAB = "leaderboard"
BOT_TRADES_TAB = "bot_trades"
MIN_TRADES_FOR_LUCK = 10
MIN_ROWS_FOR_LUCK = 60
STARTING_BALANCE = 100.0   # pretend dollars each bot starts the race with, all of it staked on every trade

# Registered on 2026-11-22. Must not be edited during the race: changing a bot
# afterwards would mean it was chosen with the results in view.
BOTS = [
    {"key": "original", "label": "Bot 1: Original", "variant": {}},
    {"key": "hold_longer", "label": "Bot 2: Hold longer", "variant": {"use_reversal": False}},
    {"key": "lower_bar", "label": "Bot 3: Lower bar", "variant": {"entry": 4}},
    {"key": "lower_bar_hold", "label": "Bot 4: Lower bar + hold longer",
     "variant": {"entry": 4, "use_reversal": False}},
    {"key": "calendar", "label": "Bot 5: Calendar only", "calendar": True},   # reads no news
    {"key": "opposite", "label": "Bot 6: Opposite", "variant": {}, "negate": True},
]

# Bots 7 to 16 were registered on 2026-11-25, after bots 1 to 6 were racing. Must not be edited
# during the race, for the same reason: changing a bot afterwards would mean it
# was chosen with the results in view. Each differs from Bot 1 by one change
# unless stated. They are a separate list, not appended to BOTS, because
# scripts/build_page.py walks BOTS and needs rule text and a card for every
# entry; ALL_BOTS is the full registered order, 1 to 16.
NEW_BOTS = [
    {"key": "wide_stop", "label": "Bot 7: Wide stop", "cohort": 2,
     "variant": {"stop_pct": 8.0}},
    {"key": "vol_stop", "label": "Bot 8: Volatility stop", "cohort": 2,
     "variant": {"vol_stop_mult": 3.0}},
    {"key": "short_hold", "label": "Bot 9: Short hold", "cohort": 2,
     "variant": {"max_hold_hours": 24}},
    {"key": "fade_24h", "label": "Bot 10: Fade 24 hours", "cohort": 2,
     "variant": {"max_hold_hours": 24}, "negate": True},    # Bot 6 plus the time exit
    {"key": "trend_filter", "label": "Bot 11: Trend filter", "cohort": 2,
     "variant": {"trend_filter": True}},
    {"key": "event_standaside", "label": "Bot 12: Event stand aside", "cohort": 2,
     "variant": {"event_standaside": True}},
    {"key": "vol_size", "label": "Bot 13: Volatility size", "cohort": 2,
     "variant": {"vol_size": True}},
    {"key": "safeguards", "label": "Bot 14: Safeguards", "cohort": 2,
     "variant": {"vol_stop_mult": 3.0, "trend_filter": True,
                 "event_standaside": True, "vol_size": True}},
    # Bots 15 and 16 were added on 2026-11-25 as well, before the cohort 2 race
    # started (no row had a context_version yet), so they race from its first row.
    {"key": "trend_bar", "label": "Bot 15: Trend lowers the bar", "cohort": 2,
     "variant": {"trend_entry": 4}},
    {"key": "trend_only", "label": "Bot 16: Trend only", "cohort": 2,
     "trend_only": True},    # reads no news
]
ALL_BOTS = BOTS + NEW_BOTS

# Not a bot: Bot 1's rules over the cohort 2 rows, so every new bot has a like
# for like comparison.
REFERENCE_BOT = {"key": "original_same_window", "label": "Bot 1 over the same window",
                 "variant": {}, "cohort": 2, "reference": True}


# Bot 17 "Anticipation" (registered 2026-12-11, cohort 3). NOT in BOTS, NEW_BOTS or ALL_BOTS:
# it starts late, at the first live row that has its score, so it is not part of the race result
# and is only ever compared with Bot 1 and buy and hold over its own window. Rules: scripts/bot17.py.
BOT17 = {"key": "anticipation", "label": "Bot 17: Anticipation", "cohort": 3, "anticipation": True}
# Bot 1 exactly as it trades (scorer B from the switch), over Bot 17's rows. Same key as Bot 1 so
# it reads scorer B; it lives only in the cohort 3 section.
BOT1_SAME_WINDOW = dict(BOTS[0], label="Bot 1 over the same window", cohort=3)

# Bot 18 "Edge" (registered 2026-12-14, cohort 4). NOT in BOTS, NEW_BOTS, ALL_BOTS or SCORER_B_BOTS: it starts late,
# at the first live row that has its score, so it is not part of the race result and is only ever compared with
# Bot 1, Bot 17 and buy and hold over its own window. Rules: scripts/bot18.py. Never mirrored to OANDA.
BOT18 = {"key": "edge", "label": "Bot 18: Edge", "cohort": 4, "edge": True}
BOT1_SAME_WINDOW4 = dict(BOTS[0], label="Bot 1 over the same window", cohort=4)
BOT17_SAME_WINDOW4 = dict(BOT17, label="Bot 17 over the same window", cohort=4)

# Bot 19 "Panel" (registered 2026-12-14, cohort 5). NOT in BOTS, NEW_BOTS, ALL_BOTS or SCORER_B_BOTS: it starts late, at the
# first live row that has its score, so it is not part of the race result and is only ever compared with Bot 1, Bot 17,
# Bot 18 and buy and hold over its own window. Rules: scripts/bot19.py. Never mirrored to OANDA.
BOT19 = {"key": "panel", "label": "Bot 19: Panel", "cohort": 5, "panel": True}
BOT1_SAME_WINDOW5 = dict(BOTS[0], label="Bot 1 over the same window", cohort=5)
BOT17_SAME_WINDOW5 = dict(BOT17, label="Bot 17 over the same window", cohort=5)
BOT18_SAME_WINDOW5 = dict(BOT18, label="Bot 18 over the same window", cohort=5)


# ---------------------------------------------------------------- scorer B --
# The owner's decision on 2026-12-02, in the middle of the race: the bots that had not
# traded at all (Bots 1, 2, 6 and 7 to 15) read scorer B instead of scorer A from the
# switch time on. Scorer A marked a building crisis down as "already priced", so the
# news bots almost never reached their entry bar while oil rose. Only the score they
# read changes: their bars, stops, holds, filters and costs are exactly as registered,
# and Bot 6 and Bot 10 negate whatever score they read, as their definitions say.
# Bots 3, 4, 5 and 16 had traded and stay on scorer A (5 and 16 read no news). The
# reference (Bot 1's rules over the cohort 2 rows) stays on scorer A as the control.
# Before the switch these bots' history is unchanged (no trades, $100).
# Scorer B is a different prompt on the same headlines (src/scorer.py). It is not
# feed B, a different news source (src/feed_b.py), and the feed B twins stay on scorer A.
SCORER_B_BOTS = ("original", "hold_longer", "opposite",
                 "wide_stop", "vol_stop", "short_hold", "fade_24h", "trend_filter",
                 "event_standaside", "vol_size", "safeguards", "trend_bar")
SCORER_B_SWITCH_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "scorer_b_switch.txt")


def score_source(bot: dict) -> str:
    """"A" or "B": which scorer this bot reads."""
    return "B" if bot["key"] in SCORER_B_BOTS and not bot.get("reference") else "A"


def scorer_b_switch(rows: List[dict]) -> Optional[str]:
    """run_utc of the first row that has a scorer B score: the time the bots switched.

    Read from the committed file data/scorer_b_switch.txt once it has been recorded
    (first line, a run_utc). Until then it is found from the rows themselves, so the
    standings do not wait for a commit. None before any row has a scorer B score."""
    try:
        with open(SCORER_B_SWITCH_PATH, encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if text and not text.startswith("#"):
                    return text
    except OSError:
        pass
    found = [str(r.get("run_utc", "")) for r in rows if str(r.get("score_b2", "")).strip() != ""]
    return min(found) if found else None


def effective_rows(bot: dict, rows: List[dict], use_scorer_b: bool = True) -> List[dict]:
    """The rows as this bot reads them: from the switch time on, a scorer B bot sees
    score_b2 and confidence_b2 in place of score and confidence (a blank scorer B
    score is no signal, exactly like a blank scorer A score). Rows without the
    scorer B columns (feed B rows, the backtest) are never touched."""
    if not use_scorer_b or score_source(bot) != "B":
        return rows
    switch = parse_utc(scorer_b_switch(rows) or "")
    if switch is None:
        return rows
    out = []
    for row in rows:
        when = parse_utc(str(row.get("run_utc", "")))
        if "score_b2" in row and when is not None and when >= switch:
            row = dict(row, score=row.get("score_b2", ""), confidence=row.get("confidence_b2", ""),
                       direction="", score_source="scorer_b")
        out.append(row)
    return out


def race_rows(rows: List[dict]) -> List[dict]:
    """Rows logged under v2, in time order, with the contract roll layer applied.

    The raw logged prices stay in the sheet. Where data/contract_rolls.csv lists a
    roll (the vendor switching to the next ICE Brent month, a jump that is not a
    market move), src.rolls puts every price on the latest contract basis so a
    roll gap is neither profit nor loss and cannot trigger a stop. Everything that
    replays rows, the standings, the paired feed B comparison, the bot_trades
    report, the buy and hold benchmark and the race page, reads rows through here."""
    out = [r for r in rows if str(r.get("rules_version", "")).strip().startswith("v2")]
    out.sort(key=lambda r: str(r.get("run_utc", "")))
    try:
        return rolls.adjust_rows(out)
    except Exception:  # noqa: BLE001 - never lose the standings over the roll layer
        return out


def negated(rows: List[dict]) -> List[dict]:
    """Every score flipped, confidence unchanged: shorts where the original buys."""
    out = []
    for row in rows:
        score = to_float(row.get("score"))
        out.append(dict(row, score=str(-int(score))) if score is not None else dict(row))
    return out


def cohort2_rows(rows: List[dict]) -> List[dict]:
    """The race rows from the first one that has a context_version onward.

    Empty until the logger has written one. Rows after the first are kept even
    if one of them lacks the marker: the cohort starts once and stays started.
    """
    race = race_rows(rows)
    for i, row in enumerate(race):
        if str(row.get("context_version") or "").strip():
            return race[i:]
    return []


def cohort3_rows(rows: List[dict]) -> List[dict]:
    """The race rows from the first one that has a Bot 17 score onward. Empty until the logger
    has written one. Once started it stays started."""
    race = race_rows(rows)
    for i, row in enumerate(race):
        if str(row.get("score_b17", "")).strip() != "":
            return race[i:]
    return []


def cohort4_rows(rows: List[dict]) -> List[dict]:
    """The race rows from the first one that has a Bot 18 score onward. Empty until the logger has written one."""
    race = race_rows(rows)
    for i, row in enumerate(race):
        if str(row.get("score_b18", "")).strip() != "":
            return race[i:]
    return []


def cohort5_rows(rows: List[dict]) -> List[dict]:
    """The race rows from the first one that has a Bot 19 score onward. Empty until the logger has written one."""
    race = race_rows(rows)
    for i, row in enumerate(race):
        if str(row.get("score_b19", "")).strip() != "":
            return race[i:]
    return []


def run_bot_full(bot: dict, rows: List[dict], use_scorer_b: bool = True):
    """(closed trades, open position, info) for one bot. info carries the
    missing input counter and the open trade's size and stop width. A bot on
    scorer B reads scorer B's score from the switch time (see SCORER_B_BOTS);
    use_scorer_b=False gives every bot scorer A, which the feed B pairs use."""
    return _run_core(bot, effective_rows(bot, rows, use_scorer_b))


def _run_core(bot: dict, rows: List[dict]):
    """run_bot_full on rows whose score columns are already what the bot reads."""
    if bot.get("panel"):
        from scripts import bot19
        info = {}
        trades, position, _ = bot19.replay(rows, info=info)
        return trades, position, info
    if bot.get("edge"):
        from scripts import bot18
        info = {}
        trades, position, _ = bot18.replay(rows, info=info)
        return trades, position, info
    if bot.get("anticipation"):
        from scripts import bot17
        info = {}
        trades, position, _ = bot17.replay(rows, info=info)
        return trades, position, info
    if bot.get("calendar"):
        info = {}
        trades, position = replay.calendar_only(rows, use_stop=False, with_position=True, info=info)
        return trades, position, info
    if bot.get("trend_only"):
        info = {}
        trades, position = replay.trend_only(rows, with_position=True, info=info)
        return trades, position, info
    if bot.get("negate"):
        rows = negated(rows)
    info = {}
    trades, position, _ = replay.replay_variant(rows, info=info, **bot.get("variant", {}))
    return trades, position, info


def run_bot(bot: dict, rows: List[dict], use_scorer_b: bool = True):
    """(closed trades, open position) for one bot over the race rows."""
    trades, position, _ = run_bot_full(bot, rows, use_scorer_b)
    return trades, position


def last_price(rows: List[dict]) -> Optional[float]:
    for row in reversed(rows):
        value = to_float(row.get("brent_price"))
        if value is not None:
            return value
    return None


def first_price(rows: List[dict]) -> Optional[float]:
    for row in rows:
        value = to_float(row.get("brent_price"))
        if value is not None:
            return value
    return None


def sized_usd(trade: dict) -> float:
    """The trade's dollars at its size. Trades with no size are size 1, untouched."""
    return trade["pnl_usd"] * trade["size"] if "size" in trade else trade["pnl_usd"]


def sized_pct(trade: dict) -> float:
    return trade["pnl_pct"] * trade["size"] if "size" in trade else trade["pnl_pct"]


def _sized_trades(trades: List[dict]) -> List[dict]:
    return [dict(t, pnl_usd=sized_usd(t)) if "size" in t else t for t in trades]


def luck_p(bot: dict, race: List[dict], real_total: float, use_scorer_b: bool = True) -> Optional[float]:
    """Share of circular score shifts that match or beat the real total.

    Deterministic: the shifts are every offset, there is no random draw. The
    shuffle moves only score and confidence, so ma200, vol20_pct and
    event_flags stay with the prices they were logged beside. A negated bot is
    negated after the shift, as it is in the real run, and a sized bot's
    shifted totals are sized the same way as its real total.
    """
    # The shift moves the scores the bot actually reads, so scorer B rows are
    # swapped in first and the shifted copies are run as they are.
    seen = effective_rows(bot, race, use_scorer_b)
    totals = replay.shuffled_strategy(
        seen, runner=lambda scratch: (_sized_trades(_run_core(bot, scratch)[0]),))
    if not totals:
        return None
    beaten = sum(1 for t in totals if t >= real_total)
    return (beaten + 1) / (len(totals) + 1)


def compound(trades: List[dict], start: float = STARTING_BALANCE) -> float:
    """Balance after the closed trades, whole balance staked each time (pnl_pct includes the spread).

    A trade with a size stakes size times the balance, so its return is
    pnl_pct * size. Trades without a size are size 1.
    """
    balance = start
    for t in trades:
        balance *= 1.0 + sized_pct(t) / 100.0
    return balance


def _luck(bot: dict, race: List[dict], trades: List[dict], total: float, with_luck: bool,
          use_scorer_b: bool = True):
    if bot.get("calendar") or bot.get("trend_only"):
        return None, "n/a, reads no news"
    if len(trades) < MIN_TRADES_FOR_LUCK:
        return None, "need %d trades" % MIN_TRADES_FOR_LUCK
    if len(race) < MIN_ROWS_FOR_LUCK:
        return None, "need %d rows" % MIN_ROWS_FOR_LUCK
    if not with_luck:
        return None, "see analysis run"
    p = luck_p(bot, race, total, use_scorer_b)
    return p, ("" if p is not None else "too few rows to shift")


def _bot_entry(bot: dict, race: List[dict], now_price: Optional[float], with_luck: bool,
               use_scorer_b: bool = True) -> dict:
    trades, position, info = run_bot_full(bot, race, use_scorer_b)
    total = sum(sized_usd(t) for t in trades)
    balance = compound(trades)
    balance_now = balance
    open_position = None
    if position.is_open:
        unrealised = None
        size = (info.get("open") or {}).get("size")
        if now_price is not None and position.entry_price is not None:
            unrealised, unrealised_pct = rules.trade_pnl(
                position.side, position.entry_price, now_price, parse_utc(position.entry_utc or ""),
                parse_utc(str(race[-1].get("run_utc", ""))) if race else None)
            if size is not None:
                unrealised, unrealised_pct = unrealised * size, unrealised_pct * size
            balance_now = balance * (1.0 + unrealised_pct / 100.0)
        open_position = {"side": position.side, "entry_price": position.entry_price,
                         "entry_utc": position.entry_utc, "unrealised_usd": unrealised}
        if size is not None:
            open_position["size"] = size

    p, note = _luck(bot, race, trades, total, with_luck, use_scorer_b)
    usd = [sized_usd(t) for t in trades]
    entry = {
        "key": bot["key"], "label": bot["label"], "cohort": bot.get("cohort", 1),
        "scorer": score_source(bot) if use_scorer_b else "A",
        "trades": len(trades),
        "winners": sum(1 for t in trades if t["pnl_usd"] > 0),
        "total_usd": round(total, 4),
        "total_pct": round(sum(sized_pct(t) for t in trades), 4),
        "balance": round(balance, 4), "balance_now": round(balance_now, 4),
        "worst_usd": min([u for u in usd if u < 0], default=0),
        "open": open_position,
        "luck_p": p, "luck_note": note,
    }
    if entry["cohort"] == 2:
        entry.update({"state": "running",
                      "missing_input_decisions": info.get("missing_input_decisions", 0),
                      "missing_by_feature": info.get("missing_by_feature", {}),
                      "blocked_entries": info.get("blocked_entries", {})})
        if bot.get("reference"):
            entry["reference"] = True
    return entry


def _not_started_entry(bot: dict) -> dict:
    entry = {"key": bot["key"], "label": bot["label"], "cohort": 2, "scorer": score_source(bot),
             "trades": 0, "winners": 0,
             "total_usd": 0, "total_pct": 0, "balance": STARTING_BALANCE, "balance_now": STARTING_BALANCE,
             "worst_usd": 0, "open": None, "luck_p": None, "luck_note": "not started",
             "state": "not started", "missing_input_decisions": 0, "missing_by_feature": {},
             "blocked_entries": {}}
    if bot.get("reference"):
        entry["reference"] = True
    return entry


def _benchmark(race: List[dict], now_price: Optional[float]) -> dict:
    first = first_price(race)
    if first is not None and race:
        # Buy and hold across a contract roll: the first price is put on the
        # latest contract basis, so the roll gap is not counted as a loss.
        start_at, end_at = rolls.quote_time(race[0]), rolls.quote_time(race[-1])
        if start_at is not None and end_at is not None:
            first = round(first - rolls.gap_between(start_at, end_at), 4)
    benchmark = {"first_price": first, "last_price": now_price,
                 "usd": None, "pct": None,
                 "balance_now": STARTING_BALANCE if first and now_price is not None else None}
    if first and now_price is not None:
        benchmark["usd"] = round(now_price - first, 4)
        benchmark["pct"] = round((now_price - first) / first * 100.0, 4)
        benchmark["balance_now"] = round(STARTING_BALANCE * now_price / first, 4)
    return benchmark


def _cohort2_section(rows: List[dict], with_luck: bool, use_scorer_b: bool = True) -> dict:
    """Bots 7 to 16 plus the reference, over their own rows only."""
    race = cohort2_rows(rows)
    if not race:
        return {"started": False, "state": "not started",
                "note": "waiting for the first v2 row with a context_version",
                "rows": 0, "start_utc": "",
                "bots": [_not_started_entry(b) for b in NEW_BOTS],
                "reference": _not_started_entry(REFERENCE_BOT), "benchmark": None}
    now_price = last_price(race)
    return {"started": True, "state": "running", "note": "",
            "rows": len(race), "start_utc": str(race[0].get("run_utc", "")),
            "bots": [_bot_entry(b, race, now_price, with_luck, use_scorer_b) for b in NEW_BOTS],
            "reference": _bot_entry(REFERENCE_BOT, race, now_price, with_luck, use_scorer_b),
            "benchmark": _benchmark(race, now_price)}


def _cohort3_section(rows: List[dict], use_scorer_b: bool = True) -> dict:
    """Bot 17, Bot 1 and buy and hold over Bot 17's own rows. Not part of the race result."""
    race = cohort3_rows(rows)
    note = ("Bot 17 starts late, at its first logged forecast, so it is compared only with Bot 1 and buy and hold "
            "over the same hours. It is not part of the race result. A few weeks of rows cannot show whether it works.")
    if not race:
        entry = _not_started_entry(BOT17)
        entry["cohort"] = 3
        return {"started": False, "state": "not started", "note": note, "rows": 0, "start_utc": "",
                "bot": entry, "bot1": None, "benchmark": None}
    now_price = last_price(race)
    bot17_entry = _bot_entry(BOT17, race, now_price, False, use_scorer_b)
    bot17_entry["luck_note"] = "not computed for Bot 17"
    bot17_entry["state"] = "running"
    bot1 = _bot_entry(BOT1_SAME_WINDOW, race, now_price, False, use_scorer_b)
    bot1["state"] = "running"
    return {"started": True, "state": "running", "note": note, "rows": len(race),
            "start_utc": str(race[0].get("run_utc", "")), "bot": bot17_entry, "bot1": bot1,
            "benchmark": _benchmark(race, now_price)}


def _cohort4_section(rows: List[dict], use_scorer_b: bool = True) -> dict:
    """Bot 18, Bot 1, Bot 17 and buy and hold over Bot 18's own rows. Not part of the race result."""
    race = cohort4_rows(rows)
    note = ("Bot 18 starts late, at its first logged forecast, so it is compared only with Bot 1, Bot 17 and buy and hold "
            "over the same hours. It is not part of the race result. A few weeks of rows cannot show whether it works.")
    if not race:
        entry = _not_started_entry(BOT18)
        entry["cohort"] = 4
        return {"started": False, "state": "not started", "note": note, "rows": 0, "start_utc": "",
                "bot": entry, "bot1": None, "bot17": None, "benchmark": None}
    now_price = last_price(race)
    bot18_entry = _bot_entry(BOT18, race, now_price, False, use_scorer_b)
    bot18_entry["luck_note"] = "not computed for Bot 18"
    bot18_entry["state"] = "running"
    bot1 = _bot_entry(BOT1_SAME_WINDOW4, race, now_price, False, use_scorer_b)
    bot1["state"] = "running"
    bot17_entry = _bot_entry(BOT17_SAME_WINDOW4, race, now_price, False, use_scorer_b)
    bot17_entry["luck_note"] = "not computed for Bot 17"
    bot17_entry["state"] = "running"
    return {"started": True, "state": "running", "note": note, "rows": len(race),
            "start_utc": str(race[0].get("run_utc", "")), "bot": bot18_entry, "bot1": bot1, "bot17": bot17_entry,
            "benchmark": _benchmark(race, now_price)}


def _cohort5_section(rows: List[dict], use_scorer_b: bool = True) -> dict:
    """Bot 19, Bot 1, Bot 17, Bot 18 and buy and hold over Bot 19's own rows. Not part of the race result."""
    race = cohort5_rows(rows)
    note = ("Bot 19 starts late, at its first logged view, so it is compared only with Bot 1, Bot 17, Bot 18 and buy and hold "
            "over the same hours. It is not part of the race result. A few weeks of rows cannot show whether it works.")
    if not race:
        entry = _not_started_entry(BOT19)
        entry["cohort"] = 5
        return {"started": False, "state": "not started", "note": note, "rows": 0, "start_utc": "",
                "bot": entry, "bot1": None, "bot17": None, "bot18": None, "benchmark": None}
    now_price = last_price(race)
    out = {}
    for key, bot, text in (("bot", BOT19, "Bot 19"), ("bot1", BOT1_SAME_WINDOW5, None), ("bot17", BOT17_SAME_WINDOW5, "Bot 17"),
                           ("bot18", BOT18_SAME_WINDOW5, "Bot 18")):
        entry = _bot_entry(bot, race, now_price, False, use_scorer_b)
        if text:
            entry["luck_note"] = "not computed for %s" % text
        entry["state"] = "running"
        out[key] = entry
    return dict({"started": True, "state": "running", "note": note, "rows": len(race), "start_utc": str(race[0].get("run_utc", "")),
                 "benchmark": _benchmark(race, now_price)}, **out)


def standings(rows: List[dict], with_luck: bool = True, use_scorer_b: bool = True) -> dict:
    """The table. with_luck=False skips the shifted null, which costs seconds.

    "bots" is cohort 1 (bots 1 to 6) exactly as before, each with cohort 1
    added. "cohort2" is the separate section for bots 7 to 16 and the reference.
    """
    race = race_rows(rows)
    switch = (scorer_b_switch(rows) or "") if use_scorer_b else ""
    if not race:
        return {"started": False, "bots": [], "benchmark": None,
                "race_rows": 0, "race_start": "", "scorer_b_switch_utc": switch,
                "cohort2": _cohort2_section(rows, with_luck, use_scorer_b),
                "cohort3": _cohort3_section(rows, use_scorer_b),
                "cohort4": _cohort4_section(rows, use_scorer_b),
                "cohort5": _cohort5_section(rows, use_scorer_b)}

    now_price = last_price(race)
    bots = [_bot_entry(bot, race, now_price, with_luck, use_scorer_b) for bot in BOTS]

    return {"started": True, "bots": bots, "benchmark": _benchmark(race, now_price),
            "race_rows": len(race), "race_start": str(race[0].get("run_utc", "")),
            "generated_utc": str(race[-1].get("run_utc", "")),
            "scorer_b_switch_utc": switch,
            "cohort2": _cohort2_section(rows, with_luck, use_scorer_b),
            "cohort3": _cohort3_section(rows, use_scorer_b),
            "cohort4": _cohort4_section(rows, use_scorer_b),
            "cohort5": _cohort5_section(rows, use_scorer_b)}


def ranked(table: dict) -> List[dict]:
    """Best balance first; ties keep bot number order (sorted is stable)."""
    return sorted(table["bots"], key=lambda b: -b["balance_now"])


def _open_text(bot: dict) -> str:
    o = bot["open"]
    if not o:
        return "flat"
    text = "%s from %s" % (o["side"], o["entry_price"])
    if o["unrealised_usd"] is not None:
        text += " (%+.2f)" % o["unrealised_usd"]
    return text


def _luck_text(bot: dict) -> str:
    return "%.3f" % bot["luck_p"] if bot["luck_p"] is not None else bot["luck_note"]


def ranked_cohort2(section: dict) -> List[dict]:
    """Cohort 2 bots, best balance first, ties in bot number order. The
    reference is not ranked: it is the yardstick, not a bot."""
    return sorted(section["bots"], key=lambda b: -b["balance_now"])


TAB_HEADER = ["rank", "bot", "$100 is now", "trades", "winners", "total_usd", "total_pct", "worst_usd",
              "open_side", "open_entry", "open_unrealised_usd", "luck_p", "luck_note", "cohort", "scorer"]


def _tab_row(rank, bot: dict) -> list:
    o = bot["open"] or {}
    return [rank, bot["label"], bot["balance_now"], bot["trades"], bot["winners"], bot["total_usd"],
            bot["total_pct"], bot["worst_usd"], o.get("side", "flat"),
            o.get("entry_price", ""), o.get("unrealised_usd", ""),
            bot["luck_p"] if bot["luck_p"] is not None else "", bot["luck_note"], bot.get("cohort", 1),
            bot.get("scorer", "A")]


def write_tab(client, table: dict, updated_utc: Optional[str] = None) -> None:
    """Overwrite the leaderboard tab: header, bots in rank order, blank row,
    benchmark row, updated_utc. Cohort 2 follows below as its own block: a
    title row, the same header, its bots in rank order, then the reference."""
    rows = [list(TAB_HEADER)]
    for rank, bot in enumerate(ranked(table), start=1):
        rows.append(_tab_row(rank, bot))
    rows.append([])
    b = table["benchmark"] or {}
    rows.append(["benchmark", "Buy and hold", b.get("balance_now") or "", "", "", b.get("usd", ""), b.get("pct", ""), "",
                 "", b.get("first_price", ""), b.get("last_price", ""), "", "first and last price", ""])
    rows.append(["updated_utc", updated_utc or datetime.now(timezone.utc).isoformat()])

    c2 = table.get("cohort2")
    if c2:
        rows.append([])
        rows.append(["cohort 2", "Bots 7 to 16, racing from the first row with a context_version",
                     c2["state"], "", "", "", "", "", "", "", "", "",
                     "started %s, %d rows" % (c2["start_utc"], c2["rows"]) if c2["started"] else c2["note"], 2])
        rows.append(list(TAB_HEADER))
        for rank, bot in enumerate(ranked_cohort2(c2), start=1):
            rows.append(_tab_row(rank if c2["started"] else "", bot))
        ref = c2["reference"]
        row = _tab_row("reference", dict(ref, label="%s (reference, not a bot)" % ref["label"]))
        rows.append(row)
    c3 = table.get("cohort3")
    if c3:
        rows.append([])
        rows.append(["cohort 3", "Bot 17: Anticipation. Starts late and is NOT part of the race result",
                     c3["state"], "", "", "", "", "", "", "", "", "",
                     "started %s, %d rows" % (c3["start_utc"], c3["rows"]) if c3["started"] else c3["note"], 3])
        rows.append(list(TAB_HEADER))
        rows.append(_tab_row("", c3["bot"]))
        if c3["started"]:
            rows.append(_tab_row("same window", dict(c3["bot1"], label="Bot 1 over the same window")))
            b3 = c3["benchmark"] or {}
            rows.append(["benchmark", "Buy and hold over the same window", b3.get("balance_now") or "", "", "",
                         b3.get("usd", ""), b3.get("pct", ""), "", "", b3.get("first_price", ""),
                         b3.get("last_price", ""), "", "first and last price", 3])
    c4 = table.get("cohort4")
    if c4:
        rows.append([])
        rows.append(["cohort 4", "Bot 18: Edge (late entry, not part of the race)",
                     c4["state"], "", "", "", "", "", "", "", "", "",
                     "started %s, %d rows" % (c4["start_utc"], c4["rows"]) if c4["started"] else c4["note"], 4])
        rows.append(list(TAB_HEADER))
        rows.append(_tab_row("", c4["bot"]))
        if c4["started"]:
            rows.append(_tab_row("same window", dict(c4["bot1"], label="Bot 1 over the same window")))
            rows.append(_tab_row("same window", dict(c4["bot17"], label="Bot 17 over the same window")))
            b4 = c4["benchmark"] or {}
            rows.append(["benchmark", "Buy and hold over the same window", b4.get("balance_now") or "", "", "",
                         b4.get("usd", ""), b4.get("pct", ""), "", "", b4.get("first_price", ""),
                         b4.get("last_price", ""), "", "first and last price", 4])
    c5 = table.get("cohort5")
    if c5:
        rows.append([])
        rows.append(["cohort 5", "Bot 19: Panel (late entry, not part of the race)",
                     c5["state"], "", "", "", "", "", "", "", "", "",
                     "started %s, %d rows" % (c5["start_utc"], c5["rows"]) if c5["started"] else c5["note"], 5])
        rows.append(list(TAB_HEADER))
        rows.append(_tab_row("", c5["bot"]))
        if c5["started"]:
            for key, name in (("bot1", "Bot 1"), ("bot17", "Bot 17"), ("bot18", "Bot 18")):
                rows.append(_tab_row("same window", dict(c5[key], label="%s over the same window" % name)))
            b5 = c5["benchmark"] or {}
            rows.append(["benchmark", "Buy and hold over the same window", b5.get("balance_now") or "", "", "",
                         b5.get("usd", ""), b5.get("pct", ""), "", "", b5.get("first_price", ""),
                         b5.get("last_price", ""), "", "first and last price", 5])
    rows.append(["scorer", "Bots 1, 2, 6 and 7 to 15 read scorer B from the switch time (owner's decision, 2026-12-02), "
                           "the others and the reference read scorer A",
                 "switch_utc", table.get("scorer_b_switch_utc", "")])
    # The tab was first made 30 x 12; the cohort 2 block needs more room.
    _ensure_grid(client, TAB, len(rows), len(TAB_HEADER))
    client.write_table(TAB, rows)


# ------------------------------------------------------- every bot trade --

BOT_TRADE_COLUMNS = ["bot", "cohort", "status", "side", "entry_utc", "entry_price", "entry_score",
                     "exit_utc", "exit_price", "exit_reason", "pnl_pct", "size", "pnl_pct_sized",
                     "hours_held", "stop_pct", "ma200", "vol20_pct", "event_flags", "mfe_pct", "mae_pct",
                     # Appended: the contract roll gap taken off this trade's entry price
                     # (src/rolls.py). entry_price is as logged, pnl_pct is after the rebase.
                     "roll_gap_applied",
                     # Appended: Bot 17's stated driver event for the trade (blank for every other bot).
                     "driver_event"]


def _context_by_row(rows: List[dict]) -> List[tuple]:
    """(ma200, vol20_pct, event_flags text) in force after each row, by the
    same carry forward rule the replay uses."""
    carry = replay.ContextCarry()
    out = []
    for row in rows:
        if parse_utc(row.get("run_chicago", "")) is not None:
            carry.observe(row)
        out.append((carry.ma200, carry.vol20_pct,
                    ";".join(sorted(carry.flags)) if carry.flags else ""))
    return out


def _excursions(rows: List[dict], first: int, last: int, side: str, entry_price: float) -> Tuple[float, float]:
    """(max favourable, max adverse) in percent of the entry price, at the rows
    from entry to exit that have a price. Before the spread. Adverse is <= 0.
    A row after a contract roll is put back on the entry's contract basis."""
    best = worst = 0.0
    entry_at = rolls.quote_time(rows[first]) if rows else None
    for row in rows[first:last + 1]:
        price = to_float(row.get("brent_price"))
        if price is None or not entry_price:
            continue
        at = rolls.quote_time(row)
        if entry_at is not None and at is not None:
            price += rolls.gap_between(entry_at, at)
        move = (price - entry_price) / entry_price * 100.0
        if side == "short":
            move = -move
        best, worst = max(best, move), min(worst, move)
    return round(best, 4), round(worst, 4)


def _hours_between(start_utc, end_utc) -> object:
    a, b = parse_utc(str(start_utc or "")), parse_utc(str(end_utc or ""))
    return round((b - a).total_seconds() / 3600.0, 1) if (a and b) else ""


def bot_trade_records(bot: dict, rows: List[dict]) -> List[dict]:
    """Every closed trade, then the open position if any, for one bot over its
    own rows. entry_score is the score the bot acted on, so negated for the
    opposite bots."""
    trades, position, info = run_bot_full(bot, rows)
    index = {str(r.get("run_utc", "")): i for i, r in enumerate(rows)}
    context = _context_by_row(rows)
    now_price = last_price(rows)
    out = []

    def record(status, t, exit_utc, exit_price, reason, pnl_pct, hours):
        i0 = index.get(str(t["entry_utc"]), 0)
        i1 = index.get(str(exit_utc), len(rows) - 1) if status == "closed" else len(rows) - 1
        mfe, mae = _excursions(rows, i0, i1, t["side"], t["entry_price"])
        ma200, vol, flags = context[i0] if context else (None, None, "")
        size = t.get("size", 1.0)
        out.append({
            "bot": bot["key"], "cohort": bot.get("cohort", 1), "status": status, "side": t["side"],
            "entry_utc": t["entry_utc"], "entry_price": t["entry_price"], "entry_score": t.get("entry_score", ""),
            "exit_utc": exit_utc, "exit_price": exit_price, "exit_reason": reason,
            "pnl_pct": pnl_pct, "size": size, "pnl_pct_sized": round(pnl_pct * size, 4),
            "hours_held": hours,
            "stop_pct": "" if (bot.get("calendar") or bot.get("trend_only")) else t.get("stop_pct", config.TRAILING_STOP_PCT),
            "ma200": "" if ma200 is None else ma200, "vol20_pct": "" if vol is None else vol,
            "event_flags": flags, "mfe_pct": mfe, "mae_pct": mae,
            "roll_gap_applied": t.get("roll_gap", 0),
            "driver_event": t.get("driver", ""),
        })

    for t in trades:
        hours = t.get("hours", "")
        if hours == "":
            hours = _hours_between(t["entry_utc"], t["exit_utc"])
        record("closed", t, t["exit_utc"], t["exit_price"], t["reason"], t["pnl_pct"], hours)
    if position.is_open:
        open_info = info.get("open") or {}
        t = {"side": position.side, "entry_utc": position.entry_utc, "entry_price": position.entry_price,
             "entry_score": position.entry_score}
        t.update({k: v for k, v in open_info.items() if k in ("stop_pct", "size")})
        if info.get("open_roll"):
            t["entry_price"], t["roll_gap"] = info["open_roll"]["entry_price"], info["open_roll"]["roll_gap"]
        last_utc = str(rows[-1].get("run_utc", "")) if rows else ""
        pct = (rules.trade_pnl(position.side, position.entry_price, now_price,
                               parse_utc(position.entry_utc or ""), parse_utc(last_utc))[1]
               if now_price is not None else "")
        record("open", t, "", now_price if now_price is not None else "", "open",
               pct, _hours_between(position.entry_utc, last_utc))
        if pct == "":
            out[-1]["pnl_pct_sized"] = ""
    return out


def bot_trades_report(rows: List[dict]) -> dict:
    """All 16 bots plus the reference: each over its own cohort's rows."""
    race = race_rows(rows)
    c2 = cohort2_rows(rows)
    records = []
    for bot in BOTS:
        records.extend(bot_trade_records(bot, race))
    for bot in NEW_BOTS + [REFERENCE_BOT]:
        records.extend(bot_trade_records(bot, c2) if c2 else [])
    c3 = cohort3_rows(rows)
    if c3:
        records.extend(bot_trade_records(BOT17, c3))
    c4 = cohort4_rows(rows)
    if c4:
        records.extend(bot_trade_records(BOT18, c4))
    c5 = cohort5_rows(rows)
    if c5:
        records.extend(bot_trade_records(BOT19, c5))
    return {"generated_utc": str(race[-1].get("run_utc", "")) if race else "",
            "race_rows": len(race), "cohort2_rows": len(c2),
            "cohort2_state": "running" if c2 else "not started",
            "cohort3_rows": len(c3), "cohort3_state": "running" if c3 else "not started",
            "cohort4_rows": len(c4), "cohort4_state": "running" if c4 else "not started",
            "cohort5_rows": len(c5), "cohort5_state": "running" if c5 else "not started",
            "columns": BOT_TRADE_COLUMNS, "trades": records}


def _ensure_grid(client, tab: str, n_rows: int, n_cols: int) -> None:
    """Best effort: make sure a real sheet's tab is big enough before a wide
    write. A no op for the fakes and the dry run, and never fatal."""
    sheet = getattr(client, "_sheet", None)
    if sheet is None:
        return
    try:
        try:
            ws = client.worksheet(tab)
        except Exception:  # noqa: BLE001 - missing tab: create it at the right size
            ws = sheet.add_worksheet(title=tab, rows=max(n_rows + 100, 200), cols=max(n_cols, 26))
            client._tabs[tab] = ws
            return
        if ws.row_count < n_rows + 20 or ws.col_count < n_cols:
            ws.resize(rows=max(ws.row_count, n_rows + 100), cols=max(ws.col_count, n_cols))
    except Exception:  # noqa: BLE001 - the write below reports its own failure
        pass


def write_bot_trades_tab(client, report: dict, updated_utc: Optional[str] = None) -> None:
    """Overwrite the bot_trades tab: header, one row per trade or open
    position, blank row, updated_utc."""
    rows = [list(BOT_TRADE_COLUMNS)]
    for t in report["trades"]:
        rows.append([t[c] for c in BOT_TRADE_COLUMNS])
    rows.append([])
    rows.append(["updated_utc", updated_utc or datetime.now(timezone.utc).isoformat()])
    _ensure_grid(client, BOT_TRADES_TAB, len(rows), len(BOT_TRADE_COLUMNS))
    client.write_table(BOT_TRADES_TAB, rows)


def print_table(table: dict) -> None:
    print("race started %s, %d race rows" % (table["race_start"], table["race_rows"]))
    print("scorer: Bots 1, 2, 6 and 7 to 15 read scorer B from %s (owner's decision, 2026-12-02), "
          "the other bots and the reference read scorer A" % (table.get("scorer_b_switch_utc") or "(no scorer B score logged yet)"))
    print("\n  %-4s %-32s %-6s %11s %6s %8s %12s %9s %10s  %-26s %s"
          % ("rank", "bot", "scorer", "$100 is now", "trades", "winners", "total $/bbl", "total %", "worst $", "open", "luck p"))
    for rank, bot in enumerate(ranked(table), start=1):
        print("  %-4d %-32s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s %s"
              % (rank, bot["label"], bot.get("scorer", "A"), bot["balance_now"], bot["trades"], bot["winners"], bot["total_usd"],
                 bot["total_pct"], bot["worst_usd"], _open_text(bot), _luck_text(bot)))
    b = table["benchmark"]
    if b and b["usd"] is not None:
        print("\n  buy and hold over the same window: %.2f to %.2f = %+.2f/bbl (%+.2f%%), $100 is now %.2f"
              % (b["first_price"], b["last_price"], b["usd"], b["pct"], b["balance_now"]))
    c2 = table.get("cohort2")
    if c2:
        if not c2["started"]:
            print("\n  cohort 2 (bots 7 to 16): not started, %s" % c2["note"])
        else:
            print("\n  cohort 2 (bots 7 to 16), %d rows from %s" % (c2["rows"], c2["start_utc"]))
            for rank, bot in enumerate(ranked_cohort2(c2), start=1):
                print("  %-4d %-32s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s %s  missing %d"
                      % (rank, bot["label"], bot.get("scorer", "A"), bot["balance_now"], bot["trades"], bot["winners"], bot["total_usd"],
                         bot["total_pct"], bot["worst_usd"], _open_text(bot), _luck_text(bot),
                         bot["missing_input_decisions"]))
            ref = c2["reference"]
            print("  ref  %-32s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s %s  (reference, not a bot)"
                  % (ref["label"], ref.get("scorer", "A"), ref["balance_now"], ref["trades"], ref["winners"], ref["total_usd"],
                     ref["total_pct"], ref["worst_usd"], _open_text(ref), _luck_text(ref)))
    c3 = table.get("cohort3")
    if c3:
        if not c3["started"]:
            print("\n  cohort 3 (Bot 17, starts late, not part of the race result): not started")
        else:
            print("\n  cohort 3 (Bot 17: starts late, NOT part of the race result), %d rows from %s" % (c3["rows"], c3["start_utc"]))
            for label, b in (("Bot 17", c3["bot"]), ("Bot 1 ", c3["bot1"])):
                print("  %s %-30s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s"
                      % (label, b["label"], b.get("scorer", "A"), b["balance_now"], b["trades"], b["winners"], b["total_usd"],
                         b["total_pct"], b["worst_usd"], _open_text(b)))
            bm = c3["benchmark"]
            if bm and bm["usd"] is not None:
                print("  buy and hold over the same hours: %.2f to %.2f (%+.2f%%), $100 is now %.2f"
                      % (bm["first_price"], bm["last_price"], bm["pct"], bm["balance_now"]))
    c4 = table.get("cohort4")
    if c4:
        if not c4["started"]:
            print("\n  cohort 4 (Bot 18: Edge, late entry, not part of the race): not started")
        else:
            print("\n  cohort 4 (Bot 18: Edge, late entry, NOT part of the race result), %d rows from %s" % (c4["rows"], c4["start_utc"]))
            for label, b in (("Bot 18", c4["bot"]), ("Bot 1 ", c4["bot1"]), ("Bot 17", c4["bot17"])):
                print("  %s %-30s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s"
                      % (label, b["label"], b.get("scorer", "A"), b["balance_now"], b["trades"], b["winners"], b["total_usd"],
                         b["total_pct"], b["worst_usd"], _open_text(b)))
            bm = c4["benchmark"]
            if bm and bm["usd"] is not None:
                print("  buy and hold over the same hours: %.2f to %.2f (%+.2f%%), $100 is now %.2f"
                      % (bm["first_price"], bm["last_price"], bm["pct"], bm["balance_now"]))
    c5 = table.get("cohort5")
    if c5:
        if not c5["started"]:
            print("\n  cohort 5 (Bot 19: Panel (late entry, not part of the race)): not started")
        else:
            print("\n  cohort 5 (Bot 19: Panel (late entry, not part of the race), NOT part of the race result), %d rows from %s" % (c5["rows"], c5["start_utc"]))
            for label, b in (("Bot 19", c5["bot"]), ("Bot 1 ", c5["bot1"]), ("Bot 17", c5["bot17"]), ("Bot 18", c5["bot18"])):
                print("  %s %-30s %-6s %11.2f %6d %8d %12.2f %8.2f%% %10.2f  %-26s"
                      % (label, b["label"], b.get("scorer", "A"), b["balance_now"], b["trades"], b["winners"], b["total_usd"],
                         b["total_pct"], b["worst_usd"], _open_text(b)))
            bm = c5["benchmark"]
            if bm and bm["usd"] is not None:
                print("  buy and hold over the same hours: %.2f to %.2f (%+.2f%%), $100 is now %.2f"
                      % (bm["first_price"], bm["last_price"], bm["pct"], bm["balance_now"]))
    print("\n  With 16 bots, one will lead by luck, and Bot 1 will often be it. "
          "A winner has to repeat in a second period.")


def _write_json(name: str, data: dict) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, sort_keys=True)
        handle.write("\n")
    print("wrote %s" % path)


def main() -> int:
    client = sheets.open_client(dry_run=False)
    rows = client.records(SIGNALS)
    table = standings(rows)
    if not table["started"]:
        print("race has not started: no v2 rows yet")
        return 0
    print_table(table)

    _write_json("leaderboard.json", table)
    report = bot_trades_report(rows)
    _write_json("bot_trades.json", report)

    try:
        write_tab(client, table)
    except Exception as exc:  # noqa: BLE001 - the printout and the file are the deliverable
        print("leaderboard tab not written: %s" % exc)
    try:
        write_bot_trades_tab(client, report)
    except Exception as exc:  # noqa: BLE001
        print("bot_trades tab not written: %s" % exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
