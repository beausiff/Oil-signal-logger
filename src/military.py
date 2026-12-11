"""US carrier and amphibious group positions for Bot 17, from the weekly USNI News
Fleet and Marine Tracker.

The tracker pages themselves are behind a Cloudflare check that refuses GitHub Actions, but
news.usni.org's WordPress JSON API serves the same post text without it (tested from Actions on
2026-12-11, see backtest/usni_probe.txt). One request returns the recent weekly posts.

Everything here that parses is pure and tested on a text fixture. The fetch takes an injectable
`get`, so no test touches the network. Any failure returns None / empty and the caller says so:
Bot 17 then has only what the headlines report (the event log's military items).
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence

from .outcomes import parse_utc

API_URL = "https://news.usni.org/wp-json/wp/v2/posts"
USER_AGENT = "Mozilla/5.0 (compatible; oil-signal-research/1.0; paper trading research log)"
FETCH_TIMEOUT = 20
REFETCH_HOURS = 6

# Nimitz and Ford class carriers, by hull number.
CARRIERS: Dict[int, str] = {
    68: "Nimitz", 69: "Dwight D. Eisenhower", 70: "Carl Vinson", 71: "Theodore Roosevelt", 72: "Abraham Lincoln",
    73: "George Washington", 74: "John C. Stennis", 75: "Harry S. Truman", 76: "Ronald Reagan",
    77: "George H.W. Bush", 78: "Gerald R. Ford", 79: "John F. Kennedy",
}
_BY_KEY = {re.sub(r"[^a-z]", "", n.lower()): h for h, n in CARRIERS.items()}

CENTCOM_REGIONS = ("Arabian Sea", "Red Sea", "Persian Gulf", "Gulf of Oman", "Gulf of Aden", "Strait of Hormuz",
                   "Bab el-Mandeb")
REGIONS = CENTCOM_REGIONS + ("Eastern Mediterranean", "Mediterranean Sea", "Mediterranean", "Indian Ocean",
                             "Andaman Sea", "Philippine Sea", "South China Sea", "East China Sea", "Sea of Japan",
                             "Western Pacific", "Eastern Pacific", "Atlantic Ocean", "Caribbean", "Baltic Sea",
                             "North Sea", "Black Sea", "Gulf of Mexico", "Coral Sea", "Timor Sea")

_CVN = re.compile(r"USS ([A-Z][A-Za-z.\-]*(?: [A-Za-z.\-]+){0,4}?) \(CVN[- ]?(\d+)\)")
_CSG = re.compile(r"((?:[A-Z][A-Za-z.\-]*\s+){1,4}?)Carrier Strike Group")
_AMPH = re.compile(r"USS ([A-Z][A-Za-z.\-]*(?: [A-Za-z.\-]+){0,2}?) \((LHD|LHA|LPD)[- ]?(\d+)\)")
_HEADING = re.compile(r"^(?:In|At|Off|Near|Around)\s+(?:the\s+)?([A-Z][A-Za-z.\- ]{2,40})$")
_CAPTION = re.compile(r"(US Navy photo|U\.S\. Navy photo|Marine Corps photo|photo\)?$|photo by )", re.I)
_SKIP = re.compile(r"homeported|is composed of|Carrier Air Wing|Squadron|Destroyer Squadron", re.I)
_LEFT = re.compile(r"(departed|left|leaves|leaving|exited|exits)\b.{0,60}(5th Fleet|Middle East|Arabian Sea|Red Sea|CENTCOM|Central Command)", re.I)
_MOVE = re.compile(r"\b(en route|transit(?:s|ing|ed)?|heading|bound for|deploy(?:s|ed|ing) to|arriv(?:e|es|ed|ing)|enter(?:s|ed|ing)?|"
                   r"depart(?:s|ed|ing)?|leav(?:e|es|ing)|left|returned|returns|sailing|operat(?:es|ing))\b", re.I)
_TOWARD = re.compile(r"(en route|transit|heading|bound for|deploy(?:s|ed|ing) to|arriv|enter).{0,80}"
                     r"(Middle East|Mediterranean|Arabian Sea|Red Sea|5th Fleet|Gulf|CENTCOM|Central Command|Indian Ocean)", re.I)


def carrier_hull(name: str) -> Optional[int]:
    return _BY_KEY.get(re.sub(r"[^a-z]", "", name.lower()))


def html_to_lines(markup: str) -> List[str]:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup or "")
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>|</figcaption>", "\n", markup)
    markup = re.sub(r"(?s)<[^>]+>", " ", markup)
    out = []
    for ln in html.unescape(markup).splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln:
            out.append(ln)
    return out


def _region(line: str, heading: str) -> str:
    for r in REGIONS:
        if re.search(r"\b%s\b" % re.escape(r), line):
            return "Eastern Mediterranean" if r == "Eastern Mediterranean" else ("Mediterranean Sea" if r == "Mediterranean" else r)
    for r in REGIONS:
        if r.lower() in heading.lower():
            return r
    return heading or "unknown"


def group_of(region: str, line: str) -> str:
    """CENTCOM, East Med, Med, Indian Ocean, or elsewhere. A line that says the ship left 5th
    Fleet is not CENTCOM even if its heading still is."""
    if _LEFT.search(line):
        return "left CENTCOM"
    if region in CENTCOM_REGIONS or re.search(r"5th Fleet|U\.S\. Central Command", line) and "7th Fleet" not in line:
        return "CENTCOM"
    if region == "Eastern Mediterranean":
        return "East Med"
    if region.startswith("Mediterranean"):
        return "Med"
    if region == "Indian Ocean":
        return "Indian Ocean"
    return "elsewhere"


def parse_tracker(lines: Sequence[str]) -> dict:
    """The structured state of one weekly page: carriers and amphibious ships with a region,
    a group and the page's own status sentence. Captions (photo lines) are used only when a
    ship has no status sentence."""
    heading = ""
    carriers: Dict[int, dict] = {}
    amphibs: Dict[str, dict] = {}
    for line in lines:
        m = _HEADING.match(line)
        if m and "USS" not in line and not line.endswith("."):
            heading = m.group(1).strip()
            continue
        # A sentence glued to the composition note ("... Arabian Sea. Strike Group 9 is composed of ...") keeps its first part.
        line = re.split(r"\s+Strike Group \d+ is composed", line)[0].strip()
        if not line:
            continue
        # Photo captions and the homeport line are only a fallback for a ship with no status sentence.
        caption = bool(_CAPTION.search(line)) or "homeported" in line
        if _SKIP.search(line) and not _CVN.search(line) and not _CSG.search(line):
            continue
        found = []
        for cm in _CVN.finditer(line):
            hull = int(cm.group(2))
            if 60 < hull < 100:
                found.append(hull)
        for cm in _CSG.finditer(line):
            words = cm.group(1).split()
            for k in range(len(words)):          # "The George H.W. Bush": drop leading words until a carrier name fits
                hull = carrier_hull(" ".join(words[k:]))
                if hull:
                    found.append(hull)
                    break
        for hull in dict.fromkeys(found):
            toward = bool(_TOWARD.search(line)) and not _LEFT.search(line)
            # A ship that is heading somewhere is where the heading says it is now, not where it is going.
            region = (heading or _region(line, heading)) if toward else _region(line, heading)
            entry = {"hull": hull, "name": CARRIERS.get(hull, "CVN-%d" % hull), "region": region,
                     "group": group_of(region, line), "line": line[:260], "caption": caption,
                     "toward_mideast": toward,
                     "moving": sorted({w.lower() for w in _MOVE.findall(line)})[:4]}
            old = carriers.get(hull)
            if old is None or (old["caption"] and not caption):
                carriers[hull] = entry
        if not caption and "mphibious" in line:
            for am in _AMPH.finditer(line):
                key = "%s-%s" % (am.group(2), am.group(3))
                region = _region(line, heading)
                amphibs.setdefault(key, {"name": am.group(1).strip(), "hull": key, "region": region,
                                         "group": group_of(region, line), "line": line[:220]})
    ordered = [carriers[h] for h in sorted(carriers)]
    return {"carriers": [{k: v for k, v in c.items() if k != "caption"} for c in ordered],
            "amphibs": list(amphibs.values()),
            "centcom_carriers": [c["name"] for c in ordered if c["group"] == "CENTCOM"],
            "toward": [c["name"] for c in ordered if c["toward_mideast"]]}


def diff_states(prev: Optional[dict], cur: dict) -> List[str]:
    """What changed since the previous weekly page: ships that arrived in or left CENTCOM / the Med."""
    if not prev:
        return []
    old = {c["hull"]: c for c in prev.get("carriers", [])}
    out = []
    for c in cur.get("carriers", []):
        before = old.get(c["hull"])
        b = before["group"] if before else "not listed"
        if b != c["group"] and ("CENTCOM" in (b, c["group"]) or "East Med" in (b, c["group"]) or "Med" in (b, c["group"])):
            out.append("USS %s: %s -> %s (%s)" % (c["name"], b, c["group"], c["region"]))
    for hull, before in old.items():
        if hull not in {c["hull"] for c in cur.get("carriers", [])} and before["group"] in ("CENTCOM", "East Med", "Med"):
            out.append("USS %s: no longer listed (was %s)" % (before["name"], before["group"]))
    return out


def render(state: Optional[dict], now: datetime, published_utc: str = "", status: str = "") -> str:
    """The text the anticipation prompt reads."""
    if not state:
        return ("(USNI weekly tracker unavailable%s: no structured carrier positions. Rely on the carrier and "
                "deployment items in the event log, which come from headlines only.)" % ((", " + status) if status else ""))
    pub = parse_utc(published_utc) if published_utc else None
    age = ("%.1f days old" % ((now - pub).total_seconds() / 86400.0)) if pub else "age unknown"
    lines = ["USNI News Fleet and Marine Tracker, published %s (%s; weekly, so positions can be up to a week stale):"
             % (published_utc[:16] if published_utc else "?", age)]
    cent = state.get("centcom_carriers", [])
    lines.append("Carriers in the CENTCOM area (Arabian Sea, Red Sea, Gulf): %s." % (", ".join(cent) if cent else "none"))
    for c in state.get("carriers", []):
        if c["group"] in ("CENTCOM", "East Med", "Med", "Indian Ocean", "left CENTCOM") or c.get("toward_mideast"):
            lines.append("- USS %s (CVN-%d): %s [%s]%s. Page says: %s" % (
                c["name"], c["hull"], c["region"], c["group"], " HEADING TOWARD THE REGION" if c.get("toward_mideast") else "",
                c["line"][:170]))
    others = [c["name"] for c in state.get("carriers", []) if c["group"] == "elsewhere"]
    if others:
        lines.append("Other deployed carriers (outside the region): %s." % ", ".join(others))
    for a in state.get("amphibs", []):
        if a["group"] in ("CENTCOM", "East Med", "Med", "Indian Ocean"):
            lines.append("- amphibious USS %s (%s): %s [%s]" % (a["name"], a["hull"], a["region"], a["group"]))
    for change in state.get("changes", []):
        lines.append("Changed since the previous weekly page: %s" % change)
    return "\n".join(lines)


# --------------------------------------------------------------------- fetch --

@dataclass
class Page:
    published_utc: str
    url: str
    title: str
    lines: List[str]


def fetch_pages(get: Callable, after: datetime, per_page: int = 12) -> List[Page]:
    """The weekly tracker posts published after `after`, oldest first. ONE request. `get` is
    requests.get or a stand in. Raises on a failed request: the caller counts and reports it."""
    resp = get(API_URL, params={"search": "fleet and marine tracker", "per_page": per_page,
                                "after": after.strftime("%Y-%m-%dT%H:%M:%S"),
                                "_fields": "id,date_gmt,link,title,content"},
               headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=FETCH_TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError("usni_http_%s" % resp.status_code)
    pages = []
    for post in resp.json():
        link = str(post.get("link", ""))
        if "fleet-and-marine-tracker" not in link:
            continue
        # date_gmt, not date: the plain date is US Eastern local time, five hours behind UTC,
        # which would let a backtest use a page before it was published.
        when = str(post.get("date_gmt", ""))
        pages.append(Page(published_utc=when[:19] + "+00:00" if len(when) >= 19 else when, url=link,
                          title=html.unescape(str(post.get("title", {}).get("rendered", ""))),
                          lines=html_to_lines(post.get("content", {}).get("rendered", ""))))
    pages.sort(key=lambda p: p.published_utc)
    return pages


def state_for_page(page: Page, prev: Optional[dict] = None) -> dict:
    state = parse_tracker(page.lines)
    state["changes"] = diff_states(prev, state)
    state["published_utc"] = page.published_utc
    state["url"] = page.url
    return state


def latest_before(states: Sequence[dict], when: datetime) -> Optional[dict]:
    """The newest weekly state published at or before `when` (the backtest's no lookahead rule)."""
    best = None
    for s in states:
        pub = parse_utc(s.get("published_utc", ""))
        if pub is not None and pub <= when and (best is None or pub > parse_utc(best["published_utc"])):
            best = s
    return best


def dumps(state: dict) -> str:
    return json.dumps(state, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
