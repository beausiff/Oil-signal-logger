"""Input 3: military aviation over the Gulf region, and airspace bulletins.

Aviation counts
* adsb.lol  https://api.adsb.lol/v2/mil  (all military flagged aircraft worldwide, one request,
  free, no key, reachable from Actions, 80 KB). Community fed, so coverage over Iran, Iraq and
  the Gulf is thin and many military aircraft switch the transponder off: a count is a lower
  bound and a change in it can be coverage, not activity. Treat as a weak, noisy flag.
* airplanes.live /v2/mil answers 403 "Missing or invalid API key": needs a key, listed for the owner.
* OpenSky anonymous states/all works for a bounding box but has no military flag and no history.
* ADS-B Exchange is paid: not used.
No history exists for November: these feeds serve the present only. The log starts the day the
collector starts, so this input cannot be backtested.

Airspace bulletins
* FAA NOTAM API (external-api.faa.gov) answers 401: needs a client id and secret from a human signup. Owner item.
* EASA Conflict Zone Information Bulletins page is public HTML (parse_czib).
* Safe Airspace is a JS app; no stable open API found. Not used.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Callable, Dict, List, Optional

from . import common
from .common import http_get

ADSB_MIL = "https://api.adsb.lol/v2/mil"
EASA_CZIB = "https://www.easa.europa.eu/en/domains/air-operations/czibs"

# lat_min, lat_max, lon_min, lon_max
REGIONS = {
    "gulf": (22.0, 31.0, 44.0, 60.0),       # Persian Gulf, Hormuz, Gulf of Oman
    "iran_iraq": (25.0, 38.0, 38.0, 63.0),
    "levant": (29.0, 35.5, 32.0, 38.0),     # Israel, Lebanon, Jordan, eastern Med coast
    "red_sea": (12.0, 28.0, 32.0, 45.0),
}
TANKER = ("K35", "KC1", "KC3", "KC4", "A332", "MRTT", "K10", "DC10")
AEW_ISR = ("E3", "E6", "E8", "R135", "RC13", "U2", "Q4", "RQ4", "P8", "MQ9", "MQ1", "E2", "EP3", "C130J-ISR", "GLEX", "BE20", "E737")
BOMBER = ("B52", "B1", "B2", "B21")
FIGHTER = ("F15", "F16", "F35", "F22", "FA18", "F18", "A10", "EUFI", "RFAL", "TORN")


def category(type_code: Optional[str]) -> str:
    t = (type_code or "").upper()
    for name, prefixes in (("tanker", TANKER), ("aew_isr", AEW_ISR), ("bomber", BOMBER), ("fighter", FIGHTER)):
        if any(t.startswith(p) for p in prefixes):
            return name
    return "other"


def in_box(ac: dict, box) -> bool:
    lat, lon = ac.get("lat"), ac.get("lon")
    if lat is None or lon is None:
        return False
    return box[0] <= lat <= box[1] and box[2] <= lon <= box[3]


def summarize(aircraft: List[dict]) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for region, box in REGIONS.items():
        counts = {"total": 0, "tanker": 0, "aew_isr": 0, "bomber": 0, "fighter": 0, "other": 0}
        for ac in aircraft:
            if in_box(ac, box):
                counts["total"] += 1
                counts[category(ac.get("t"))] += 1
        out[region] = counts
    return out


def collect_aviation(now: datetime, get: Callable = http_get) -> List[dict]:
    r = get(ADSB_MIL, max_bytes=3_000_000)
    data = r.json() if r.ok else None
    if not isinstance(data, dict) or "ac" not in data:
        return []
    summary = summarize(data["ac"])
    rows = [common.row(now, "mil:worldwide_total", len(data["ac"]), now, "adsb.lol", "military flagged aircraft with a position fix feed-wide")]
    for region, counts in summary.items():
        for cat in ("total", "tanker", "aew_isr", "bomber", "fighter"):
            rows.append(common.row(now, f"mil:{region}:{cat}", counts[cat], now, "adsb.lol", "lower bound, community ADS-B coverage"))
    return rows


# -------------------------------------------------------------- airspace --

CZIB_REGION = re.compile(r"iran|iraq|israel|lebanon|syria|jordan|yemen|saudi|kuwait|bahrain|qatar|emirates|uae|oman|persian gulf|gulf of oman|red sea|tehran|baghdad|hormuz|cyprus|egypt", re.I)
CZIB_BLOCK = re.compile(r'<div class="cz-title">(?P<title>.*?)</div>\s*<div class="czib_number">(?P<num>.*?)</div>.*?cz-status cz-status-(?P<status>[A-Za-z]+)', re.S)


def parse_czib(html: str) -> List[dict]:
    """CZIB rows from the EASA listing (title, number, Active or not). Brittle by nature (HTML scraping):
    returns [] rather than guessing when the markup changes."""
    out, seen = [], set()
    for m in CZIB_BLOCK.finditer(html or ""):
        num = re.sub(r"\s+", " ", m.group("num")).strip()
        title = re.sub(r"<[^>]+>|\s+", " ", m.group("title")).strip()
        if num in seen:
            continue
        seen.add(num)
        out.append({"id": num, "title": title, "active": m.group("status").lower() == "active",
                    "region_hit": bool(CZIB_REGION.search(title))})
    return out


def collect_airspace(now: datetime, get: Callable = http_get) -> List[dict]:
    r = get(EASA_CZIB, max_bytes=2_000_000)
    if not r.ok:
        return []
    items = parse_czib(r.text)
    if not items:
        return []
    active = [i for i in items if i["active"]]
    hits = [i for i in active if i["region_hit"]]
    return [common.row(now, "airspace:easa_czib_active_total", len(active), now, "easa", f"{len(items)} bulletins listed"),
            common.row(now, "airspace:easa_czib_gulf_region", len(hits), now, "easa", "; ".join(f"{i['id']} {i['title'][:40]}" for i in hits[:10]))]
