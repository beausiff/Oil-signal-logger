"""Build the own-log episodes of data/playbook.md from the bot's own log (backup/signals.csv).

    python -m scripts.playbook_build            # print the episodes
    python -m scripts.playbook_build --write    # rewrite the block between the own-log markers in data/playbook.md

An episode is a run of hours (gaps of 12 hours or less) in which scorer A or scorer B had a call of 4 or more either
way. What happened is read from the roll adjusted price moves already in the log; the lesson sentence is chosen by a
fixed rule from those numbers (did Brent move the way the call pointed over the next 24 and 72 hours, and had it
already moved that way in the 24 hours before). Nothing is invented: every number is in the log. An episode is only
written once its 72 hour move is known, and carries `known` (first call plus 72 hours) so the backtest never shows the
judge an episode that had not finished by the hour it scores.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional

from src import rolls
from src.outcomes import parse_utc, to_float
from src.signals import selfgrade

ROOT = Path(__file__).resolve().parent.parent
SIGNALS = ROOT / "backup" / "signals.csv"
PLAYBOOK = ROOT / "data" / "playbook.md"
BEGIN, END = "<!-- own-log:begin -->", "<!-- own-log:end -->"
MIN_CALL = 4
MIN_PEAK = 5          # an episode needs a call of this size, or MIN_HOURS hours at MIN_CALL
MIN_HOURS = 3
CLUSTER_GAP_HOURS = 12
TAGS_OF_TOPIC = {
    "hormuz_shipping": ["tanker", "hormuz", "shipping"],
    "ceasefire_talks": ["ceasefire", "de-escalation", "talks"],
    "strikes_attacks": ["strike", "attack"],
    "supply_opec": ["supply", "opec"],
    "demand_macro": ["demand"],
    "us_politics": ["politics", "vote"],
}


def load_rows(path: Path = SIGNALS) -> List[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows.sort(key=lambda r: r["run_utc"])
    return rolls.adjust_rows(rows)


def _strength(row: dict) -> Optional[float]:
    best = None
    for col in ("score", "score_b2"):
        v = to_float(row.get(col))
        if v is not None and (best is None or abs(v) > abs(best)):
            best = v
    return best


def _prior_move(rows: List[dict], i: int, hours: float = 24.0) -> Optional[float]:
    t = parse_utc(rows[i]["run_utc"])
    p = to_float(rows[i].get("brent_price"))
    if t is None or p is None:
        return None
    target = t - timedelta(hours=hours)
    ref = None
    for r in rows[:i]:
        rt = parse_utc(r["run_utc"])
        rp = to_float(r.get("brent_price"))
        if rt is not None and rp is not None and rt <= target:
            ref = rp
    return (p / ref - 1.0) * 100.0 if ref else None


def episodes(rows: List[dict]) -> List[dict]:
    clusters: List[List[int]] = []
    last_t = None
    for i, r in enumerate(rows):
        s = _strength(r)
        t = parse_utc(r["run_utc"])
        if s is None or abs(s) < MIN_CALL or t is None:
            continue
        if last_t is not None and clusters and (t - last_t) <= timedelta(hours=CLUSTER_GAP_HOURS):
            clusters[-1].append(i)
        else:
            clusters.append([i])
        last_t = t
    out = []
    for idx in clusters:
        first = rows[idx[0]]
        peak_i = max(idx, key=lambda j: abs(_strength(rows[j]) or 0))
        peak = _strength(rows[peak_i])
        m = {h: to_float(first.get("move_%s_pct" % h)) for h in ("1h", "4h", "24h", "72h")}
        if m["72h"] is None or m["24h"] is None:
            continue                      # outcome not complete yet
        if str(first.get("market_open", "")).strip().upper() != "TRUE":
            continue                      # a closed market has no honest outcome columns
        if abs(peak) < MIN_PEAK and len(idx) < MIN_HOURS:
            continue                      # keep the playbook to the clear episodes
        t0 = parse_utc(first["run_utc"])
        sign = 1 if peak > 0 else -1
        prior = _prior_move(rows, idx[0])
        text = " ".join("%s %s" % (rows[j].get("key_headlines") or "", rows[j].get("reasoning") or "") for j in idx[:4])
        topics = selfgrade.topics_of(text)
        tags = ["own log", "bull call" if sign > 0 else "bear call"]
        for tp in topics:
            tags += TAGS_OF_TOPIC.get(tp, [])
        a, b2 = first.get("score") or "n/a", first.get("score_b2") or "n/a"
        out.append({"t0": t0, "price": to_float(first.get("brent_price")), "peak": peak, "sign": sign, "hours": len(idx),
                    "m": m, "prior": prior, "tags": tags, "a": a, "b2": b2,
                    "headline": re.sub(r"\s+", " ", (first.get("key_headlines") or "").split(" | ")[0])[:170]})
    return out


def lesson(ep: dict) -> str:
    sign, m24, m72, prior = ep["sign"], ep["m"]["24h"], ep["m"]["72h"], ep["prior"]
    side = "bullish" if sign > 0 else "bearish"
    if m24 is None:
        return "The 24 hour outcome was not logged."
    went = sign * m24
    pre = ""
    if prior is not None and sign * prior >= 2.0:
        pre = " Brent had already moved %+.1f%% the same way in the 24 hours before the call, so much of it was priced." % prior
    if went <= -0.5:
        return "The strong %s call marked an extreme: Brent moved %+.1f%% against it within 24 hours (%+.1f%% after 72 hours).%s" % (side, m24, m72, pre)
    if went >= 0.5:
        return "The strong %s call paid: Brent moved %+.1f%% the way it pointed within 24 hours (%+.1f%% after 72 hours).%s" % (side, m24, m72, pre)
    return "The strong %s call was not followed by a clear move: Brent %+.1f%% after 24 hours, %+.1f%% after 72 hours.%s" % (side, m24, m72, pre)


def render(ep: dict) -> str:
    t0 = ep["t0"]
    known = (t0 + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    pid = "own-%s-%s" % (t0.strftime("%Y%m%d%H"), "bull" if ep["sign"] > 0 else "bear")
    m = ep["m"]
    prior = "" if ep["prior"] is None else " Brent's move over the prior 24 hours: %+.1f%%." % ep["prior"]
    lines = [
        "## id: %s | date: %s | known: %s | tags: %s" % (pid, t0.strftime("%Y-%m-%d"), known, ", ".join(dict.fromkeys(ep["tags"]))),
        "Event: own log %s UTC: scorer A %s, scorer B %s (a run of %d hours with a call of 4 or more); Brent %.2f.%s Headline: %s"
        % (t0.strftime("%Y-%m-%d %H:%M"), ep["a"], ep["b2"], ep["hours"], ep["price"] or 0.0, prior, ep["headline"] or "n/a"),
        "Brent: after the first call, 1h %s, 4h %s, 24h %s, 72h %s (roll adjusted, percent)." % tuple(
            ("%+.2f" % m[h]) if m[h] is not None else "n/a" for h in ("1h", "4h", "24h", "72h")),
        "Lesson: %s" % lesson(ep),
        "Certainty: measured from the bot's own log, not a claim about the cause.",
        "",
    ]
    return "\n".join(lines)


def block(rows: List[dict]) -> str:
    eps = episodes(rows)
    return "\n".join(render(e) for e in eps)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--write", action="store_true")
    a = p.parse_args(argv)
    text = block(load_rows())
    if not a.write:
        print(text)
        return 0
    cur = PLAYBOOK.read_text(encoding="utf-8")
    head, rest = cur.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    PLAYBOOK.write_text(head + BEGIN + "\n" + text + "\n" + END + tail, encoding="utf-8")
    print("wrote %d own log episodes" % text.count("## id:"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
