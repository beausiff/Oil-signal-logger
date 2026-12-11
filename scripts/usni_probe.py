"""One off probe: can GitHub Actions reach USNI News, and what do the weekly Fleet and Marine
Tracker pages look like? Writes backtest/usni_probe.txt. At most 40 requests. No keys needed."""
from __future__ import annotations

import html
import json
import re
import sys
import time

import requests

OUT = "backtest/usni_probe.txt"
UA = "Mozilla/5.0 (compatible; oil-signal-research/1.0; paper trading research log)"
lines = []
used = {"n": 0}
CAP = 40


def say(text):
    print(text)
    lines.append(text)


def get(url, **kw):
    if used["n"] >= CAP:
        say("request cap reached")
        return None
    used["n"] += 1
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html,application/json"}, timeout=25, **kw)
    except Exception as exc:  # noqa: BLE001
        say("GET %s -> EXC %s: %s" % (url, type(exc).__name__, str(exc)[:150]))
        return None
    say("GET %s -> %s %s bytes=%d" % (url, r.status_code, r.headers.get("content-type", ""), len(r.content)))
    time.sleep(1.0)
    return r


def text_of(markup):
    markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", markup)
    markup = re.sub(r"(?s)<[^>]+>", " ", markup)
    out = []
    for ln in html.unescape(markup).splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln:
            out.append(ln)
    return out


def main():
    j = get("https://news.usni.org/wp-json/wp/v2/posts", params={"search": "fleet and marine tracker", "per_page": 20,
                                                                 "after": "2026-10-20T00:00:00",
                                                                 "_fields": "id,date,link,title,content"})
    posts = []
    if j is not None and j.status_code == 200:
        try:
            posts = j.json()
        except ValueError:
            say("wp-json not JSON: %r" % j.text[:200])
    trackers = [p for p in posts if "fleet-and-marine-tracker" in p.get("link", "")]
    say("tracker posts with content: %d of %d" % (len(trackers), len(posts)))
    for k, p in enumerate(sorted(trackers, key=lambda p: p["date"])):
        body = text_of(p.get("content", {}).get("rendered", ""))
        say("")
        say("PAGE %s %s: %d text lines, %d chars" % (p["date"], p["link"], len(body), sum(len(b) for b in body)))
        if k in (1, len(trackers) - 1):
            for ln in body[:140]:
                say("  | " + ln[:400])
        else:
            key = re.compile(r"CVN|strike group|Middle East|Arabian|Red Sea|Mediterranean|Persian|Gulf|Indian Ocean", re.I)
            for ln in [b for b in body if key.search(b)][:25]:
                say("  | " + ln[:300])
    say("requests used: %d" % used["n"])
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
