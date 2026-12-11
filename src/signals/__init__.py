"""Bot 18 "Edge": leading indicators for Brent, as standalone inputs plus one integration point.

    from src.signals import snapshot
    snap = snapshot(now_utc)       # dict, never raises, built only from data available at now_utc

Everything is read from committed files (the hourly collector `python -m src.signals.collect` appends to
data/edge/live_YYYY-MM.csv), so snapshot() makes no network call and costs milliseconds. Rows logged
after now_utc, and values whose own as-of time is after now_utc, are ignored: replaying an old time
returns what was known then (within what was logged).

Schema (SCHEMA_VERSION 1)
  {
    "schema": 1,
    "now_utc": "2026-12-11T10:05:00+00:00",
    "inputs": {                      # one entry per logged key, the latest value known at now_utc
      "pm:poly:12345": {"value": 0.62, "as_of_utc": "...", "logged_utc": "...", "age_min": 14.0,
                        "source": "polymarket", "note": "vol=...", "d1h": 0.01, "d4h": -0.02, "d24h": 0.05}, ...
    },
    "groups": {"prediction_markets": ["pm:..."], "internals": [...], "aviation": [...], "airspace": [...],
               "shipping": [...], "fast": [...]},
    "fast": {"sources": {"irna_en": {"new_1h": 3, "new_6h": 9, "newest_published_utc": "...", "newest_title": "..."}}, "latest_items": [...]},
    "surprise": {"run_utc": "...", "news_z": 1.2, "room_4h": 0.8, "priced_4h": -0.3, "label": "room"} | null,
    "selfgrade": {"as_of": "...", "all": {"n": 60, "hit_rate": 0.6, "mean_edge_pct": 0.3}, "by_topic": {"hormuz_shipping": {...}},
                  "prompt_block": "Your own recent track record ..."} | null,
    "missing": ["fred:OVXCLS", ...],  # expected inputs with no value, or older than their allowed age
    "errors": ["..."]                 # soft failures while building the snapshot
  }
"""

from __future__ import annotations

import bisect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Union

from . import common
from .common import iso, parse_utc, to_float

SCHEMA_VERSION = 1

# Allowed age (hours, measured from the value's as-of time) before an input counts as missing.
MAX_AGE_HOURS = [("pm:", 3.0), ("mil:", 3.0), ("fast:", 3.0), ("oilprice:", 3.0), ("yf:", 96.0), ("fred:", 96.0),
                 ("spread:", 96.0), ("cot:", 336.0), ("airspace:", 72.0), ("ship:", 72.0)]
DEFAULT_MAX_AGE_HOURS = 24.0

# Inputs that should always exist once the collector is running; absent = reported missing.
CORE_KEYS = ["fred:OVXCLS", "fred:DCOILBRENTEU", "yf:ovx_intraday", "yf:brent_front", "yf:tanker_FRO", "yf:tanker_DHT",
             "yf:tanker_STNG", "yf:tanker_TNK", "spread:wti_minus_brent_spot", "cot:brent_nymex:mm_net", "cot:ice_brent:mm_net",
             "mil:gulf:total", "mil:levant:total", "airspace:easa_czib_gulf_region",
             "fast:irna_en:new_items", "fast:trump_truth_archive:new_items", "fast:jpost_front:new_items"]

GROUPS = [("prediction_markets", "pm:"), ("internals", "fred:"), ("internals", "yf:"), ("internals", "cot:"), ("internals", "spread:"),
          ("internals", "oilprice:"), ("aviation", "mil:"), ("airspace", "airspace:"), ("shipping", "ship:"), ("fast", "fast:")]
DELTAS = (("d1h", 1.0), ("d4h", 4.0), ("d24h", 24.0))


def max_age_for(key: str) -> float:
    for prefix, hours in MAX_AGE_HOURS:
        if key.startswith(prefix):
            return hours
    return DEFAULT_MAX_AGE_HOURS


def _coerce_now(now) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    t = parse_utc(now)
    if t is None:
        raise ValueError(f"unreadable time {now!r}")
    return t


def _num(value):
    f = to_float(value)
    return f if f is not None else value


def snapshot(now_utc: Union[datetime, str, None] = None, root: Optional[Path] = None) -> dict:
    """The latest value of every Edge input at `now_utc`, each with its timestamp, plus a `missing` list.
    Fail soft: any problem is recorded in `errors` and the rest of the snapshot is still returned."""
    errors: List[str] = []
    try:
        now = _coerce_now(now_utc)
    except Exception as exc:  # noqa: BLE001
        return {"schema": SCHEMA_VERSION, "now_utc": None, "inputs": {}, "groups": {}, "fast": {}, "surprise": None,
                "selfgrade": None, "missing": list(CORE_KEYS), "errors": [f"bad now_utc: {exc}"]}
    out = {"schema": SCHEMA_VERSION, "now_utc": iso(now), "inputs": {}, "groups": {}, "fast": {}, "surprise": None,
           "selfgrade": None, "missing": [], "errors": errors}
    log: List[dict] = []
    try:
        log = common.read_log(now, 2, root)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"log unreadable: {type(exc).__name__}: {exc}")

    by_key: Dict[str, List[dict]] = {}
    for r in log:
        as_of = parse_utc(r.get("as_of_utc")) or r["_t"]
        if as_of > now:                      # a value that pertains to the future was never known now
            continue
        r["_asof"] = as_of
        by_key.setdefault(r["key"], []).append(r)

    for key, rs in by_key.items():
        last = rs[-1]
        entry = {"value": _num(last["value"]), "as_of_utc": iso(last["_asof"]), "logged_utc": iso(last["_t"]),
                 "age_min": round((now - last["_asof"]).total_seconds() / 60.0, 1), "source": last.get("source", ""),
                 "note": last.get("note", "")}
        v_now = to_float(last["value"])
        times = [r["_t"] for r in rs]
        for name, hours in DELTAS:
            entry[name] = None
            if v_now is None:
                continue
            target = now - timedelta(hours=hours)
            i = bisect.bisect_right(times, target)
            if i:
                prev = rs[i - 1]
                pv = to_float(prev["value"])
                if pv is not None and (target - prev["_t"]) <= timedelta(hours=max(1.5, hours * 0.6)):
                    entry[name] = round(v_now - pv, 6)
        out["inputs"][key] = entry
    for group, prefix in GROUPS:
        keys = sorted(k for k in out["inputs"] if k.startswith(prefix))
        if keys:
            out["groups"].setdefault(group, []).extend(keys)

    # missing: core keys, every key logged in the last 14 days, and every active tracked market
    expected = set(CORE_KEYS)
    cutoff = now - timedelta(days=14)
    expected |= {r["key"] for r in log if r["_t"] >= cutoff}
    try:
        from . import predmarkets
        for m in predmarkets.load_tracked(Path(root) / "markets.csv" if root else predmarkets.MARKETS_PATH):
            if m.get("active"):
                expected.add(f"pm:{'poly' if m['src'] == 'polymarket' else 'kalshi'}:{m['id']}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"tracked markets unreadable: {type(exc).__name__}: {exc}")
    for key in sorted(expected):
        e = out["inputs"].get(key)
        if e is None or e["age_min"] > max_age_for(key) * 60.0:
            out["missing"].append(key)

    for name, fn in (("fast", _fast_block), ("selfgrade", _selfgrade_block), ("surprise", _surprise_block)):
        try:
            out[name] = fn(now, by_key, root)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:160]}")
            out[name] = {} if name == "fast" else None
    return out


def _fast_block(now: datetime, by_key: dict, root: Optional[Path]) -> dict:
    from . import fastfeeds
    path = (Path(root) / "fast_items.csv") if root else fastfeeds.ITEMS_PATH
    items = []
    for r in fastfeeds.load_items(path):
        seen = parse_utc(r.get("first_seen_utc"))
        if seen is not None and seen <= now:
            r["_seen"] = seen
            items.append(r)
    sources: Dict[str, dict] = {}
    for r in items:
        s = sources.setdefault(r["source"], {"new_1h": 0, "new_6h": 0, "newest_published_utc": "", "newest_title": ""})
        age = now - r["_seen"]
        s["new_1h"] += age <= timedelta(hours=1)
        s["new_6h"] += age <= timedelta(hours=6)
        if r.get("published_utc", "") >= s["newest_published_utc"]:
            s["newest_published_utc"], s["newest_title"] = r.get("published_utc", ""), r.get("title", "")[:140]
    latest = sorted(items, key=lambda r: r["_seen"])[-5:]
    return {"sources": sources, "latest_items": [{"source": r["source"], "published_utc": r.get("published_utc", ""),
                                                  "first_seen_utc": r.get("first_seen_utc", ""), "title": r.get("title", "")[:140]} for r in latest]}


def _selfgrade_block(now: datetime, by_key: dict, root: Optional[Path]) -> Optional[dict]:
    from . import selfgrade
    path = (Path(root) / "selfgrade_track.csv") if root else selfgrade.TRACK_PATH
    records = selfgrade.load_track(path)
    if not records:
        return None
    topics = {t: selfgrade.track_record(records, now, t) for t in list(selfgrade.TOPICS) + ["other"]}
    return {"as_of": iso(now), "all": selfgrade.track_record(records, now), "by_topic": topics,
            "prompt_block": selfgrade.prompt_block(records, now)}


def _surprise_block(now: datetime, by_key: dict, root: Optional[Path]) -> Optional[dict]:
    """Room to run on the newest scored row, priced with the hourly Brent bars the collector logs
    (yf:brent_front). Needs backup/signals.csv in the checkout; None when either is missing."""
    from . import surprise
    from .brent import BrentSeries
    sig = common.read_csv((Path(root).parent.parent if root else common.ROOT) / "backup" / "signals.csv")
    px = by_key.get("yf:brent_front")
    if not sig or not px:
        return None
    pts = [(r["_asof"], to_float(r["value"])) for r in px if to_float(r["value"]) is not None]
    series = BrentSeries(pts, rolls=[], max_age_minutes=90)
    usable = [r for r in sig if (parse_utc(r.get("run_utc")) or now) <= now][-400:]
    rec = surprise.latest(usable, series, now)
    if rec is None:
        return None
    keep = ("news", "news_z", "room_1h", "room_4h", "room_24h", "priced_4h", "move_4h_pct", "label")
    return dict({"run_utc": iso(rec["run_utc"])}, **{k: rec.get(k) for k in keep})
