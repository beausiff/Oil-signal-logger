"""The "Bot 19: Panel" section of the Oil Bot Race page. Pure: rows in, an HTML string out.

Bot 19 starts late (at its first logged view) and is NOT part of the race result: it is shown beside Bot 1, Bot 17,
Bot 18 and buy and hold over its own hours only. Styling reuses the page's own classes.
"""

from __future__ import annotations

from typing import List

from scripts import leaderboard
from scripts.trade_story import trim
from src.outcomes import parse_utc

HEADING = "Bot 19: Panel (late entry, not part of the race)"
REASON = {"catalyst": "left after the event", "horizon": "view horizon reached", "stop": "stop loss",
          "friday": "Friday close", "judge_reversal": "the panel turned the other way"}
RULE = ("Bot 19 is a two stage desk. Every hour a cheap model screens the situation (the news, the coming events, prediction "
        "market odds, how far oil has already moved) and gives a quick view. Only when it sees a likely event within 24 hours, "
        "a big move in the odds or in the price, a sharp news break, or a decision on an open trade, it calls a panel on a "
        "stronger model, at most six times a day: a bull and a bear each argue the next 24 hours, and a judge decides, "
        "saying what is already priced in. It reads three similar past episodes from a playbook, and its own record. If both "
        "sides are credible and the judge is unsure, it stands aside, and standing aside is its default. It trades paper money "
        "only and never touches the OANDA practice account.")


def _table(bp, c5: dict) -> str:
    started = c5["started"]
    head = ('<tr><th>Bot</th><th>Reads</th><th class="n">Closed trades</th><th class="n">Winners</th>'
            '<th class="n">$100 is now</th><th class="n">Return</th><th>Open position</th></tr>')
    body = []
    for label, bot in (("Bot 19: Panel", c5["bot"]), ("Bot 1 over the same hours", c5["bot1"]),
                       ("Bot 17 over the same hours", c5.get("bot17")), ("Bot 18 over the same hours", c5.get("bot18"))):
        if bot is None:
            continue
        reads = {"panel": "Panel", "anticipation": "Anticipation model", "edge": "Edge model"}.get(bot["key"]) or bp.scorer_cell(bot)
        body.append('<tr><td class="bot">%s</td><td>%s</td><td class="n">%d</td><td class="n">%d</td>%s<td>%s</td></tr>'
                    % (bp.esc(label), reads, bot["trades"], bot["winners"], bp.balance_cells(bot["balance_now"]),
                       bp.esc(bp.open_text(bot))))
    bench = c5.get("benchmark")
    cells = bp.balance_cells(bench.get("balance_now") if (started and bench) else None)
    body.append('<tr class="bench"><td class="bot">Just holding oil</td><td></td><td class="n"></td><td class="n"></td>%s'
                '<td>held the whole time</td></tr>' % cells)
    return '<div class="tablebox"><table>\n<thead>%s</thead>\n<tbody>\n%s\n</tbody></table></div>' % (head, "\n".join(body))


def _trades(bp, rows: List[dict]) -> str:
    race = leaderboard.cohort5_rows(rows)
    by_run = {str(r.get("run_utc", "")).strip(): r for r in race}
    trades, position = leaderboard.run_bot(leaderboard.BOT19, race)
    if not trades and not position.is_open:
        return '<p class="empty">No trades yet.</p>'
    out = ['<h3>Bot 19 trades, the event behind each and what the judge said was already priced</h3>', '<ol class="tl">']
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
        priced = t.get("priced") or "no panel note (the quick screen decided)"
        out.append('<div class="quote"><p class="q">“%s”</p><p class="src">Event it named: %s. %s Already priced, said the judge: %s</p></div>'
                   % (bp.esc(trim(entry.get("reasoning_b19"), 240)), bp.esc(driver),
                      bp.esc(("Expected at %s UTC." % t["catalyst_utc"].replace("T", " ")) if t.get("catalyst_utc") else "No time given."),
                      bp.esc(trim(priced, 200))))
        out.append("</li>")
    if position.is_open:
        out.append('<li><div class="tr"><span class="side %s">%s</span><span>Open since %s at %s</span></div></li>'
                   % (bp.esc(position.side), bp.esc(position.side.upper()), bp.esc(bp.when_text(position.entry_utc or "")),
                      bp.money(position.entry_price, signed=False)))
    out.append("</ol>")
    return "\n".join(out)


def section_html(rows: List[dict]) -> str:
    from scripts import build_page as bp
    c5 = leaderboard.standings(rows, with_luck=False)["cohort5"]
    out = ['<section id="bot19">\n<h2>%s</h2>' % bp.esc(HEADING), '<p class="lede">%s</p>' % bp.esc(RULE)]
    if not c5["started"]:
        out.append('<p class="note">Bot 19 has not started. It starts at the first hour that logs its view. %s</p>' % bp.esc(c5["note"]))
        out.append(_table(bp, c5))
        out.append("</section>")
        return "\n".join(out)
    start = parse_utc(c5["start_utc"])
    when = ("%s %s UTC" % (bp.day_text(start), start.strftime("%H:%M"))) if start else "an unknown time"
    out.append('<p class="note">Bot 19 started late, at %s, so it is compared only with Bot 1, Bot 17, Bot 18 and with just holding oil over the same hours. '
               'It is not part of the race result and is not ranked with Bots 1 to 16. A few weeks of rows cannot show whether it works.</p>'
               % bp.esc(when))
    out.append(_table(bp, c5))
    out.append(_trades(bp, rows))
    out.append("</section>")
    return "\n".join(out)
