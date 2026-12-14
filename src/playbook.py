"""Precedent playbook for Bot 19 "Panel": past oil market episodes, picked by simple keyword match.

data/playbook.md holds well established history plus the bot's own log episodes (a generated block, see
scripts/playbook_build.py). `top_episodes` returns the few most relevant to a piece of text. No model call.

Point in time: an episode with a `known` field (every own-log episode) is only returned when `known` is at or
before the hour being scored, so a backtest never sees an outcome that had not yet happened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

PLAYBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "playbook.md"
FALLBACK_IDS = ("israel-iran-june-2025", "iran-missiles-oct-2024", "soleimani-2020")

_STOP = frozenset("""about after again against also because been before being between both could does doing down during each from have
having here into just more most much only other over same should some such than that their them then there these they this those through
under until very were what when where which while will with within would your oil brent crude price prices market markets said says
say new report reports news today week year years first last""".split())
_WORD = re.compile(r"[a-z][a-z\-]{3,}")
_HEADER = re.compile(r"^## id:\s*(?P<head>.+)$")

# Words in a headline that point at a playbook tag. A tag also matches directly when it appears in the text.
SYNONYMS: Dict[str, Sequence[str]] = {
    "ceasefire": ("cease-fire", "ceasefire", "truce", "peace deal", "peace talks", "de-escalat", "deal reached", "armistice"),
    "strike": ("strike", "strikes", "struck", "airstrike", "bombing", "bombed"),
    "attack": ("attack", "attacked", "assault", "drone", "missile", "missiles"),
    "tanker": ("tanker", "tankers", "vessel", "supertanker", "ship hit", "mine strike", "mines"),
    "hormuz": ("hormuz", "strait", "gulf of oman", "persian gulf"),
    "opec": ("opec", "output cut", "production cut", "quota", "opec+"),
    "cut": ("cut", "cuts", "reduce output"),
    "war powers": ("war powers", "congress", "senate vote", "house vote"),
    "vote": ("vote", "votes", "resolution", "senate", "house passes"),
    "sanctions": ("sanction", "sanctions", "embargo", "ban"),
    "invasion": ("invasion", "invade", "invaded", "ground troops"),
    "houthi": ("houthi", "houthis", "red sea", "yemen"),
    "red sea": ("red sea", "bab el-mandeb", "houthi"),
    "iran": ("iran", "iranian", "tehran"),
    "israel": ("israel", "israeli", "netanyahu", "idf"),
    "saudi": ("saudi", "aramco", "riyadh"),
    "retaliation": ("retaliat", "response to", "revenge", "vows to respond"),
    "spike": ("surge", "soar", "jump", "spike", "rally", "rockets"),
    "collapse": ("plunge", "tumble", "slump", "sink", "sell-off", "selloff", "slide", "falls"),
    "supply": ("supply", "output", "barrels", "exports", "outage", "shut in", "shutdown"),
    "sell the fact": ("priced in", "already priced", "sell the fact", "buy the rumor", "buy the rumour"),
    "fade": ("fade", "fades", "retreat", "gives up gains", "pares gains", "erases gains"),
    "politics": ("trump", "election", "midterm", "white house", "leader", "prime minister"),
    "infrastructure": ("refinery", "pipeline", "facility", "facilities", "terminal", "oil field", "oilfield"),
    "missile": ("missile", "missiles", "ballistic"),
    "drone": ("drone", "drones"),
}


@dataclass
class Episode:
    id: str
    date: str
    tags: List[str]
    known: str                       # UTC ISO time the outcome was complete ("" for static history)
    fields: Dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return " ".join(self.fields.get(k, "") for k in ("Event", "Brent", "Lesson"))

    def render(self) -> str:
        f = self.fields
        return "[%s | %s] Event: %s\n  Brent: %s\n  Lesson: %s\n  Certainty: %s" % (
            self.id, self.date, f.get("Event", ""), f.get("Brent", ""), f.get("Lesson", ""), f.get("Certainty", ""))


def _parse_time(value: str) -> Optional[datetime]:
    from .events import parse_time
    return parse_time(value) if value else None


def load(path: Optional[Path] = None) -> List[Episode]:
    path = Path(path) if path else PLAYBOOK_PATH
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: List[Episode] = []
    cur: Optional[Episode] = None
    for line in lines:
        m = _HEADER.match(line)
        if m:
            parts = [p.strip() for p in m.group("head").split("|")]
            meta = {"id": parts[0]}
            for p in parts[1:]:
                if ":" in p:
                    k, v = p.split(":", 1)
                    meta[k.strip()] = v.strip()
            cur = Episode(id=parts[0], date=meta.get("date", ""), tags=[t.strip().lower() for t in meta.get("tags", "").split(",") if t.strip()],
                          known=meta.get("known", ""))
            out.append(cur)
            continue
        if cur is not None:
            mm = re.match(r"^(Event|Brent|Lesson|Certainty):\s*(.*)$", line)
            if mm:
                cur.fields[mm.group(1)] = mm.group(2).strip()
            elif line.startswith("<!--") or line.startswith("## ") or line.startswith("# "):
                cur = None
    return out


def _tokens(text: str) -> set:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def relevance(ep: Episode, query: str) -> float:
    q = query.lower()
    qt = _tokens(q)
    score = 0.0
    for tag in ep.tags:
        keys = SYNONYMS.get(tag, ()) or ()
        if tag in q:
            score += 3.0
        elif any(k in q for k in keys):
            score += 2.0
    score += 0.5 * len(qt & _tokens(ep.text))
    return score


def top_episodes(query: str, now: Optional[datetime] = None, n: int = 3, episodes: Optional[Sequence[Episode]] = None) -> List[Episode]:
    """The n most relevant episodes for `query` (headlines, driver, reasoning), by keyword match, known at `now`."""
    eps = list(episodes) if episodes is not None else load()
    usable = []
    for ep in eps:
        if ep.known and now is not None:
            k = _parse_time(ep.known)
            if k is not None and k > now:
                continue
        usable.append(ep)
    ranked = sorted(usable, key=lambda e: (-relevance(e, query), e.date), reverse=False)
    # ties go to the more recent date: sort by relevance desc, then date desc
    ranked = sorted(usable, key=lambda e: (relevance(e, query), e.date), reverse=True)
    picked = [e for e in ranked if relevance(e, query) > 0][:n]
    if len(picked) < n:
        by_id = {e.id: e for e in usable}
        for fid in FALLBACK_IDS:
            if len(picked) >= n:
                break
            if fid in by_id and by_id[fid] not in picked:
                picked.append(by_id[fid])
    return picked[:n]


def render(episodes: Sequence[Episode]) -> str:
    if not episodes:
        return "(no playbook episodes)"
    return "\n".join(e.render() for e in episodes)
