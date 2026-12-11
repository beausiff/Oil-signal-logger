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
    r = get("https://news.usni.org/category/fleet-tracker")
    if r is not None and r.status_code != 200:
        say("body start: %r" % r.text[:300])
    links = []
    if r is not None and r.status_code == 200:
        links = sorted(set(re.findall(r'href="(https://news\.usni\.org/\d{4}/\d\d/\d\d/[^"]*fleet-and-marine-tracker[^"]*)"', r.text)))
        say("tracker links on category page: %d" % len(links))
        for u in links[:12]:
            say("  " + u)
    j = get("https://news.usni.org/wp-json/wp/v2/posts", params={"search": "fleet and marine tracker", "per_page": 20,
                                                                 "after": "2026-10-20T00:00:00", "_fields": "id,date,slug,link,title"})
    posts = []
    if j is not None and j.status_code == 200:
        try:
            posts = j.json()
        except ValueError:
            say("wp-json not JSON: %r" % j.text[:200])
        say("wp-json posts: %d" % len(posts))
        for p in posts:
            say("  %s %s" % (p.get("date"), p.get("link")))
    elif j is not None:
        say("wp-json body start: %r" % j.text[:200])
    pages = [p["link"] for p in posts if "tracker" in p.get("link", "")] or links
    shown = 0
    for u in pages[:3]:
        pr = get(u)
        if pr is None or pr.status_code != 200:
            continue
        body = text_of(pr.text)
        say("PAGE %s: %d text lines" % (u, len(body)))
        key = re.compile(r"CVN|carrier|strike group|amphibious|ARG|MEU|Middle East|Arabian|Red Sea|Mediterranean|Persian|Gulf|Indian Ocean|Fleet Tracker|Marine Tracker", re.I)
        picked = [ln for ln in body if key.search(ln)]
        say("  matching lines: %d" % len(picked))
        for ln in picked[:60]:
            say("  | " + ln[:300])
        shown += 1
    say("requests used: %d" % used["n"])
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
