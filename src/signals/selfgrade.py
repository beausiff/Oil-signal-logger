"""Input 7: self grading. Every forecast (score A, score B, later Bot 17) is graded 24 hours later
against the realised roll adjusted Brent move, and a rolling track record is kept by story type.

Designed to be fed back to a scorer later: `track_record(records, now, topic)` is point in time
(only forecasts whose 24h grade was complete at `now` count) and `prompt_block` renders it as a few
plain lines a scorer prompt could carry. Zero model calls: built from committed CSVs.

A forecast is "right" when sign(score) equals sign(realised 24h move). `edge_pct` is the move you
would have captured following the score's direction (sign(score) * move). A score of 0 is not graded.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from .. import rolls as rolls_mod
from . import common
from .common import parse_utc, to_float

TRACK_PATH = common.EDGE_DIR / "selfgrade_track.csv"
TRACK_COLUMNS = ["graded_utc", "run_utc", "source", "topics", "score", "confidence", "move_24h_pct", "hit", "edge_pct"]
GRADE_HOURS = 24

TOPICS = {
    "hormuz_shipping": re.compile(r"hormuz|tanker|shipping|strait|\bmine[sd]?\b|vessel|\bport\b|red sea|houthi|freight|blockade", re.I),
    "ceasefire_talks": re.compile(r"cease-?fire|talks|negotiat|\bdeal\b|diplomac|peace|truce|de-?escalat|agreement", re.I),
    "strikes_attacks": re.compile(r"strike|attack|missile|drone|bomb|shot down|explo|killed|retaliat|raid|clash", re.I),
    "supply_opec": re.compile(r"sanction|export|supply|output|production|opec|barrel|refiner|pipeline|stockpile", re.I),
    "demand_macro": re.compile(r"demand|inventor|recession|\bfed\b|dollar|china|tariff|glut|surplus|economy|rate cut", re.I),
    "us_politics": re.compile(r"trump|congress|war powers|senate|midterm|election|white house|pentagon|sanction", re.I),
}


def topics_of(text: str) -> List[str]:
    hits = [name for name, pat in TOPICS.items() if pat.search(text or "")]
    return hits or ["other"]


def grade_rows(rows: Sequence[dict], source: str, score_col: str = "score", conf_col: str = "confidence",
               text_cols: Sequence[str] = ("key_headlines", "reasoning"), apply_rolls: bool = True) -> List[dict]:
    """Graded records for the rows whose 24h move is known. Rows are roll adjusted first."""
    rows = rolls_mod.adjust_rows(list(rows)) if apply_rolls else list(rows)
    out = []
    for r in rows:
        t = parse_utc(r.get("run_utc"))
        score, move = to_float(r.get(score_col)), to_float(r.get("move_24h_pct"))
        if t is None or score is None or move is None or score == 0:
            continue
        text = " ".join(str(r.get(c) or "") for c in text_cols)
        hit = 1 if (move > 0) == (score > 0) and move != 0 else (0 if move != 0 else "")
        out.append({"graded_utc": common.iso(t + timedelta(hours=GRADE_HOURS)), "run_utc": common.iso(t), "source": source,
                    "topics": "|".join(topics_of(text)), "score": score, "confidence": r.get(conf_col, ""),
                    "move_24h_pct": round(move, 4), "hit": hit, "edge_pct": round((1 if score > 0 else -1) * move, 4)})
    out.sort(key=lambda g: g["graded_utc"])
    return out


def track_record(records: Sequence[dict], now: datetime, topic: Optional[str] = None, window: int = 60,
                 sources: Optional[Sequence[str]] = None) -> dict:
    """Rolling record as of `now`: only forecasts graded at or before `now`, newest `window` of them."""
    sel = []
    for g in records:
        gt = g.get("_t") or parse_utc(g["graded_utc"])
        if gt is None or gt > now:
            continue
        if sources and g["source"] not in sources:
            continue
        if topic and topic != "all" and topic not in str(g["topics"]).split("|"):
            continue
        sel.append((gt, g))
    sel.sort(key=lambda p: p[0])
    sel = [g for _, g in sel[-window:]]
    hits = [int(g["hit"]) for g in sel if g["hit"] != ""]
    edges = [to_float(g["edge_pct"]) for g in sel if to_float(g["edge_pct"]) is not None]
    return {"topic": topic or "all", "n": len(hits), "hit_rate": (sum(hits) / len(hits)) if hits else None,
            "mean_edge_pct": (sum(edges) / len(edges)) if edges else None}


def skill(records: Sequence[dict], now: datetime, row_topics: Sequence[str], window: int = 60, min_n: int = 8,
          shrink: float = 10.0) -> Optional[float]:
    """Shrunk mean edge for the topics of one story: positive means calls on this kind of story have paid.
    None until at least `min_n` graded calls exist."""
    vals, n = [], 0
    for tp in row_topics:
        tr = track_record(records, now, tp, window)
        if tr["n"] >= min_n and tr["mean_edge_pct"] is not None:
            vals.append(tr["mean_edge_pct"] * tr["n"] / (tr["n"] + shrink))
            n += tr["n"]
    return sum(vals) / len(vals) if vals else None


def prompt_block(records: Sequence[dict], now: datetime, window: int = 60, min_n: int = 8) -> str:
    """A few plain lines a scorer prompt could carry. Empty string when there is nothing credible yet."""
    lines = []
    for tp in list(TOPICS) + ["other"]:
        tr = track_record(records, now, tp, window)
        if tr["n"] >= min_n:
            lines.append(f"- {tp}: {tr['n']} calls graded, {tr['hit_rate'] * 100:.0f}% right on the next 24h direction, mean move captured {tr['mean_edge_pct']:+.2f}%")
    if not lines:
        return ""
    return "Your own recent track record by story type (graded 24h later against Brent, roll adjusted):\n" + "\n".join(lines)


def load_track(path: Path = TRACK_PATH) -> List[dict]:
    recs = common.read_csv(path)
    for g in recs:
        g["_t"] = parse_utc(g.get("graded_utc"))
    return recs


def build_from_committed(root: Path = common.ROOT) -> List[dict]:
    """Backfill from committed data: live signals (score A), the feed B live rows, the banked month's feed B rows."""
    out: List[dict] = []
    sig = common.read_csv(root / "backup" / "signals.csv")
    # Only genuinely live scores count as live. A backfilled row was scored later, a carried row repeats an old score.
    for label, keep in (("live_A", lambda r: r.get("score_source") in ("live", "")),
                        ("backfilled_A", lambda r: str(r.get("score_source", "")).startswith("backfilled"))):
        out += grade_rows([r for r in sig if keep(r)], label)
    b2 = [dict(r, score=r.get("score_b2"), confidence=r.get("confidence_b2"), key_headlines=r.get("key_headlines"), reasoning=r.get("reasoning_b2")) for r in sig if r.get("score_b2")]
    out += grade_rows(b2, "live_B2")
    out += grade_rows(common.read_csv(root / "backup" / "signals_b.csv"), "feedB_live")
    out += grade_rows(common.read_csv(root / "backtest" / "feedb_30d_rows.csv"), "feedB_banked")
    out.sort(key=lambda g: g["graded_utc"])
    return out


def write_track(records: Iterable[dict], path: Path = TRACK_PATH) -> int:
    return common.write_csv(path, TRACK_COLUMNS, records)
