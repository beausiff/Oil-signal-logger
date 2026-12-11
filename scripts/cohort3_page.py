"""The "Bot 17: Anticipation" section of the Oil Bot Race page. Pure: rows in, an HTML string out.

Bot 17 starts late (at its first logged forecast) and is NOT part of the race result: it is shown
beside Bot 1 and buy and hold over its own hours only. Styling reuses the page's own classes.
"""

from __future__ import annotations

from typing import List

from scripts import leaderboard
from scripts.trade_story import trim
from src.outcomes import parse_utc

HEADING = "Bot 17: Anticipation (late entry, not part of the race)"
REASON = {"catalyst": "left after the event", "horizon": "forecast horizon reached", "stop": "stop loss",
          "friday": "Friday close"}
RULE = ("Bot 17 tries to get ahead of the price. Each hour a model reads the new headlines into a log of coming events "
        "(votes, elections, leadership changes, deadlines, OPEC and US oil stocks reports), then forecasts the next "
        "24 hours using that log, the last 7 days of the story and where US aircraft carriers are. It trades paper money only, "
        "and never touches the OANDA practice account. It buys or sells short when its forecast is strong, and gets out "
        "shortly after the event it named, at its forecast horizon, at the 3% stop, or on Friday.")


def _table(bp, c3: dict) -> str:
    started = c3["started"]
    head = ('<tr><th>Bot</th><th>Reads</th><th class="n">Closed trades</th><th class="n">Winners</th>'
            '<th class="n">$100 is now</th><th class="n">Return</th><th>Open position</th></tr>')
    body = []
    for label, bot in (("Bot 17: Anticipation", c3["bot"]), ("Bot 1 over the same hours", c3["bot1"])):
        if bot is None:
            continue
        body.append('<tr><td class="bot">%s</td><td>%s</td><td class="n">%d</td><td class="n">%d</td>%s<td>%s</td></tr>'
                    % (bp.esc(label), "Anticipation model" if bot["key"] == "anticipation" else bp.scorer_cell(bot),
                       bot["trades"], bot["winners"], bp.balance_cells(bot["balance_now"]), bp.esc(bp.open_text(bot))))
    bench = c3.get("benchmark")
    cells = bp.balance_cells(bench.get("balance_now") if (started and bench) else None)
    body.append('<tr class="bench"><td class="bot">Just holding oil</td><td></td><td class="n"></td><td class="n"></td>%s'
                '<td>held the whole time</td></tr>' % cells)
    return '<div class="tablebox"><table>\n<thead>%s</thead>\n<tbody>\n%s\n</tbody></table></div>' % (head, "\n".join(body))


def _trades(bp, rows: List[dict]) -> str:
    race = leaderboard.cohort3_rows(rows)
    by_run = {str(r.get("run_utc", "")).strip(): r for r in race}
    trades, position = leaderboard.run_bot(leaderboard.BOT17, race)
    if not trades and not position.is_open:
        return '<p class="empty">No trades yet.</p>'
    out = ['<h3>Bot 17 trades and the event behind each</h3>', '<ol class="tl">']
    balance = leaderboard.STARTING_BALANCE
    for t in trades:
        balance *= 1.0 + t["pnl_pct"] / 100.0
        entry = by_run.get(str(t["entry_utc"]).strip(), {})
        driver = t.get("driver") or "none named"
        out.append('<li><div class="tr"><span class="side %s">%s</span><span>In %s on %s</span><span>Out %s on %s</span>'
                   '<span>%s</span><span class="res %s">%s</span><span>balance %s</span></div>'
                   % (bp.esc(t["side"]), bp.esc(t["side"].upper()), bp.money(t["entry_price"], signed=False),
                      bp.esc(bp.when_text(t["entry_utc"])), bp.money(t["exit_price"], signed=False),
                      bp.esc(bp.when_text(t["exit_utc"])), bp.esc(REASON.get(t["reason"], t["reason"])),
                      bp.tone(t["pnl_pct"]), bp.esc(bp.pct(t["pnl_pct"])), bp.esc(bp.money(balance, signed=False))))
        out.append('<div class="quote"><p class="q">“%s”</p><p class="src">Event it named: %s. %s</p></div>'
                   % (bp.esc(trim(entry.get("reasoning_b17"), 240)), bp.esc(driver),
                      bp.esc(("Expected at %s UTC." % t["catalyst_utc"].replace("T", " ")) if t.get("catalyst_utc") else "No time given.")))
        out.append("</li>")
    if position.is_open:
        out.append('<li><div class="tr"><span class="side %s">%s</span><span>Open since %s at %s</span></div></li>'
                   % (bp.esc(position.side), bp.esc(position.side.upper()), bp.esc(bp.when_text(position.entry_utc or "")),
                      bp.money(position.entry_price, signed=False)))
    out.append("</ol>")
    return "\n".join(out)


def section_html(rows: List[dict]) -> str:
    from scripts import build_page as bp
    c3 = leaderboard.standings(rows, with_luck=False)["cohort3"]
    out = ['<section id="bot17">\n<h2>%s</h2>' % bp.esc(HEADING), '<p class="lede">%s</p>' % bp.esc(RULE)]
    if not c3["started"]:
        out.append('<p class="note">Bot 17 has not started. It starts at the first hour that logs its forecast. %s</p>' % bp.esc(c3["note"]))
        out.append(_table(bp, c3))
        out.append("</section>")
        return "\n".join(out)
    start = parse_utc(c3["start_utc"])
    when = ("%s %s UTC" % (bp.day_text(start), start.strftime("%H:%M"))) if start else "an unknown time"
    out.append('<p class="note">Bot 17 started late, at %s, so it is compared only with Bot 1 and with just holding oil over the same hours. '
               'It is not part of the race result and is not ranked with Bots 1 to 16. A few weeks of rows cannot show whether it works.</p>'
               % bp.esc(when))
    out.append(_table(bp, c3))
    out.append(_trades(bp, rows))
    out.append("</section>")
    return "\n".join(out)
