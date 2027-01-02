"""All tunable values for the experiment live here.

Nothing in this file may change during the 4 week test. If a value must
change, bump RULES_VERSION so the logged rows stay comparable.
"""

# v1.1: the Friday close and the weekend snapshot no longer depend on a run
# landing inside one specific hour, because GitHub's scheduler drops runs. The
# thresholds are untouched. No trade had been taken under v1.
#
# v2: the news window widens to everything published since the previous run
# (it used to be the last 90 minutes, which missed most of the news when runs
# land hours apart), and the multi bot race starts (scripts/leaderboard.py).
# Trading thresholds are unchanged. Rows are not comparable with v1.x on input.
RULES_VERSION = "v2"

# ---------------------------------------------------------------- model ----
ANTHROPIC_MODEL = "claude-sonnet-5"
# Sonnet 5 runs adaptive thinking and rejects `temperature`, so the budget has
# to cover reasoning tokens as well as the JSON. `effort` is the cost dial.
ANTHROPIC_MAX_TOKENS = 2000
ANTHROPIC_EFFORT = "low"
# USD per million tokens, used only to write an estimated cost into `notes`.
COST_PER_MTOK_INPUT = 2.00
COST_PER_MTOK_OUTPUT = 10.00

# Scorer B (src/scorer.py): one extra scoring call a run with a second prompt, logged in
# the score_b2 columns and read by some bots (scripts/leaderboard.py). Switched on
# 2026-12-02 after the sanity check on the banked month (backtest/scorer_b_30d_report.txt).
# Costs about 1 cent an hour. Turning it off leaves the columns blank, which is no signal.
SCORER_B_ENABLED = True

# ----------------------------------------------------------------- news ----
# The window for a run is the time since the previous run plus a margin,
# clamped to [NEWS_LOOKBACK_MINUTES, NEWS_LOOKBACK_MAX_MINUTES]; with no
# previous run it is NEWS_LOOKBACK_MINUTES.
NEWS_LOOKBACK_MINUTES = 90
NEWS_LOOKBACK_MAX_MINUTES = 720
NEWS_WINDOW_MARGIN_MINUTES = 10
MAX_HEADLINES_PER_RUN = 40
DEDUPE_LOOKBACK_ROWS = 1000

SEARCH_TERMS = [
    "oil",
    "Brent",
    "crude",
    "OPEC",
    "Iran",
    "Hormuz",
    "Saudi",
    "Aramco",
    "tanker",
    "pipeline",
    "ceasefire",
    "sanctions",
    "Red Sea",
]

GOOGLE_NEWS_RSS = "https://news.google.com/rss/search"
GOOGLE_NEWS_PARAMS = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
GNEWS_ENDPOINT = "https://gnews.io/api/v4/search"

# ---------------------------------------------------------------- price ----
OILPRICE_BASE_URL = "https://api.oilpriceapi.com/v1"
OILPRICE_LATEST_PATH = "/prices/latest"
OILPRICE_RANGE_PATH = "/prices"
# Observed: the range endpoint caps a page at 100 points and ignores a larger
# per_page. A wide window therefore comes back silently truncated, so we ask in
# narrow windows around each target instead of one sweep.
OILPRICE_RANGE_PER_PAGE = 100
OILPRICE_RANGE_PAGE_CAP = 100
BRENT_CODE = "BRENT_CRUDE_USD"
HTTP_TIMEOUT_SECONDS = 20

# --------------------------------------------------------- market hours ----
# CME crude: Sunday 17:00 open, Friday 16:00 close, daily break 16:00 to 17:00.
MARKET_TZ = "America/Chicago"
SUNDAY_OPEN_HOUR = 17
FRIDAY_CLOSE_HOUR = 16
DAILY_BREAK_START_HOUR = 16
DAILY_BREAK_END_HOUR = 17

# Full closure holidays for crude, by trade date. No bot opens a trade from the
# daily break start on the day before until the end of the date (Chicago time,
# rules.is_holiday_closed). Exits are not affected. Early closes are not listed.
# NEEDS A YEARLY TOP UP: nothing after 2028-12-25 is covered.
MARKET_HOLIDAYS = (
    "2026-01-01",
    "2026-12-25",
    "2027-01-01",
    "2027-03-26",  # Good Friday
    "2027-12-25",
    "2028-01-01",
    "2028-04-14",  # Good Friday
    "2028-12-25",
)

# The Friday close is meant to be made by a run inside the 15:00 hour. GitHub
# delivers only a few runs a day, so that run is often missing; the first run
# after the 16:00 close then closes the position late (see rules.decide).
FRIDAY_NO_NEW_ENTRY_HOUR = 10
FRIDAY_FORCED_CLOSE_HOUR = 15

# --------------------------------------------------------- trading rules ----
ENTRY_LONG_SCORE = 6
ENTRY_SHORT_SCORE = -6
EXIT_LONG_SCORE = -3
EXIT_SHORT_SCORE = 3
ENTRY_CONFIDENCES = ("medium", "high")
TRAILING_STOP_PCT = 3.0
SPREAD_USD_PER_BBL = 0.05

# Race costs (rules.trade_pnl, used by the replayed bots and the race page,
# not by the live paper position above). A leg filled in thin hours pays
# NIGHT_SPREAD_MULT times its half of the spread. Every rollover a position
# is held through costs FINANCING_PCT_PER_NIGHT of the entry price, a Friday
# rollover counts 3 for the weekend. Rough CFD broker figures, both sides pay.
NIGHT_HOURS_UTC = (21, 7)          # from 21:00 to 07:00 UTC
NIGHT_SPREAD_MULT = 2.0
ROLLOVER_HOUR_UTC = 21             # about 17:00 New York
FINANCING_PCT_PER_NIGHT = 0.02
POSITION_SIZE_UNITS = 1

# --------------------------------------------------------------- broker ----
# Optional mirror of the paper position onto an OANDA practice account (src/broker.py).
# Off unless BROKER_MODE=demo. None of this changes the paper rules above.
#
# The stop held at OANDA is a backstop for the hours between runs, not a rule.
# It is wider than the 3% trailing stop so the paper rules normally exit first
# and the demo account tracks the paper trades.
BROKER_STOP_PCT = 5.0
# Hard ceiling on OANDA_UNITS, the units per trade (barrels for BCO_USD).
# 100 barrels is roughly $100 per $1 move in Brent.
BROKER_MAX_UNITS = 100

# ------------------------------------------------------------- outcomes ----
CONTEXT_SIGNAL_ROWS = 24
OUTCOME_HORIZONS_HOURS = {"1h": 1, "4h": 4, "24h": 24, "72h": 72}
OUTCOME_MATCH_WINDOW_MINUTES = 20

# Forward prices are looked up from the price API rather than inferred from
# whichever runs happened to fire. GitHub's scheduler drops runs, so relying on
# our own logged prices leaves holes in exactly the columns the experiment is
# built to measure. At most ONE range call per run, covering every pending
# horizon at once.
OUTCOME_USE_PRICE_API = True
OUTCOME_API_MAX_RANGE_DAYS = 8
# Windows are merged where they overlap, so a steady hour needs one or two
# calls. The cap bounds a catch up after a long outage; the rest waits for the next run.
OUTCOME_API_CALLS_PER_RUN = 6

# ------------------------------------------------------------ scheduling ----
# The job is scheduled hourly, but GitHub delivers only about 3 to 4 scheduled
# runs a day for this repository. Asking every 10 minutes was tried and made no
# measurable difference, so the cron is hourly again. This guard stays because
# it is harmless and an external scheduler needs it: a run that lands less
# than this many minutes after the previous one is skipped before any news,
# price or model call. 55 rather than 60 so a run at :03 does not block the
# one at :58.
MIN_MINUTES_BETWEEN_RUNS = 55

# --------------------------------------------------------------- alerts ----
# The job used to exit 0 while logging nothing, so a dead API key looked like a
# healthy run for 19 days. After this many consecutive scoring failures the run
# exits non zero, which is what makes GitHub send its own failure email.
ALERT_AFTER_CONSECUTIVE_ERRORS = 3
# The price feed fails soft to a blank cell, exactly as scoring used to, so it
# can die as quietly as the Anthropic key did. A few blanks are normal (the
# vendor rate limits); a long run of them is a dead key or a dead account.
ALERT_AFTER_CONSECUTIVE_BLANK_PRICES = 6

# -------------------------------------------------------------- weekend ----
MONDAY_COMPLETION_HOUR_UTC = 12
# How close a run must be to a weekend target before its own price may stand in
# for the API's. Beyond this the cell stays blank and waits: a price recorded
# hours from the moment its column is named after is worse than no price.
WEEKEND_FALLBACK_WINDOW_MINUTES = 120
# A weekend price still missing this long after its target is given up on,
# so it stops costing a price API call on every run. It is left blank.
WEEKEND_GIVE_UP_DAYS = 7

# Which scorer the live position (Bot 1, mirrored to the OANDA demo) trades on.
# "B" since 2026-12-07 so the demo follows Bot 1 exactly as the leaderboard scores it.
LIVE_DECISION_SCORER = "B"

# ---------------------------------------------------------------- bot 17 ----
# Bot 17 "Anticipation" (src/anticipation.py): a paper only bot that tries to get ahead of the
# price. Each run it may make two extra model calls (one reads the headlines into a log of
# coming events, one forecasts the next 24 hours from that log, a multi day trend and the US
# carrier positions). Strictly fail soft: any failure leaves its columns blank, which means
# Bot 17 sees no signal that hour. It never reads or changes scorer A, scorer B, Bot 1's
# decision or the OANDA mirror, and it is never mirrored to OANDA.
BOT17_ENABLED = True
# Same model and effort as the other scorers. The output cap is higher because the event
# extraction can list several events and the low effort thinking tokens count against it.
BOT17_MAX_TOKENS = 3000
BOT17_CLIENT_TIMEOUT_SECONDS = 30.0
# The whole Bot 17 step is skipped after this long, so it cannot slow the hourly run.
BOT17_BUDGET_SECONDS = 110
# How much of the event log the two prompts show. The full month backtest (backtest/bot17_30d_report.txt)
# ran with no cap on the next 72 hours list and 50 open events in the extraction call, and cost about
# 4.6 cents an hour once the log had filled, above the 3 cent target. Live shows the nearest few only.
BOT17_NEAR_EVENTS_MAX = 10
BOT17_OPEN_EVENTS_FOR_EXTRACTION = 20
# An open event nobody has mentioned for this many hours is expired, whatever its window says (a model
# reading "lasting 24 months" would otherwise keep it in the prompt for two years). 0 switches it off. The
# backtest ran with it off (scripts/backtest_bot17.py sets it to 0 while replaying, so its report stays as run).
BOT17_STALE_HOURS = 72

# ---------------------------------------------------------------- bot 18 ----
# Bot 18 "Edge" (src/edge18.py): paper only, cohort 4 (late entry, not part of the race). Bot 17's
# anticipation plus prediction market odds, a contrarian / already priced rule, OVX, the self grading
# track record and a stricter event extraction (its own prompts, its own event tab bot18_events).
# Strictly fail soft: any failure leaves its _b18 columns blank. It never reads or changes scorer A,
# scorer B, Bot 1's decision, Bot 17, or the OANDA mirror, and it is never mirrored to OANDA.
BOT18_ENABLED = True
BOT18_MAX_TOKENS = 3000
BOT18_BUDGET_SECONDS = 100
# Lean prompts (cost target under 3 cents an hour): the nearest events only, compact blocks.
BOT18_NEAR_EVENTS_MAX = 10
BOT18_LATER_EVENTS_MAX = 4
BOT18_OPEN_EVENTS_FOR_EXTRACTION = 10
BOT18_MAX_HEADLINES = 40
BOT18_STALE_HOURS = 72
# Strict extraction: a concrete dated catalyst only. An item needs a window that starts and ends,
# at most this many hours long (a week long "ultimatum" window is a vague threat, not an event).
BOT18_MAX_WINDOW_HOURS = 72

# ---------------------------------------------------------------- bot 19 ----
# Bot 19 "Panel" (src/panel19.py): paper only, cohort 5 (late entry, not part of the race). Tier 1 is a cheap
# screen every hour (the same model and effort as the other scorers) that gives a quick view and decides whether
# to escalate. Tier 2, only on escalation, is a panel on the strongest suitable model: a Bull and a Bear argue the
# next 24 hours and a Judge decides, with three precedent episodes from data/playbook.md and the desk's own graded
# calls. Strictly fail soft: any failure leaves its _b19 columns blank. It never reads or changes scorer A, scorer B,
# Bot 1's decision, Bots 17 or 18, or the OANDA mirror, and it is never mirrored to OANDA.
BOT19_ENABLED = True
BOT19_TIER2_MODEL = "claude-opus-5-5"
BOT19_DEBATER_EFFORT = "low"
BOT19_JUDGE_EFFORT = "medium"
BOT19_TIER1_MAX_TOKENS = 2500
BOT19_DEBATER_MAX_TOKENS = 3000
BOT19_JUDGE_MAX_TOKENS = 4000
# Every call has its own timeout, and the whole Bot 19 step has a budget, so the hourly job (10 minute limit) is safe.
BOT19_TIER1_TIMEOUT_SECONDS = 25.0
BOT19_DEBATER_TIMEOUT_SECONDS = 45.0
BOT19_JUDGE_TIMEOUT_SECONDS = 60.0
BOT19_BUDGET_SECONDS = 150
BOT19_TIER2_NEEDS_SECONDS = 105      # tier 2 only starts when this much of the budget is left (debaters, then the judge)
BOT19_JUDGE_NEEDS_SECONDS = 62
# Escalation caps (UTC day): at most this many panels a day and this many tier 2 dollars; over either, tier 1 decides alone.
BOT19_ESCALATIONS_PER_DAY = 6
BOT19_TIER2_BUDGET_USD_PER_DAY = 1.50
# Tier 1 urgency (1 to 5) needed to escalate. Chosen on the first half of the banked month (bot19.select(), 2 to 16 Nov), see
# scripts/bot19.py CHOSEN: urgency floor 4. The backtest ran the panel from urgency 2 (the loosest) to be able to choose.
BOT19_MIN_URGENCY = 4
BOT19_MAX_HEADLINES = 40
BOT19_NEAR_EVENTS_MAX = 8
BOT19_LATER_EVENTS_MAX = 3
BOT19_MAX_WINDOW_HOURS = 72
# Bot 19 is skipped (blank columns, a note) when the hourly run is already this old when its turn comes, so the
# 10 minute job limit is never at risk from it.
BOT19_SKIP_IF_RUN_OLDER_THAN_SECONDS = 300
