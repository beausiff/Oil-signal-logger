"""The "Bot 18: Edge" section of the Oil Bot Race page. Pure: rows in, an HTML string out.

Bot 18 starts late (at its first logged forecast) and is NOT part of the race result: it is shown
beside Bot 1, Bot 17 and buy and hold over its own hours only. Styling reuses the page's own classes.
"""

from __future__ import annotations

from typing import List

from scripts import leaderboard
from scripts.trade_story import trim
from src.outcomes import parse_utc

HEADING = "Bot 18: Edge (late entry, not part of the race)"
REASON = {"catalyst": "left after the event", "horizon": "forecast horizon reached", "stop": "stop loss",
          "friday": "Friday close"}
RULE = ("Bot 18 is Bot 17 with more to read. Each hour a model reads the new headlines into a log of coming events (only "
        "concrete dated ones, not generic threats), then forecasts the next 24 hours using that log, prediction market "
        "odds on the Iran war, Hormuz and Israeli leadership and how they moved, the oil volatility index, how far oil "
        "has already moved against the news, and its own track record. A shift in the odds that oil has not yet followed "
        "is treated as a lead; a move that has already happened is treated as priced. It trades paper money only, never "
        "touches the OANDA practice account, and will not buy after a rise or sell after a fall that is already big "
        "(the threshold was picked on the first half of last month's replay only).")


def _table(bp, c4: dict) -> str:
    started = c4["started"]
    head = ('<tr><th>Bot</th><th>Reads</th><th class="n">Closed trades</th><th class="n">Winners</th>'
            '<th class="n">$100 is now</th><th class="n">Return</th><th>Open position</th></tr>')
    body = []
    for label, bot in (("Bot 18: Edge", c4["bot"]), ("Bot 1 over the same hours", c4["bot1"]),
                       ("Bot 17 over the same hours", c4.get("bot17"))):
        if bot is None:
            continue
        reads = {"edge": "Edge model", "anticipation": "Anticipation model"}.get(bot["key"]) or bp.scorer_cell(bot)
        body.append('<tr><td class="bot">%s</td><td>%s</td><td class="n">%d</td><td class="n">%d</td>%s<td>%s</td></tr>'
                    % (bp.esc(label), reads, bot["trades"], bot["winners"], bp.balance_cells(bot["balance_now"]),
                       bp.esc(bp.open_text(bot))))
    bench = c4.get("benchmark")
    cells = bp.balance_cells(bench.get("balance_now") if (started and bench) else None)
    body.append('<tr class="bench"><td class="bot">Just holding oil</td><td></td><td class="n"></td><td class="n"></td>%s'
                '<td>held the whole time</td></tr>' % cells)
    return '<div class="tablebox"><table>\n<thead>%s</thead>\n<tbody>\n%s\n</tbody></table></div>' % (head, "\n".join(body))


def _trades(bp, rows: List[dict]) -> str:
    race = leaderboard.cohort4_rows(rows)
    by_run = {str(r.get("run_utc", "")).strip(): r for r in race}
    trades, position = leaderboard.run_bot(leaderboard.BOT18, race)
    if not trades and not position.is_open:
        return '<p class="empty">No trades yet.</p>'
    out = ['<h3>Bot 18 trades and the event behind each</h3>', '<ol class="tl">']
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
        faded = " Entered against the forecast (faded a move already made)." if t.get("faded") else ""
        out.append('<div class="quote"><p class="q">“%s”</p><p class="src">Event it named: %s. %s%s</p></div>'
                   % (bp.esc(trim(entry.get("reasoning_b18"), 240)), bp.esc(driver),
                      bp.esc(("Expected at %s UTC." % t["catalyst_utc"].replace("T", " ")) if t.get("catalyst_utc") else "No time given."),
                      bp.esc(faded)))
        out.append("</li>")
    if position.is_open:
        out.append('<li><div class="tr"><span class="side %s">%s</span><span>Open since %s at %s</span></div></li>'
                   % (bp.esc(position.side), bp.esc(position.side.upper()), bp.esc(bp.when_text(position.entry_utc or "")),
                      bp.money(position.entry_price, signed=False)))
    out.append("</ol>")
    return "\n".join(out)


def section_html(rows: List[dict]) -> str:
    from scripts import build_page as bp
    c4 = leaderboard.standings(rows, with_luck=False)["cohort4"]
    out = ['<section id="bot18">\n<h2>%s</h2>' % bp.esc(HEADING), '<p class="lede">%s</p>' % bp.esc(RULE)]
    if not c4["started"]:
        out.append('<p class="note">Bot 18 has not started. It starts at the first hour that logs its forecast. %s</p>' % bp.esc(c4["note"]))
        out.append(_table(bp, c4))
        out.append("</section>")
        return "\n".join(out)
    start = parse_utc(c4["start_utc"])
    when = ("%s %s UTC" % (bp.day_text(start), start.strftime("%H:%M"))) if start else "an unknown time"
    out.append('<p class="note">Bot 18 started late, at %s, so it is compared only with Bot 1, Bot 17 and with just holding oil over the same hours. '
               'It is not part of the race result and is not ranked with Bots 1 to 16. A few weeks of rows cannot show whether it works.</p>'
               % bp.esc(when))
    out.append(_table(bp, c4))
    out.append(_trades(bp, rows))
    out.append("</section>")
    return "\n".join(out)
