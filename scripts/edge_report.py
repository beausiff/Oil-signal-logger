"""Build backtest/edge_inputs_report.txt: which Bot 18 "Edge" inputs lead Brent on the banked month
(2026-11-02 to 2026-12-01), and do they add anything beyond the news scores. No model calls, no network:
everything is read from committed files.

    python -m scripts.edge_report            # writes backtest/edge_inputs_report.txt
"""

from __future__ import annotations

import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from src.signals import common, evaluate as ev, selfgrade, stats, surprise
from src.signals.brent import BrentSeries
from src.signals.common import parse_utc, to_float, read_csv

ROOT = common.ROOT
HIST = common.EDGE_DIR / "history"
OUT = ROOT / "backtest" / "edge_inputs_report.txt"

# Declared BEFORE looking at any result: the features that count towards each input's evidence.
PRIMARY = {
    "Prediction markets (theme indices)": "prefix:pm_theme:",
    "OVX (CBOE oil volatility)": ["ovx_fred_d1", "ovx_yf_4h"],
    "CFTC / ICE managed money (weekly)": ["cot_cftc_brent_wk", "cot_ice_brent_wk", "cot_cftc_wti_wk"],
    "Tanker equities (freight proxy)": ["tanker_composite_4h", "tanker_composite_24h"],
    "Spreads (WTI-Brent, Brent curve)": ["wti_brent_fred_step", "brent_front_second_4h", "wti_brent_yahoo_4h"],
    "Surprise (room to run vs already priced)": ["room_4h", "priced_4h"],
    "Self grading (topic track record x score)": ["selfgrade_skill_x_score"],
    "Shipping stress news counts (UKMTO, war risk, Hormuz attacks)": ["ship_news_total_d24"],
}
BASELINES = ["score_b_feed", "score_a_live", "momentum_prior4h", "momentum_prior24h"]


def load_rows() -> List[dict]:
    return read_csv(ROOT / "backtest" / "feedb_30d_rows.csv")


def points_by_market(path: Path) -> Dict[str, List]:
    out: Dict[str, List] = defaultdict(list)
    for r in read_csv(path):
        t, p = parse_utc(r["ts_utc"]), to_float(r["prob"])
        if t is not None and p is not None:
            out[r["market_id"]].append((t, p))
    return out


def build_features(grid: ev.Grid, rows: List[dict]):
    feats: Dict[str, List[Optional[float]]] = {}
    notes: Dict[str, str] = {}
    extra: List[str] = []

    # baselines
    feats["score_b_feed"] = list(grid.score_b)
    notes["score_b_feed"] = "feed B score on the same hour (what the news said, not an input to test)"
    live = [r for r in read_csv(ROOT / "backup" / "signals.csv") if r.get("score_source") in ("live", "")]
    sa = ev.AsOf([(parse_utc(r["run_utc"]), to_float(r["score"])) for r in live if parse_utc(r["run_utc"]) and to_float(r["score"]) is not None])
    feats["score_a_live"] = grid.map(lambda t: sa.at(t, max_age_hours=6))
    notes["score_a_live"] = "latest live score A (Google News feed) within 6h; sparse (3 to 4 runs a day)"
    feats["momentum_prior4h"] = list(grid.prior4)
    feats["momentum_prior24h"] = list(grid.prior24)
    notes["momentum_prior4h"] = notes["momentum_prior24h"] = "Brent's own prior move (not an input, a reference)"

    # prediction markets
    meta = {m["id"]: m for m in read_csv(common.EDGE_DIR / "markets.csv")}
    pts = {}
    # Polymarket bucket timestamps may mark the start of the bucket: treat a point as known one bucket later (conservative).
    for k, v in points_by_market(HIST / "polymarket_hourly.csv").items():
        pts[k] = [(t + timedelta(hours=1), p) for t, p in v]
    pts.update(points_by_market(HIST / "kalshi_hourly.csv"))
    pf, pn, skipped = ev.pm_features(pts, meta, grid)
    feats.update(pf)
    notes.update(pn)
    extra.append(f"prediction markets: {len(pts)} markets with hourly history, {len({k.split(':')[2] for k in pf if k.startswith('pm:')})} with enough movement to test, {len(skipped)} market/horizon pairs skipped as too stale")

    # OVX, VIX, dollar, gold and the rest from FRED and Yahoo
    fred = read_csv(HIST / "fred_daily.csv")
    yah = read_csv(HIST / "yahoo_hourly.csv")
    ovx = ev.fred_asof(fred, "OVXCLS")
    feats["ovx_fred_d1"] = ev.daily_step_feature(ovx, grid, "log")
    notes["ovx_fred_d1"] = "FRED OVXCLS, last daily log change, known from D+1 14:00 UTC"
    yo = ev.yahoo_asof(yah, "^OVX")
    feats["ovx_yf_4h"] = ev.series_change_feature(yo, grid, 4, "log", 30)
    notes["ovx_yf_4h"] = "Yahoo ^OVX hourly bars, log change over the prior 4h (CBOE hours only)"
    feats["ovx_yf_24h"] = ev.series_change_feature(yo, grid, 24, "log", 30)
    notes["ovx_yf_24h"] = "exploratory: ^OVX over 24h"
    vix = ev.fred_asof(fred, "VIXCLS")
    feats["vix_fred_d1"] = ev.daily_step_feature(vix, grid, "log")
    notes["vix_fred_d1"] = "exploratory: VIX daily change (FRED)"
    for sym, nm in (("DX-Y.NYB", "dollar"), ("GC=F", "gold"), ("^VIX", "vix_yf")):
        a = ev.yahoo_asof(yah, sym)
        feats[f"{nm}_4h"] = ev.series_change_feature(a, grid, 4, "log", 12)
        notes[f"{nm}_4h"] = f"exploratory: {sym} 4h log change"

    # COT
    cot = read_csv(HIST / "cot_weekly.csv")
    for src, nm in (("cftc_brent_nymex", "cot_cftc_brent_wk"), ("ice_brent", "cot_ice_brent_wk"), ("cftc_wti_nymex", "cot_cftc_wti_wk")):
        a = ev.cot_asof(cot, src)
        feats[nm] = ev.daily_step_feature(a, grid, "diff")
        notes[nm] = f"{src}: weekly change in managed money net as % of open interest, known Friday 20:30 UTC"

    # tankers
    syms = ["FRO", "DHT", "STNG", "TNK"]
    asofs = {s: ev.yahoo_asof(yah, s) for s in syms}
    for h in (4, 24):
        cols = {s: ev.series_change_feature(asofs[s], grid, h, "log", 30 if h == 4 else 80) for s in syms}
        comp = []
        for i in range(len(grid)):
            xs = [cols[s][i] for s in syms if cols[s][i] is not None]
            comp.append(sum(xs) / len(xs) if len(xs) >= 3 else None)
        feats[f"tanker_composite_{h}h"] = comp
        notes[f"tanker_composite_{h}h"] = f"mean log change of FRO DHT STNG TNK over the prior {h}h (equity hours only; None when fewer than 3 have bars)"
        for s in syms:
            feats[f"tanker_{s}_{h}h"] = cols[s]
            notes[f"tanker_{s}_{h}h"] = f"exploratory: {s} {h}h"

    # spreads
    wti, brt = ev.fred_asof(fred, "DCOILWTICO"), ev.fred_asof(fred, "DCOILBRENTEU")
    sp = ev.spread_asof(wti, brt, grid.times)
    sp = ev.AsOf([(t, v) for t, v in sp.items])
    feats["wti_brent_fred_step"] = ev.daily_step_feature(sp, grid, "diff")
    notes["wti_brent_fred_step"] = "FRED spot WTI minus Brent, last daily change in dollars"
    cl, bz = ev.yahoo_asof(yah, "CL=F"), ev.yahoo_asof(yah, "BZ=F")
    s2 = ev.AsOf([(t, cl.at(t, 2) - bz.at(t, 2)) for t in sorted(set(cl.times) & set(bz.times)) if cl.at(t, 2) is not None and bz.at(t, 2) is not None])
    feats["wti_brent_yahoo_4h"] = ev.series_change_feature(s2, grid, 4, "diff", 12)
    notes["wti_brent_yahoo_4h"] = "Yahoo CL=F minus BZ=F hourly, change over 4h in dollars"
    g27 = ev.yahoo_asof(yah, "BZG27.NYM")
    s3 = ev.AsOf([(t, bz.at(t, 2) - g27.at(t, 2)) for t in sorted(set(bz.times) & set(g27.times)) if bz.at(t, 2) is not None and g27.at(t, 2) is not None])
    feats["brent_front_second_4h"] = ev.series_change_feature(s3, grid, 4, "diff", 12)
    notes["brent_front_second_4h"] = "Yahoo BZ=F (front, Jan27 until 11-30) minus BZG27 (Feb27), change over 4h; ends at the Nov 30 expiry"
    feats["brent_front_second_24h"] = ev.series_change_feature(s3, grid, 24, "diff", 30)
    notes["brent_front_second_24h"] = "exploratory: same over 24h"

    # shipping stress news counts (Google News RSS, by day, from the history pull)
    import bisect
    ship = read_csv(HIST / "gnews_ship_items.csv")
    by_q: Dict[str, List] = defaultdict(list)
    for r in ship:
        t = parse_utc(r["published_utc"])
        if t is not None:
            by_q[r["query"]].append(t)
    for q in by_q:
        by_q[q].sort()

    def count(q, t, a, b):
        ts = by_q[q]
        return bisect.bisect_right(ts, t - timedelta(hours=a)) - bisect.bisect_right(ts, t - timedelta(hours=b))
    total = []
    for t in grid.times:
        total.append(sum(count(q, t, 0, 24) - count(q, t, 24, 48) for q in by_q) if by_q else None)
    feats["ship_news_total_d24"] = total
    notes["ship_news_total_d24"] = "stories in the last 24h minus the 24h before, summed over 4 Google News searches (UKMTO, war risk, JWC, Hormuz attack); each day's search returns at most about 100 stories"
    for q in by_q:
        feats[f"ship_news_{q}_d24"] = [count(q, t, 0, 24) - count(q, t, 24, 48) for t in grid.times]
        notes[f"ship_news_{q}_d24"] = f"exploratory: {q} searches only"

    # surprise
    tab = surprise.surprise_table(rows, grid.brent)
    by_t = {r["run_utc"]: r for r in tab}
    for key in ("room_4h", "priced_4h", "room_1h", "room_24h", "priced_24h", "news_z"):
        feats[key] = [by_t.get(t, {}).get(key) for t in grid.times]
    notes["room_4h"] = "news_z minus the prior 4h Brent move z; positive = more bullish news than price move"
    notes["priced_4h"] = "sign(news) * prior 4h move z: positive = price already moved the way the news points"
    for key in ("room_1h", "room_24h", "priced_24h", "news_z"):
        notes[key] = "exploratory surprise variant"

    # self grading
    track = selfgrade.build_from_committed()
    for g in track:
        g["_t"] = parse_utc(g["graded_utc"])
    sk = []
    for r, t, s in zip(grid.rows, grid.times, grid.score_b):
        topics = selfgrade.topics_of(" ".join(str(r.get(c) or "") for c in ("key_headlines", "reasoning")))
        k = selfgrade.skill(track, t, topics) if s is not None else None
        sk.append(None if (k is None or s is None) else s * k)
    feats["selfgrade_skill_x_score"] = sk
    notes["selfgrade_skill_x_score"] = "feed B score times the shrunk mean 24h edge of earlier graded calls on the same story types (graded before t only)"
    return feats, notes, extra


SOURCE_NOTES = [
    "SOURCES (measured from GitHub Actions on 2026-12-11; cost is free unless stated; full probe in backtest/edge_probe*.txt)",
    "* Polymarket: gamma-api (current probability) and data-api v2 prices-history (hourly, 14 day windows). Public, no key. History obtained for the month.",
    "* Kalshi: public trade-api v2 events, markets, hourly candlesticks. Public, no key. History obtained for the month where the market had trades.",
    "* OVX: FRED OVXCLS daily (known next day) and Yahoo ^OVX hourly bars (about 4 bars a day). No key. Yahoo is unofficial and may break without notice.",
    "* CFTC COT: publicreporting.cftc.gov disaggregated futures only (NYMEX Brent last day 06765T, WTI 067651) and ICE Futures Europe Brent (COTHist2026.csv). No key. Weekly, so about 5 reports in the month.",
    "* WTI-Brent spread: FRED DCOILWTICO minus DCOILBRENTEU daily; Yahoo CL=F minus BZ=F hourly. Brent front vs second: Yahoo BZ=F minus BZG27.NYM (history), OilPriceAPI contract codes BRENT_FUTURES_2027_02/03 (live only, same key, 2 calls an hour, protected below 3,000 remaining).",
    "* Tanker equities FRO DHT STNG TNK: Yahoo hourly bars, no key. No free tanker rate (BDTI/BCTI) was found; OilPriceAPI only has Baltic dry indices.",
    "* ADS-B: adsb.lol /v2/mil free, no key, present only (no November history), thin Gulf coverage. airplanes.live needs a key (403). FAA NOTAM API needs a client id/secret (401): owner item.",
    "* EASA CZIB listing: public HTML, scraped, present only. Safe Airspace has no usable open API. UKMTO and JWC are not machine readable without the site's own GraphQL key or a login; JMIC and CENTCOM answer 403.",
    "* Fast sources reachable: JPost front page, IRNA English, Mehr English, White House (briefings, actions), trumpstruth.org archive of Trump posts (third party). Blocked: Times of Israel (Cloudflare), Tasnim (DNS), Press TV (TLS error), CENTCOM (403). JPost breaking feed is stale (items from 2025).",
]


def fmt(v, nd=3):
    return "-" if v is None else f"{v:+.{nd}f}"


def pfmt(p):
    return "-" if p is None else f"{p:.3f}"


def main() -> int:
    rows = load_rows()
    brent = BrentSeries.load()
    grid = ev.Grid(rows, brent)
    feats, notes, extra = build_features(grid, rows)
    results: Dict[str, List[dict]] = {}
    pm_individual = [k for k in feats if k.startswith("pm:")]
    for name, x in feats.items():
        partial = not name.startswith("pm:")
        res = ev.run_one(name, x, grid, partial=partial)
        if name.startswith("pm:"):
            # partial only for the individual markets that look interesting on the raw test
            for r in res:
                if r["p"] is not None and r["p"] < 0.1:
                    full = ev.run_one(name, x, grid, horizons=[r["horizon"]], partial=True)[0]
                    r.update(partial_rho=full["partial_rho"], partial_p=full["partial_p"])
        results[name] = res
    text = render(grid, feats, notes, results, extra, rows)
    OUT.write_text(text)
    print(text[:3000])
    return 0


def primary_names(spec, results) -> List[str]:
    if isinstance(spec, str) and spec.startswith("prefix:"):
        return [k for k in results if k.startswith(spec.split(":", 1)[1])]
    return [k for k in spec if k in results]


def render(grid, feats, notes, results, extra, rows) -> str:
    L: List[str] = []
    t0, t1 = grid.times[0], grid.times[-1]
    L += ["EDGE INPUTS REPORT: do leading indicators lead Brent?",
          f"Window {t0:%Y-%m-%d %H:%M} to {t1:%Y-%m-%d %H:%M} UTC, {len(grid)} hourly grid times (the banked feed B month), Brent roll adjusted through src.rolls.",
          "No model calls, no network: computed from committed files. Generated by scripts/edge_report.py.",
          "",
          "READ THIS FIRST",
          "* One month, one regime (a fall from about 111 to about 91 with an Iran war narrative), 4 to 5 independent weeks.",
          "* Hourly grid times overlap: a 24h outcome shares 23 of 24 hours with its neighbour, so the effective sample is about N/horizon,",
          "  roughly 30 independent days for 24h and 180 independent 4h blocks. The p values below come from the circular shift test, which keeps",
          "  that overlap and each feature's own autocorrelation; a naive t test on 700 rows would be badly overconfident.",
          "* Many inputs, two horizons, many markets: with that many tests, a few p values under 0.05 appear by chance alone. ANY SINGLE p BELOW",
          "  0.05 IS WEAK EVIDENCE. Treat the Bonferroni adjusted p per input and the sign hit rate, not the best single number.",
          "* A feature is only ever built from values known at the grid time (each series carries its own publication lag), the outcome is the",
          "  Brent move AFTER the grid time. Equity based features are zero or missing outside US hours.",
          "* 'beyond the scores': partial rank correlation controlling for the feed B score of that hour and Brent's own prior 4h move;",
          "  circular shift p again. A feature that only repeats the news or momentum loses its correlation here.",
          "* Self grading and surprise are built on the same score B series that is also the control, so they are tested on what they add.",
          ""]
    L += SOURCE_NOTES + [""]
    L += ["EXTRA NOTES FROM THE DATA LOAD"] + ["* " + e for e in extra] + [""]

    # evidence ranking
    ranking = []
    for group, spec in PRIMARY.items():
        names = primary_names(spec, results)
        tests = [(n, r) for n in names for r in results[n] if r["p"] is not None]
        if not tests:
            ranking.append({"group": group, "k": 0, "best": None, "adj": None, "bestp_partial": None, "feature": "-", "n": 0})
            continue
        best_n, best_r = min(tests, key=lambda tr: tr[1]["p"])
        k = len(tests)
        part = [r["partial_p"] for _, r in tests if r["partial_p"] is not None]
        ranking.append({"group": group, "k": k, "best": best_r["p"], "adj": min(1.0, best_r["p"] * k), "feature": f"{best_n} {best_r['horizon']}h",
                        "rho": best_r["rho"], "partial_p": best_r["partial_p"], "bestp_partial": min(part) if part else None, "n": best_r["n"]})
    ranking.sort(key=lambda r: (r["adj"] if r["adj"] is not None else 9, -(r["n"] or 0)))
    L += ["RANKING BY EVIDENCE (smallest Bonferroni adjusted p across each input's pre-declared primary tests; k = number of primary tests)",
          f"{'rank':<5}{'input':<46}{'k':>3}  {'best raw p':>10}  {'adjusted p':>10}  {'best feature':<34}{'rho':>8}  {'partial p':>9}"]
    for i, r in enumerate(ranking, 1):
        L.append(f"{i:<5}{r['group']:<46}{r['k']:>3}  {pfmt(r['best']):>10}  {pfmt(r['adj']):>10}  {r['feature']:<34}{fmt(r.get('rho')):>8}  {pfmt(r.get('partial_p')):>9}")
    L += ["", "Verdict key: adjusted p below 0.05 AND partial p below 0.05 = some evidence worth a live test; raw p below 0.05 only = weak, does not survive the correction;",
          "otherwise = no evidence in this month. 'No evidence' is not 'no effect': one month cannot detect a small effect.", ""]
    for r in ranking:
        if r["adj"] is None:
            verdict = "NOT TESTABLE (no usable history)"
        elif r["adj"] < 0.05 and (r.get("partial_p") is not None and r["partial_p"] < 0.05):
            verdict = "some evidence, survives correction and the controls"
        elif r["adj"] < 0.05:
            verdict = "survives correction but NOT the controls (repeats the scores or momentum)"
        elif r["best"] is not None and r["best"] < 0.05:
            verdict = "weak: a raw p under 0.05 that does not survive correction for the number of tests"
        else:
            verdict = "no evidence in this month"
        L.append(f"  {r['group']}: {verdict}")
    L.append("")

    # baselines
    L += ["BASELINES (reference, not inputs)"]
    for n in BASELINES:
        L += table_lines(n, notes, results)
    L.append("")
    # per input details
    for group, spec in PRIMARY.items():
        L += [f"=== {group} ==="]
        names = primary_names(spec, results)
        if not names:
            L += ["  no testable feature (no history obtained or too few changes)", ""]
            continue
        L.append("  primary tests:")
        for n in names:
            L += table_lines(n, notes, results, indent="    ", limit=12 if group.startswith("Prediction") else 99)
        prefix_sets = {"Prediction": "pm:", "OVX": "ovx_", "CFTC": "cot_", "Tanker": "tanker_", "Spreads": "brent_front", "Surprise": "room_", "Self": "selfgrade"}
        L.append("")
    L += individual_section(results, notes)
    L += exploratory_section(results, notes)
    L += ["", "NOT TESTABLE FOR NOVEMBER (no history exists; logging live from now): military aviation counts (ADS-B feeds serve the present only),",
          "EASA airspace bulletins, UKMTO and JWC advisories, fast primary source lead times (live measurement in backtest/edge_leadtime.txt, rewritten by each collector run).", "Their evidence has to be gathered live; the hourly collector (workflow edge_hourly) is doing that now.", ""]
    return "\n".join(L) + "\n"


def table_lines(name, notes, results, indent="  ", limit=99):
    out = []
    for r in results.get(name, []):
        out.append(f"{indent}{name} -> next {r['horizon']}h: n={r['n']} rho={fmt(r['rho'])} shift p={pfmt(r['p'])} | beyond scores+momentum: rho={fmt(r['partial_rho'])} p={pfmt(r['partial_p'])} | sign hit={'-' if r['hit'] is None else format(r['hit'], '.0%')} of {r['n_hit']}")
    if out:
        out.append(f"{indent}  ({notes.get(name, '')})")
    return out


def individual_section(results, notes):
    L = ["=== Individual prediction markets (every one with enough movement; exploratory, NOT ranked) ==="]
    names = [k for k in results if k.startswith("pm:")]
    tested = [(k, r) for k in names for r in results[k] if r["p"] is not None]
    sig = [(k, r) for k, r in tested if r["p"] < 0.05]
    L.append(f"  {len(names)} market/horizon features, {len(tested)} tests; {len(sig)} with raw shift p below 0.05 (chance alone would give about {0.05 * len(tested):.1f}).")
    bytheme: Dict[str, List] = defaultdict(list)
    for k, r in tested:
        th = notes.get(k, "").split("]")[0].lstrip("[") or "?"
        bytheme[th].append(r)
    L.append("  by theme (tests, raw p<0.05 count, of those with positive rho / negative rho):")
    for th, rs in sorted(bytheme.items()):
        sg = [r for r in rs if r["p"] < 0.05]
        L.append(f"    {th:<18} tests={len(rs):>3} significant={len(sg):>2} (+{sum(1 for r in sg if r['rho'] > 0)} / -{sum(1 for r in sg if r['rho'] < 0)})")
    L.append("  Caution: markets inside one theme (nine Israeli PM candidates, a ladder of ceasefire end dates) move together, so these tests are")
    L.append("  far from independent, and a single event can drive many of them. Same signed hits inside a theme (see the counts) is what correlated")
    L.append("  markets produce, so it does not make 8 hits into 8 confirmations. Roughly 8 independent clusters (themes) are in play, not 142 features.")
    for k, r in sorted(tested, key=lambda kr: kr[1]["p"])[:15]:
        L.append(f"  p={pfmt(r['p'])} rho={fmt(r['rho'])} next {r['horizon']}h partial p={pfmt(r['partial_p'])} n={r['n']}  {k}  {notes.get(k, '')}")
    L.append("")
    return L


def exploratory_section(results, notes):
    L = ["=== Other features tested (exploratory, shown for completeness, NOT ranked) ==="]
    skip = {n for spec in PRIMARY.values() for n in (spec if isinstance(spec, list) else [])}
    for n, rs in results.items():
        if n in skip or n.startswith("pm:") or n.startswith("pm_theme:") or n in BASELINES:
            continue
        L += table_lines(n, notes, {n: rs}, "  ")
    return L


if __name__ == "__main__":
    sys.exit(main())
