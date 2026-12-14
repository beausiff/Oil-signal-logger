# Oil News Signal Logger

A four week **log only** experiment. On each run it reads oil related news, scores
it with Claude, records a buy / sell / hold / flat decision against locked rules,
and logs the Brent price. Everything lands in a Google Sheet.

**There is no real money trading.** Positions are paper rows in a spreadsheet.
They can optionally be mirrored onto an OANDA practice account with fake money (see
[OANDA demo mirror](#oanda-demo-mirror)), off by default. The point is to find out, after four weeks, whether the signals
had any predictive value against what the price actually did.

---

## What it does each run

The job is scheduled hourly, but GitHub only delivers roughly 3 to 4 scheduled
runs a day for this repository, so expect a few rows a day, not 24.

1. Fetches oil news published since the previous run, plus a 10 minute margin
   (at least 90 minutes, at most 12 hours; Google News RSS, free).
2. Cleans and dedupes it against the last 1,000 logged headlines. Caps at 40.
3. Fetches the Brent price. A closed market or a failed call logs a blank and carries on.
4. Loads the last 24 scores and the current paper position.
5. Scores the news with Claude and validates the JSON strictly. One retry, then logs `error`.
6. Applies the locked rules and updates the paper position.
7. Writes to `headlines`, `signals`, and `trades` when a trade closes.
8. Backfills forward price moves onto older rows.
9. Aggregates weekend news into a `weekend_gaps` row.

---

## Setup, step by step

You do not need to be a developer. Work through this in order.

### 1. Create the Google Sheet

1. Go to [sheets.new](https://sheets.new) and name the sheet `Oil Signal Log`.
2. Look at the address bar. The long string between `/d/` and `/edit` is the
   **Sheet ID**. Copy it somewhere. It looks like `1AbC...xYz`.

### 2. Create a Google service account

This is a robot Google account that writes to your sheet.

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a
   new project called `oil-signal-logger`.
2. In the search bar, find **Google Sheets API** and click **Enable**.
3. Search for **Google Drive API** and click **Enable** as well.
4. Go to **APIs and Services → Credentials → Create Credentials → Service account**.
   Name it `oil-logger`. Click through the optional steps and create it.
5. Click the new service account, open the **Keys** tab, then
   **Add Key → Create new key → JSON**. A `.json` file downloads. Keep it safe.
   This file is a password. Never commit it.
6. Open that file in a text editor. Find the `client_email` line. It looks like
   `oil-logger@oil-signal-logger.iam.gserviceaccount.com`.

### 3. Share the sheet with the robot

Open your Google Sheet, click **Share**, paste the `client_email` from the last
step, set it to **Editor**, and send. Without this the robot cannot write.

### 4. Get the API keys

- **Anthropic:** [console.anthropic.com](https://console.anthropic.com) → API Keys → Create Key.
- **OilPriceAPI:** [oilpriceapi.com](https://www.oilpriceapi.com) → sign up → copy your key.
- **GNews (optional second news source):** [gnews.io](https://gnews.io) → free key.

### 5. Add the secrets to GitHub

In this repository: **Settings → Secrets and variables → Actions → New repository secret**.
Add each of these:

| Secret | Value |
| --- | --- |
| `ANTHROPIC` | your Anthropic key |
| `OILTRACKER` | your OilPriceAPI key |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | the **entire contents** of the JSON file from step 2, pasted in whole |
| `SHEET_ID` | the Sheet ID from step 1 |
| `ANTHROPIC_WORKSPACE_ID` | only if the Anthropic key is organisation scoped, see below |
| `GNEWS_API_KEY` | optional, leave out if you skipped it |

**Workspace scoping.** An Anthropic key created at organisation level must name
a workspace on every request, and the API rejects it otherwise. Two ways round
it: create the key inside a workspace in the Console, which needs no extra
secret, or keep the organisation key and add `ANTHROPIC_WORKSPACE_ID`. A
workspace scoped key is preferable because the Console then reports this
experiment's spend on its own line.

The first two secrets are mapped to the `ANTHROPIC_API_KEY` and
`OILPRICE_API_KEY` environment variables in `.github/workflows/hourly.yml`.
The code only ever reads the environment variable names.

Nothing is hardcoded. Nothing is printed to the logs.

### 6. Create the sheet tabs

Go to the **Actions** tab, pick **setup sheet**, and click **Run workflow**.

This creates `signals`, `trades`, `headlines`, `state`, `weekend_gaps` and `context`
with the right headers. It is safe to run again. No terminal needed.

### 7. Switch it on

In the **Actions** tab, pick **hourly** and **Run workflow** with *dry run* ticked.
Read the log: it prints every row it would write and writes nothing. Then run it
again with dry run unticked and check the `signals` tab.

Once a correct row appears, the schedule is already live and needs nothing
further from you.

**About the schedule.** The cron is hourly, at 23 minutes past rather than on
the hour. GitHub delays or drops scheduled runs, and in practice delivers only
about 3 to 4 a day for this repository. Firing every 10 minutes was tried and
made no measurable difference. Each `signals` row stands on its own, and the
outcome columns are filled from the price API when no logged price falls within
20 minutes of the target time. Gaps cost data, not correctness. An external
scheduler is the only real fix, see `scheduler/README.md`.

Because the schedule is unreliable, the forward price columns do **not** depend
on it. Each run fills them from the prices it logged itself where it can, and
looks up anything still missing from the price API in narrow windows around
each outstanding target. A dropped run therefore costs one scored run, not the
outcome data around it.

The windows are narrow on purpose: the range endpoint caps a page at 100 points
and ignores a larger `per_page`, so one wide sweep comes back truncated without
saying so. The log flags any response that arrives at the cap.

The weekend row is anchored the same way. `friday_last_price` and
`friday_last_score` come from the last signals row before the Friday close, not
from whichever run happened to land in the final hour, because that run is
often dropped. Without the anchor, `gap_pct` and `weekend_signal_pnl_pct`
cannot be computed at all.

`sunday_reopen_price` and `monday_12utc_price` are pinned to their timestamps
for the same reason. A column named after a moment should hold the price at
that moment, not the price the first surviving run happened to see, which can
be hours later. Both come from the price API, falling back to the run's own
price only if the API has nothing.

Completion is not tied to the day either. Every run sweeps for weekend rows
whose reopen or Monday noon has passed and are still blank, whatever day it
is. The earlier version required the completing run to land on the Monday
itself, so a weekend whose Monday runs were all dropped would have stayed
incomplete permanently rather than merely late. A run's own price stands in
only when it is within two hours of the target; beyond that the cell waits.

To work on it locally instead:

```bash
pip install -r requirements-dev.txt
python -m pytest -q            # the rule tests
python -m src.main --dry-run   # needs no keys
```

---

## Version 2: the race

From `v2` the news window covers everything published since the previous run
(plus 10 minutes, at least 90 minutes, at most 12 hours), instead of only the
last 90 minutes, so rows are not comparable with `v1.x` on input. Six bots race
on the same logged scores and prices and differ only in their rules:

1. **Bot 1: Original**: the locked rules.
2. **Bot 2: Hold longer**: the locked rules without the reversal exit.
3. **Bot 3: Lower bar**: enters at a score of +/-4 instead of +/-6.
4. **Bot 4: Lower bar + hold longer**: both changes.
5. **Bot 5: Calendar only**: long each week, out by Friday, reads no news.
6. **Bot 6: Opposite**: the locked rules on negated scores, so it shorts where the original buys.

The sheet's `state` and `trades` tabs are bot 1. The others are replays of the
same logged scores (`scripts/leaderboard.py`), so there is no extra live state.
Every bot starts the race with a pretend $100 and stakes the whole balance on each trade (no borrowing), so the balance compounds, and the page and leaderboard rank by what that $100 is now, counting any open position at the last logged price.
The standings live in the `leaderboard` sheet tab, in `backup/leaderboard.json`
(committed weekly), and in the `analysis` workflow's log.

With six bots one will lead by luck. A winner has to repeat in a second period
before it means anything. The `luck p` column shows how often the same bot,
with its scores slid round the clock, matches or beats its real total; it only
appears after 10 closed trades and 60 race rows.

---

## The locked rules

These do not change during the test. If one must change, bump `RULES_VERSION` in
`src/config.py` so the rows stay comparable.

| Rule | Setting |
| --- | --- |
| Market hours | CME crude, `America/Chicago`. Sunday 17:00 open, Friday 16:00 close, daily break 16:00 to 17:00 |
| Enter long | score >= +6 and confidence medium or high, flat |
| Enter short | score <= -6 and confidence medium or high, flat |
| Exit on reversal | long closes at score <= -3, short closes at score >= +3 |
| Trailing stop | 3% from the best price since entry |
| Friday | no new entries after 10:00 Chicago, any open position closed before the 16:00 close, or at the first run after it if that one was dropped |
| Size | one position at a time, 1 unit |
| Rules version | `v2`, stamped on every row. Trading thresholds unchanged from v1 |
| Spread | $0.05 per barrel deducted per round trip |

**The trailing stop is checked once per run, not tick by tick.** A real fill would be
worse, sometimes much worse on a fast move. Read every stop exit in the log as a
best case.

**Weekends stay flat.** eToro offers oil around the clock now, but stop losses do
not trigger at weekends and spreads widen, so the test closes on Friday. Weekend
news is still fetched, scored and logged, and the `weekend_gaps` tab records what
holding through the weekend would have done. That is how we find out whether
staying flat costs us anything.

---

## The sheet

| Tab | What it holds |
| --- | --- |
| `signals` | one row per run (about 3 to 4 a day): price, score, action, and the forward price moves at 1h, 4h, 24h and 72h |
| `trades` | one row per closed paper trade, with P&L in dollars per barrel and percent |
| `headlines` | every headline used, hashed for dedupe. The audit trail |
| `state` | a single row holding the current paper position |
| `weekend_gaps` | one row per weekend: the Friday close, the weekend scores, the Sunday gap, and what holding through would have made |
| `context` | one wide row per run, keyed by `run_utc`: what the market and the run itself looked like at that moment (see [Context logging](#context-logging)) |

`state` carries one column beyond the original spec, `entry_score`, so a closed
trade can report the score it opened on.

---

## Context logging

Every run also records context, so later analysis and new replay bots can see
what the market looked like when a row was written. None of it is used by the
rules. The score, Bot 1's decision and every older column are worked out before
any context is looked at, and the locked rules, the scorer prompt and
`RULES_VERSION` are untouched.

**The fail soft rule.** Every context feed has an 8 second timeout and one try,
all feeds run side by side inside a 30 second total budget, and any error or
timeout leaves blank cells. A feed that failed is named in `context_errors`
with a short reason (never a URL or a key). The context row is written last,
inside its own try and except, so even a bug in this code cannot stop a run or
change a score, an action or an existing column.

**4 new columns at the end of `signals`**, appended and never inserted, so the
first 25 columns keep their positions:

| Column | Meaning |
| --- | --- |
| `context_version` | `c1` on every row written by this code, even when every feed failed |
| `vol20_pct` | sample standard deviation (divides by n minus 1) of the last 20 daily percentage returns of Brent, in percent. `2.31` means 2.31 percent a day. Blank if unavailable |
| `ma200` | mean of the last 200 daily Brent prices, where the newest point is this run's live price. Blank if there are fewer than 200 points or no live price |
| `event_flags` | `;` separated tokens, empty when none. `eia_window`: the run is between 4 hours before and 2 hours after Wednesday 10:30 New York time (daylight saving is handled). `opec_day`: the run's UTC date is a listed OPEC+ meeting date or the day before it |

**Daily prices.** The daily series comes from the FRED series `DCOILBRENTEU`
(no key needed), about 420 days back. FRED runs about 5 days late, so the
series is extended with the bot's own log: for each later weekday, the last
`brent_price` logged that day, then the live price as the final point. If FRED
fails, the committed file `backtest/brent_daily.csv` is used instead. The
`context` row records which one (`daily_source`) and the last daily date used
(`daily_last_date`).

**The `context` tab.** One row per run, in this order:

* Run: `run_utc`, `context_version`, `github_run_id`, `github_run_attempt`,
  `trigger`, `git_sha`, `rules_version`, `model_id`, `prompt_hash` (first 12
  characters of the SHA 256 of the scorer prompt), `llm_input_tokens`,
  `llm_output_tokens`, `llm_latency_ms`, `llm_stop_reason`, `llm_attempts`,
  `price_fetch_ms`, `price_age_min`, `run_duration_ms`.
* News: `news_window_min`, `news_fetched`, `news_outside_window`,
  `news_duplicates_dropped`, `news_over_cap_dropped`, `news_new_sent`,
  `news_distinct_sources`, `news_newest_age_min`, `news_oldest_age_min`,
  `news_feed_errors`.
* Price path before the run: `prior_move_1h_pct`, `prior_move_4h_pct`,
  `prior_move_24h_pct`, `prior_move_72h_pct` (change from the nearest earlier
  logged row, blank if none is close enough), `hours_since_prev_run`,
  `prev_score`, `runs_last_24h`.
* Daily: `daily_source`, `daily_last_date`, `daily_points`,
  `daily_log_days_added`, `ma50`, `ma200`, `vol20_pct`, `vol60_pct`,
  `dist_ma200_pct`, `mom_21d_pct`, `mom_63d_pct`, `mom_252d_pct`, `range20_pos`
  (0 is the 20 day low, 1 the 20 day high).
* Cross market from FRED, each with its own as of date: `wti_price`,
  `brent_wti_spread` (on the newest date both series share), `ovx` (oil
  volatility index), `usd_broad` (broad dollar index).
* Events: `event_flags`, `hours_to_next_eia`, `days_to_next_opec`. OPEC+ dates
  live in `data/opec_meetings.csv` (`date,note`). Add a row when a meeting is
  announced. A missing or empty file just means no `opec_day` flags. The one
  entry so far is unverified.
* Weekly fundamentals: `eia_crude_stocks_kbbl`, `eia_crude_stocks_chg_kbbl`,
  `eia_crude_stocks_period` (US commercial crude stocks from the EIA API),
  `cftc_mm_net`, `cftc_mm_net_chg`, `cftc_open_interest`, `cftc_report_date`
  (managed money net position in NYMEX WTI from the CFTC Commitments of
  Traders). Both use the optional `EIA_API_KEY` secret or, for EIA, the public
  `DEMO_KEY` when it is unset.
* `context_errors`: feeds that failed, as `name:reason` separated by `;`.

The tab is created, and any new header cells are added, by each run, and also
by the `setup sheet` workflow. The weekly backup exports it to `backup/context.csv`.

**Checking the feeds.** The EIA and CFTC parsing was written from their
documentation and is tested only against made up sample payloads, because those
two sites are not reachable from every machine. Run the `context_check`
workflow (Actions tab, Run workflow). It fetches every feed once on a GitHub
runner, prints OK or FAILED for each with the parsed value, and writes nothing
to the sheet. `python -m src.main --dry-run` prints the full context row and
writes nothing.

---

## Reading the results

After four weeks, the question is simple: did a high score precede a rise?

In `signals`, compare `score` against `move_24h_pct` and `move_72h_pct`. Split the
rows by `confidence`. If `high` confidence scores above +6 do not beat the base
rate, the signal is noise and the experiment has done its job for the price of a
few dollars of tokens.

`trades` gives the headline number, but it is a small sample. `signals` is the
real dataset because it scores every run, traded or not.

---

## Cost

One Claude call per run, roughly 1,500 tokens in and 100 out. Well under a dollar
a day. Actual tokens and estimated cost are written into the `notes` column of
every row.

## Out of scope

No broker connection. No eToro. No real orders. No rule changes mid test.


---

## OANDA demo mirror

Optional. Copies each paper trade onto an OANDA **practice** account (fake
money, real prices) so you can see real fills. There is no live mode in the
code: the practice server address is fixed, and a live token does not work on it.

How it behaves:

* Opens only on the run where the paper rules enter. A missed entry is not chased.
* Closes whatever is open on the market whenever the paper position is flat or flips.
* Reads OANDA's open trades first every run, so a rerun never doubles up and a
  failed close is retried next run.
* Puts a stop at OANDA 5% from entry (`BROKER_STOP_PCT`), a backstop for the hours
  between runs. The paper 3% trailing stop normally exits first.
* Units per trade are capped at `BROKER_MAX_UNITS`.
* Any OANDA error is written to the `notes` column. It never fails the run.
* OANDA Brent follows ICE, which halts 23:00 to 01:00 London time (23:00 to 01:00 UTC
  in winter, 22:00 to 00:00 UTC in British summer time), not the CME calendar the
  paper rules use. In that window the hourly run sends nothing, notes
  `oanda_demo=deferred_halt`, and dispatches `broker_retry.yml`, which waits for the
  reopen plus a minute, reads the `state` tab and makes OANDA match it (opening only
  if the entry is under 90 minutes old). A `MARKET_HALTED` rejection outside the
  known window dispatches the same retry after 10 minutes. The window comes from the
  2026-12-08 rejection and ICE's hours, not from OANDA's API.

Setup:

1. Open a free **demo** account at oanda.com. In the OANDA hub, go to
   hub.oanda.com/tpa/personal_token and click **Generate** to get a personal
   access token. Note the account ID on the hub dashboard (like `101-004-…-001`).
2. In GitHub: **Settings → Secrets and variables → Actions → Secrets**, add
   `OANDA_API_TOKEN` and `OANDA_ACCOUNT_ID`.
3. Run the **oanda_check** workflow from the Actions tab. It logs in and lists
   Brent markets. It places no orders.
4. Optional, under **Variables**: `OANDA_INSTRUMENT` (default `BCO_USD`, Brent)
   and `OANDA_UNITS` (units per trade, barrels for Brent, default `1`).
5. Add the variable `BROKER_MODE` = `demo`. That switches it on.

To switch it off, delete `BROKER_MODE` or set it to `off`.

---

## Feed B: the same six bots on NewsAPI.ai

A second, fully isolated feed runs the six bot rules on NewsAPI.ai (Event
Registry) headlines instead of Google News RSS, so the two feeds can be compared
pair by pair (Bot 1 vs Bot 1B ... Bot 6 vs Bot 6B). Paper only, no broker.

- Workflow `feed_b` starts after every `hourly` run (`workflow_run`), has its own
  concurrency group `oil-feed-b` and always exits 0, so it cannot break or delay
  the hourly run. `workflow_dispatch` modes: `run`, and `probe_filter` (one off).
- It reads the latest v2 row of `signals`, rebuilds the same news window from
  NewsAPI.ai (at most 2 requests a run, 1,500 for its whole life, counted in the
  sheet tab `feed_b_state` before each request), scores it with the same prompt
  and writes the same row shape to `signals_b` and `headlines_b`. Prices and times
  are copied from the main row. A failed fetch writes a blank score row.
- `leaderboard_b` holds the six B bots and the paired comparison over the hours
  both feeds logged. `backup/leaderboard_b.json` is written by the weekly backup.
- Code: `src/news_b.py`, `src/feed_b.py`, `scripts/leaderboard_b.py`,
  `scripts/feed_b_probe.py`, `scripts/feed_b_page.py`. Secret: `NEWSAPI_AI_KEY`
  (sent in the request body, never printed or stored).


---

## Contract rolls (a data fix on top of the logged prices)

The price feed is a continuous "front month" Brent price. On the last business day of each
month the front ICE contract expires (19:30 London) and the feed moves to the next month,
which can trade several dollars away. That jump is not a market move: a trader who rolled
the position would have neither made nor lost it. On 2026-11-30 it was $4.82 and stopped
out Bots 3 and 4 on 96.26 -> 90.80. `backtest/roll_fault_report.txt` has the evidence and what
is not proven; `backtest/roll_restated_standings.txt` has every standing before and after.

* `src/rolls.py`: the calendar, the detection rule (a step of at least 2.5 percent in the
  expiry window AND a flip flop, the expired contract re-served at its old price and the new
  level returning; a step alone is never a roll) and the adjustment. No bot rule, bar, stop or
  cost changed.
* `data/contract_rolls.csv`: the audit trail. One row per roll with `applied` yes or no,
  the old and new price, the gap, how it was determined. Rebuild with `python -m scripts.roll_table`.
  Suspected rolls without a flip flop are listed with `applied=no` and never used.
* Raw prices in the sheet stay as logged. `scripts.leaderboard.race_rows` is the one place
  that applies the layer, so the standings, feed B pairs, `bot_trades`, buy and hold and the race
  page all read through it. A position open at a roll has its entry and best price moved down by
  the gap; a re-served price of the expired contract is moved onto the new contract.
* Live (`src/main.py`, `src/feed_b.py`): outside the days around an expiry nothing changes. Inside,
  a step is not acted on for one run, and a confirmed roll moves the open position once (the
  `roll_applied` column on the `state` tab and `feed_b_state` stops it happening twice).
  Failing soft means the price is used as logged.
* The hourly backup also rewrites `backup/leaderboard.json`, `backup/bot_trades.json` and
  `backup/leaderboard_b.json` from the CSVs it just exported (`scripts/refresh_json.py`). They
  were weekly before.

---

## Scorer B (a second prompt, NOT feed B)

Two different things carry a "B":

* **Feed B** is a different news SOURCE (NewsAPI.ai instead of Google News RSS) with its own
  tabs (`signals_b`, `headlines_b`) and twin bots 1B to 6B. See above. It is unchanged by scorer B.
* **Scorer B** is a different PROMPT on the same headlines. It adds four columns at the end of the
  `signals` tab: `score_b2`, `confidence_b2`, `reasoning_b2`, `scorer_b2_version`.

Why: scorer A (`prompts/scorer_system.md`, never edited) marks a story "already priced in" and
scores repeats 0, so a crisis that keeps building scored low and the news bots almost never reached
their +6 bar while oil rose. Scorer B (`prompts/scorer_system_b.md`) keeps the model, effort, scale
and output schema but scores the cumulative state of a building story and its direction, counts one
incident once however many outlets run it, and is written to be symmetric (a building glut or
de-escalation scores as far down as a building crisis scores up).

* Live: one extra call a run on the same headlines and context, about 1 cent an hour, fail soft
  (a failed call leaves the four columns blank, which the bots read as no signal; with no news the
  last scorer B score is carried like scorer A's). Switch: `SCORER_B_ENABLED` in `src/config.py`.
* The owner's decision, 2026-12-02, in the middle of the race: from the first row that has a scorer B
  score (recorded in `data/scorer_b_switch.txt`) the bots that had not traded read scorer B. Bots
  1, 2, 6 and 7 to 15. Bots 3, 4, 5, 16 and the "Bot 1 over the same window" reference stay on
  scorer A (the reference is the control). Their rules, bars, stops and costs are not touched; Bot 6
  and Bot 10 negate whatever they read. The leaderboard, its tab, the json and the race page say
  which scorer each bot reads (`scripts/leaderboard.py`, `SCORER_B_BOTS`).
* The feed B twins and the feed B pairs stay on scorer A.
* Sanity check on the banked month: `backtest/scorer_b_30d_report.txt` (workflow `backtest_scorer_b`,
  one off queue, at most 750 model calls).


## Bot 17: Anticipation (cohort 3, paper only, starts late)

Bot 17 tries to get AHEAD of the price. The other bots read the news and react; Bot 17 keeps a log of
what is coming (a vote, an election or a leadership change, a deadline, an OPEC+ meeting, talks, a
carrier group on its way), reads the last week of the story and where the US carriers are, and forecasts
Brent over the next 24 hours, naming the event that drives the forecast.

* **Event log** (`src/events.py`, tab `bot17_events`, rewritten each run, backed up to `backup/`). Each
  run a model call (`prompts/anticipation_extract_system.md`) reads the new headlines into structured
  items: event, window, likely direction for Brent, probability, the exact source headline, first seen
  time. Items whose source headline is not among the headlines it was given are dropped; repeats are
  merged; events that are over expire. Static calendar (`data/recurring_events.csv`, `data/opec_meetings.csv`):
  the weekly EIA report (Wednesday 10:30 New York), the API estimate and the CFTC report are added at read
  time, not stored.
* **Seven day trend** (`src/trend.py`): price change over 24h, 3d and 7d, mean news score by UTC day and
  each day's lead headline, from rows already logged. No model call.
* **Carrier positions** (`src/military.py`, tab `bot17_military`): the weekly USNI News Fleet and Marine
  Tracker. The tracker pages sit behind a Cloudflare check that refuses GitHub Actions (HTTP 403), but
  news.usni.org's WordPress JSON API serves the same post text, one request, and is parsed into carriers
  by region (CENTCOM, Mediterranean, Indian Ocean, elsewhere), with what changed since the previous
  week. Fetched at most every 6 hours. If it fails the prompt says so and Bot 17 has only the carrier and
  deployment items its event extraction reads from headlines.
* **Forecast** (`prompts/anticipation_system.md`): the same -10 to +10 scale, as an expected 24 hour move,
  plus `horizon_b17`, `driver_event_b17` and `expected_timing_b17`. Written to be symmetric, to position
  before a scheduled catalyst, and to fade a move that is already priced. Same model and effort as the other
  scorers; max tokens 3000 instead of 2000.
* **Columns** (appended at the END of `signals`): `score_b17`, `confidence_b17`, `direction_b17`,
  `horizon_b17`, `driver_event_b17`, `expected_timing_b17`, `reasoning_b17`, `scorer_b17_version`,
  `b17_notes` (counts, tokens and cost of the two calls, where the carrier data came from).
* **Cost and failure**: two calls a run, about 2 to 3 cents an hour (the first live rows cost $0.0199 and $0.0185; the log grows, and the backtest, which showed the model every open event, cost 4.6 cents an hour once the log was full, so live shows only the nearest 10 events in the next 72 hours and 20 open events to the extraction call, `BOT17_NEAR_EVENTS_MAX` and `BOT17_OPEN_EVENTS_FOR_EXTRACTION`). Strictly fail soft (`anticipation.live_fields`
  never raises): any failure leaves the columns blank, which means Bot 17 sees no signal that hour, and
  the hourly run, Bot 1, the other bots and the OANDA mirror are untouched. Whole step budget
  `BOT17_BUDGET_SECONDS`; off switch `BOT17_ENABLED` in `src/config.py`.
* **Rules** (`scripts/bot17.py`): enter at |score| of the bar with medium or high confidence; leave 2 hours
  after the catalyst time the forecast names, or at its horizon (24h default, 72h cap); the 3% trailing stop
  and Friday close; no reversal exit; costs through `rules.trade_pnl`, roll layer on. The bar (2) was chosen on
  the first half of the banked month only.
* **Not part of the race.** Cohort 3 starts at its first logged forecast. It is shown on the leaderboard,
  its json, its tab and the race page, labelled as starting late, and compared only with "Bot 1 over the same
  window" (Bot 1 as it trades, on scorer B) and buy and hold over those same hours. It is not in
  `BOTS`, `NEW_BOTS` or `ALL_BOTS`, never ranks against Bots 1 to 16, and has no luck p.
* **Backtest** on the banked month: `backtest/bot17_30d_report.txt` (workflow `backtest_bot17`, one off queue
  `oil-pilot`, at most 2,200 model calls and USD 24, 200 USNI requests, zero new NewsAPI.ai requests).
  It stopped at the USD 24 spend cap after 505 of 712 hours (2 to 23 Nov). One month is far too little to prove anything either way.


## Bot 18: Edge (cohort 4, paper only, starts late)

Bot 18 is Bot 17 (Anticipation) with more to read and a harder rule about moves that have already happened. It is not
part of the race (not in `BOTS`, `NEW_BOTS`, `ALL_BOTS` or `SCORER_B_BOTS`), never ranks against Bots 1 to 16, and is never mirrored to OANDA.

* **Prediction market odds** (`src/edge18.py`, data `data/edge/`): per oil theme (Iran war ending and ceasefires, Hormuz reopening, strikes on
  Iran, Israeli leadership, the Iranian regime, war powers, OPEC) the average level and the 4h and 24h change in percentage points, plus the few
  markets that moved most. Only values logged by the run time count. The prompt treats a shift in odds that Brent has not followed as a lead.
* **Contrarian, in two places.** In the prompt: the surprise measure (`src/signals/surprise.py`, room to run against already priced) and the price
  path. In the trading rules (`scripts/bot18.py`): no entry in the direction of a move already made when the prior 24 hour move in that direction
  is at least a threshold, and optionally the opposite side is entered (fade). The threshold, the bar, the confidence filter and whether to fade
  were chosen on the first half of the banked month only (2 to 16 Nov), by `bot18.select()`, a rule committed before the second half was computed.
* **Also in the prompt**: OVX level and change, the point in time self grading record (`src.signals.selfgrade.prompt_block`), and a short context
  block (aircraft, airspace, shipping counts, fast feeds) only when fresh. Those have no November history and are not tested.
* **Stricter events** (`prompts/edge_extract_system.md`, its own tab `bot18_events`): only a concrete dated or scheduled catalyst; a generic
  "Iran warns" is not an event, and undated items or windows over 72 hours are dropped in code. Bot 17's prompts and behaviour are unchanged.
* **Columns** (appended at the END of `signals`): `score_b18`, `confidence_b18`, `direction_b18`, `horizon_b18`, `driver_event_b18`,
  `expected_timing_b18`, `reasoning_b18`, `scorer_b18_version`, `b18_notes`. `signals_b` stays pinned to the first 25 columns plus `feed`.
* **Cost and failure**: two calls an hour, same model and effort as the other scorers, a target under 3 cents an hour. Strictly fail soft
  (`edge18.live_fields` never raises): any failure leaves the columns blank, which means no signal that hour, and nothing else changes.
  Off switch `BOT18_ENABLED` in `src/config.py`.
* **Backtest** on the banked month: `backtest/bot18_30d_report.txt` (workflow `backtest_bot18`, one off queue `oil-pilot`, at most 2,000 model calls and
  USD 40, zero NewsAPI.ai requests). One month cannot prove an edge.


## Bot 19: Panel (cohort 5, paper only, starts late)

Bot 19 is a two stage desk built on the owner's observation that the news scorers read the news after traders have acted, so a strong
reading often marks a top or a bottom (Bot 6 "Opposite" leads the race). It is not part of the race (not in `BOTS`, `NEW_BOTS`, `ALL_BOTS` or
`SCORER_B_BOTS`), never ranks against Bots 1 to 16, and is never mirrored to OANDA.

* **Tier 1, every hour** (`src/panel19.py`, `prompts/panel_tier1_system.md`): the same model and effort as the existing scorers
  (`claude-sonnet-5`, effort low) reads the Bot 17 style inputs (new headlines, Bot 17's event log read only from its `bot17_events` tab, a seven day
  trend, carrier positions, the price path) and the Bot 18 leading indicators (prediction market odds and their moves, OVX, the room to run measure,
  the self grading record, fresh fast feed items), plus its open paper position and its own last views. It gives a quick view and an escalate flag
  with a reason (a likely catalyst within 24 hours, a big move in the odds or in Brent, a sharp news break, or an open position that needs a
  decision) and an urgency from 1 to 5. Most hours do not escalate.
* **Tier 2, only on escalation** (`prompts/panel_debater_system.md`, `prompts/panel_judge_system.md`): `claude-opus-5-5` (the strongest suitable model;
  no Fable model). A Bull and a Bear (the same debater prompt, the side named at the end of the message, effort low, run side by side) each argue the
  next 24 hours citing the dossier; a Judge (effort medium) reads both, three precedent episodes, the scorers' track record and the desk's own graded
  calls, and decides score, confidence, horizon, driver event and what is already priced. If both sides are credible and the judge's confidence is low
  the trading rule stands aside (score 0). Static system prompts carry a cache breakpoint. At most 6 panels a UTC day and USD 1.50 a day of tier 2; over
  either, tier 1 decides alone and says so in `b19_notes`. Each call has its own timeout and the whole step has a 150 second budget; Bot 19 is skipped
  when the hourly run is already 5 minutes old.
* **Playbook** (`data/playbook.md`, `src/playbook.py`): past oil market episodes with what Brent did over 1 to 5 days and the lesson (Abqaiq 2019, the 2019 tanker
  attacks, Soleimani 2020, the 2022 invasion, OPEC+ cuts, April and October 2024, June 2025, war powers votes and others; sizes are approximate and marked so)
  plus episodes from the bot's own log (`python -m scripts.playbook_build --write`: runs of strong calls with the roll adjusted move that followed, such as the
  7 December top and the 11 December bottom). The judge gets the 3 best matches by keyword (no model call); an own log episode is only shown once its 72 hour outcome
  was complete. Refresh the generated block with the script now and then.
* **Own record** (`panel19.own_record`): the desk's last 10 graded calls (24 hours later), hits, typical error and up to three lessons computed from them (never
  written by hand), point in time.
* **Trading rules** (`scripts/bot19.py`): enter at |view| >= bar with medium or high confidence; leave at the catalyst time plus N hours or the view's horizon (never
  beyond 72 hours); a judge reversal, the 3% trailing stop and the Friday close; costs through `rules.trade_pnl`; the contract roll layer. The bar, N, the escalation urgency
  floor and the stand aside rule were chosen on the first half of the banked month only (2 to 16 Nov) by `bot19.select()`, a rule committed before the second half was computed.
* **Columns** (appended at the END of `signals`, after the `_b18` columns): `score_b19`, `confidence_b19`, `direction_b19`, `horizon_b19`, `driver_event_b19`,
  `expected_timing_b19`, `reasoning_b19`, `scorer_b19_version`, `b19_notes`, `tier_b19` (1 or 2), `escalate_reason_b19`, `urgency_b19`, `tier1_score_b19`,
  `tier1_conf_b19`, `priced_b19` (the judge's "already priced"), `cost_b19` (USD for the hour), `credible_b19` (the judge's call on both sides, `B1R1` = bull and bear both credible; letters so a sheet cannot turn it into a number).
* **Failure**: strictly fail soft (`panel19.live_fields` never raises): any failure leaves the columns blank, which means no view that hour, and nothing else changes.
  Off switch `BOT19_ENABLED` in `src/config.py`.
* **Backtest** on the banked month: `backtest/bot19_30d_report.txt` (workflow `backtest_bot19`, the one off queue `oil-pilot`, at most 2,500 model calls and USD 40,
  zero NewsAPI.ai requests). One month cannot prove an edge.
