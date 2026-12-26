#!/usr/bin/env python3
"""Feasibility probe of the free GDELT DOC 2.0 API. Fetch only: no model calls, no keys.

Usage: python scripts/gdelt_probe.py CACHE_DIR [--minutes N]
Saves one JSON file per job in CACHE_DIR and skips jobs already saved, so it can be rerun.
GDELT asks for at most one request per 5 seconds; this waits longer and backs off on 429 or reset.
"""
import json, os, sys, time, argparse
from datetime import datetime, timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = "https://api.gdeltproject.org/api/v2/doc/doc"
# config.SEARCH_TERMS of the live bot. GDELT matches article text, not only the title.
TERMS = '(oil OR Brent OR crude OR OPEC OR Iran OR Hormuz OR Saudi OR Aramco OR tanker OR pipeline OR ceasefire OR sanctions OR "Red Sea") sourcelang:english'


def stamp(t):
    return t.strftime("%Y%m%d%H%M%S")


def art(name, query, start, end, sort="dateasc"):
    return (name, {"query": query, "mode": "artlist", "maxrecords": 250, "sort": sort, "format": "json",
                   "startdatetime": stamp(start), "enddatetime": stamp(end)})


def timeline(name, query, start, end):
    return (name, {"query": query, "mode": "timelinevolraw", "format": "json",
                   "startdatetime": stamp(start), "enddatetime": stamp(end)})


def jobs():
    D = datetime
    out = [
        timeline("tl_long", TERMS, D(2025, 1, 1), D(2026, 12, 25)),
        art("ev_dec07_hormuz", '(Hormuz OR tanker) (attack OR attacked OR strike) sourcelang:english', D(2026, 12, 7), D(2026, 12, 8)),
        art("ev_dec07_brent", 'Brent (oil OR crude) sourcelang:english', D(2026, 12, 7), D(2026, 12, 8)),
        art("ev_dec11_warpowers", '"war powers" Iran sourcelang:english', D(2026, 12, 11), D(2026, 12, 12)),
        art("ev_dec11_netanyahu", 'Netanyahu (ousted OR oust OR coalition) sourcelang:english', D(2026, 12, 11), D(2026, 12, 12)),
    ]
    # Comparison samples: whole 1 hour windows (the API rejects shorter ones), 13:00-18:00 UTC.
    # Two weekdays with normal GDELT volume (our Google News log starts 17 Sep 2026) and one in November.
    for h in (14, 15, 16, 13, 17):
        for d in (D(2026, 10, 21), D(2026, 11, 24), D(2026, 9, 30)):
            s = d + timedelta(hours=h)
            out.append(art("ov_%s_%02d" % (d.strftime("%m%d"), h), TERMS, s, s + timedelta(hours=1)))
    return out


def fetch(params):
    req = Request(API + "?" + urlencode(params), headers={"User-Agent": "news-archive-probe/1.0"})
    with urlopen(req, timeout=120) as r:
        return r.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cache")
    ap.add_argument("--minutes", type=float, default=60)
    a = ap.parse_args()
    os.makedirs(a.cache, exist_ok=True)
    deadline = time.time() + a.minutes * 60
    queue = [j for j in jobs() if not os.path.exists(os.path.join(a.cache, j[0] + ".json"))]
    tries = {}
    while queue and time.time() < deadline:
        name, params = queue.pop(0)
        n = tries[name] = tries.get(name, 0) + 1
        t0 = time.time()
        try:
            body = fetch(params)
            data = json.loads(body, strict=False)
            with open(os.path.join(a.cache, name + ".json"), "w") as f:
                json.dump({"params": params, "attempts": n, "data": data}, f)
            print(name, "ok attempts=%d items=%d" % (n, len(data.get("articles", data.get("timeline", [])))), flush=True)
            time.sleep(8)
            continue
        except json.JSONDecodeError:
            print(name, "not json:", body[:200].replace("\n", " "), flush=True)
            if n < 3:
                queue.append((name, params))
        except Exception as e:
            print(name, "fail %s after %.0fs: %s" % (n, time.time() - t0, str(e)[:80]), flush=True)
            # keep the important jobs at the front
            queue.insert(0 if n < 10 else len(queue), (name, params))
        time.sleep(min(20 * n, 75))
    print("done, jobs left:", len(queue), flush=True)


if __name__ == "__main__":
    main()
