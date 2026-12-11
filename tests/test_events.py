"""The Bot 17 event log: checking, merging, expiring, rendering, the static calendar. No network."""
from datetime import datetime, timedelta, timezone

import pytest

from src import events
from src.events import Event

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, 5, tzinfo=UTC)          # a Wednesday


def hl(title, published="2026-12-09T11:50:00+00:00", source="Reuters"):
    return {"title": title, "source": source, "published_utc": published}


def item(**kw):
    base = {"event": "House votes on the war powers resolution", "category": "vote",
            "start_utc": "2026-12-10T15:00:00Z", "end_utc": "2026-12-10T22:00:00Z", "timing_text": "Thursday",
            "direction": "down", "probability": 0.8, "source_headline": "House to vote on war powers Thursday",
            "existing_id": None}
    base.update(kw)
    return base


HEADLINES = [hl("House to vote on war powers Thursday"), hl("Oil edges up")]


def clean(**kw):
    out, why = events.check_item(item(**kw), HEADLINES, NOW)
    assert out is not None, why
    return out


# ------------------------------------------------------------- checking --

def test_parse_time_handles_dates_zones_and_junk():
    assert events.parse_time("2026-12-10") == datetime(2026, 12, 10, tzinfo=UTC)
    assert events.parse_time("2026-12-10T15:00:00Z") == datetime(2026, 12, 10, 15, tzinfo=UTC)
    assert events.parse_time("2026-12-10T10:00:00-05:00") == datetime(2026, 12, 10, 15, tzinfo=UTC)
    for junk in ("", None, "none", "tomorrow", "soon", "2026-13-45"):
        assert events.parse_time(junk) is None


def test_a_good_item_is_cleaned():
    c = clean()
    assert c["kind"] == "event" and c["category"] == "vote" and c["direction"] == "down"
    assert c["start"] == datetime(2026, 12, 10, 15, tzinfo=UTC) and c["probability"] == 0.8
    assert c["source_published_utc"] == "2026-12-09T11:50:00+00:00"


def test_an_item_without_a_matching_source_headline_is_dropped():
    out, why = events.check_item(item(source_headline="Something nobody wrote"), HEADLINES, NOW)
    assert out is None and why == "source_not_in_headlines"


def test_a_source_quoted_with_small_differences_still_matches():
    out, _ = events.check_item(item(source_headline="house to vote on war powers thursday."), HEADLINES, NOW)
    assert out is not None


def test_events_already_past_or_absurdly_far_or_from_the_future_are_dropped():
    assert events.check_item(item(start_utc="2026-12-08T10:00:00Z", end_utc="2026-12-08T12:00:00Z"), HEADLINES, NOW)[1] == "already_past"
    assert events.check_item(item(start_utc="2027-06-01T00:00:00Z", end_utc="2027-06-01T23:00:00Z"), HEADLINES, NOW)[1] == "too_far_ahead"
    future = [hl("House to vote on war powers Thursday", published="2026-12-09T13:00:00+00:00")]
    assert events.check_item(item(), future, NOW)[1] == "headline_from_the_future"


def test_a_window_that_began_earlier_is_clamped_to_now():
    c = clean(start_utc="2026-12-09T00:00:00Z", end_utc="2026-12-09T23:59:00Z")
    assert c["start"] == NOW and c["end"] > NOW


def test_bad_fields_are_normalised_not_fatal():
    c = clean(category="weird", direction="sideways", probability="high", start_utc="", end_utc="")
    assert c["category"] == "other" and c["direction"] == "unclear" and c["probability"] == 0.5
    assert c["start"] is None and c["end"] is None
    assert clean(probability=7)["probability"] == 1.0
    assert events.check_item("nonsense", HEADLINES, NOW)[1] == "not_an_object"
    assert events.check_item(item(event="x"), HEADLINES, NOW)[1] == "no_text"


def test_a_military_category_is_a_military_item():
    assert clean(category="military")["kind"] == "military"


# ---------------------------------------------------------------- merge --

def merged(log, *items, updates=(), now=NOW):
    return events.merge(log, items, updates, now)


def test_a_new_event_is_added_with_a_stable_id_and_first_seen():
    log, counts = merged([], clean())
    assert counts["added"] == 1 and len(log) == 1
    ev = log[0]
    assert ev.id.startswith("E") and ev.status == "open" and ev.first_seen_utc == "2026-12-09T12:05:00+00:00"
    assert ev.source_headline == "House to vote on war powers Thursday"


def test_a_repeat_is_merged_not_duplicated_and_keeps_first_seen():
    log, _ = merged([], clean())
    later = NOW + timedelta(hours=3)
    again = clean(event="House war powers resolution vote set for Thursday", probability=0.9)
    log2, counts = events.merge(log, [again], [], later)
    assert len(log2) == 1 and counts["merged"] == 1
    assert log2[0].first_seen_utc == "2026-12-09T12:05:00+00:00" and log2[0].last_seen_utc == "2026-12-09T15:05:00+00:00"
    assert log2[0].mentions == 2 and log2[0].probability == 0.9


def test_the_same_words_on_another_week_is_a_different_event():
    log, _ = merged([], clean())
    other = clean(start_utc="2026-12-24T15:00:00Z", end_utc="2026-12-24T22:00:00Z")
    log2, counts = merged(log, other)
    assert len(log2) == 2 and counts["added"] == 1


def test_existing_id_is_trusted_even_when_the_words_differ():
    log, _ = merged([], clean())
    again = clean(event="Congress decides", existing_id=log[0].id)
    log2, counts = merged(log, again)
    assert len(log2) == 1 and counts["merged"] == 1


def test_a_narrower_window_replaces_a_wider_one():
    log, _ = merged([], clean(start_utc="2026-12-10T00:00:00Z", end_utc="2026-12-10T23:59:00Z"))
    log2, _ = merged(log, clean(start_utc="2026-12-10T15:00:00Z", end_utc="2026-12-10T16:00:00Z"))
    assert log2[0].start_utc == "2026-12-10T15:00:00+00:00" and log2[0].end_utc == "2026-12-10T16:00:00+00:00"


def test_updates_close_postpone_and_ignore_unknown_ids():
    log, _ = merged([], clean())
    eid = log[0].id
    postponed = events.check_update({"id": eid, "status": "postponed", "new_start_utc": "2026-12-12T15:00:00Z"}, NOW)
    log2, c = events.merge(log, [], [postponed], NOW)
    assert log2[0].start_utc == "2026-12-12T15:00:00+00:00" and log2[0].status == "open" and c["updated"] == 1
    done = events.check_update({"id": eid, "status": "occurred"}, NOW)
    log3, _ = events.merge(log2, [], [done], NOW)
    assert log3[0].status == "occurred"
    assert events.check_update({"id": "zzz", "status": "exploded"}, NOW) is None
    log4, c4 = events.merge(log3, [], [events.check_update({"id": "nope", "status": "cancelled"}, NOW)], NOW)
    assert c4["updated"] == 0


# --------------------------------------------------------------- expiry --

def test_open_events_expire_after_the_window_plus_grace_and_closed_ones_are_dropped_later():
    log, _ = merged([], clean())
    assert events.expire(log, datetime(2026, 12, 11, 2, 0, tzinfo=UTC))[0].status == "open"       # 22:00 + 6h = 04:00 on the 11th
    assert events.expire(log, datetime(2026, 12, 11, 5, 0, tzinfo=UTC))[0].status == "expired"
    assert events.expire(log, datetime(2027, 1, 20, tzinfo=UTC)) == []


def test_an_undated_event_lives_a_week():
    log, _ = merged([], clean(start_utc="", end_utc=""))
    assert events.expire(log, NOW + timedelta(days=6))[0].status == "open"
    assert events.expire(log, NOW + timedelta(days=8))[0].status == "expired"


def test_the_log_is_capped():
    big = []
    for i in range(events.MAX_OPEN_EVENTS + 10):
        big.append(Event(id="E%04d" % i, kind="event", category="other", text="event %d" % i, start_utc="2026-12-20T00:00:00+00:00",
                         end_utc="2026-12-20T23:00:00+00:00", timing_text="", direction="up", probability=0.5, status="open",
                         first_seen_utc="2026-12-09T12:%02dZ" % (i % 60), last_seen_utc="2026-12-09T12:%02dZ" % (i % 60),
                         source_headline="h", source_published_utc=""))
    assert sum(1 for e in events.expire(big, NOW) if e.status == "open") == events.MAX_OPEN_EVENTS


# --------------------------------------------------------- persistence --

def test_the_log_round_trips_through_the_sheet_table():
    log, _ = merged([], clean(), clean(event="OPEC+ ministers meet", category="opec", start_utc="2026-12-13T00:00:00Z",
                                       end_utc="2026-12-13T23:59:00Z", source_headline="Oil edges up"))
    table = events.to_table(log)
    assert table[0] == events.COLUMNS
    records = [dict(zip(table[0], r)) for r in table[1:]]
    assert events.from_records(records) == sorted(log, key=lambda e: (e.first_seen_utc, e.id))
    assert events.to_table(events.from_records(records)) == table


def test_garbage_rows_are_skipped_on_load():
    assert events.from_records([{"id": "", "status": "open"}, {"id": "E1", "status": "weird"}, {"id": "E2", "probability": "x"}]) == []


# ------------------------------------------------------------ calendar --

def test_the_weekly_eia_time_follows_new_york_daylight_saving():
    winter = events.calendar_events(datetime(2026, 12, 9, 8, 0, tzinfo=UTC), days_ahead=1, days_back=0)
    eia = [e for e in winter if e.text.startswith("EIA")]
    assert eia[0].start_utc == "2026-12-09T15:30:00+00:00"                 # 10:30 EST
    summer = events.calendar_events(datetime(2026, 7, 8, 8, 0, tzinfo=UTC), days_ahead=1, days_back=0)
    assert [e for e in summer if e.text.startswith("EIA")][0].start_utc == "2026-07-08T14:30:00+00:00"   # 10:30 EDT


def test_opec_dates_come_from_the_committed_file():
    from datetime import date
    got = events.calendar_events(datetime(2026, 11, 27, tzinfo=UTC), days_ahead=5, recurring=[], opec=[(date(2026, 11, 29), "OPEC+ ministerial")])
    assert [e.start_utc for e in got] == ["2026-11-29T00:00:00+00:00"] and got[0].category == "opec"
    assert events.calendar_events(datetime(2026, 11, 1, tzinfo=UTC), days_ahead=5, recurring=[], opec=[(date(2026, 11, 29), "x")]) == []


def test_the_committed_recurring_file_loads():
    assert any("EIA" in r["name"] for r in events._load_recurring())


# ------------------------------------------------------------ rendering --

def test_render_upcoming_lists_the_next_72_hours_then_a_short_later_list():
    log, _ = merged([], clean(), clean(event="Summit in Riyadh", category="summit", start_utc="2026-12-18T09:00:00Z",
                                       end_utc="2026-12-18T17:00:00Z", source_headline="Oil edges up"))
    text = events.render_upcoming(log, NOW, calendar=[])
    assert "Next 72 hours:" in text and "House votes on the war powers resolution" in text and "in 26.9h" in text
    assert "Later, inside 14 days" in text and "Summit in Riyadh" in text
    assert text.index("House votes") < text.index("Summit")
    assert "p=0.80" in text and "Brent if it happens: down" in text


def test_render_upcoming_says_when_nothing_is_logged_and_marks_the_calendar():
    assert "(nothing logged)" in events.render_upcoming([], NOW, calendar=[])
    cal = events.calendar_events(NOW, days_ahead=1, days_back=0)
    assert "scheduled" in events.render_upcoming([], NOW, calendar=cal)


def test_render_recent_shows_what_just_happened():
    log, _ = merged([], clean())
    done, _ = events.merge(log, [], [events.check_update({"id": log[0].id, "status": "occurred"}, NOW)], NOW)
    assert "occurred: House votes" in events.render_recent(done, NOW + timedelta(hours=1))
    assert "none in the last 24 hours" in events.render_recent(done, NOW + timedelta(days=3))


def test_open_events_for_the_extraction_prompt_carry_their_ids():
    log, _ = merged([], clean())
    assert "id=%s" % log[0].id in events.render_open_for_extraction(log, NOW)
    assert events.render_open_for_extraction([], NOW) == "(the log is empty)"


def test_the_sheet_schema_matches_the_event_columns():
    from src import sheets
    assert sheets.SCHEMAS[sheets.BOT17_EVENTS] == events.COLUMNS
    assert [c for c in events.COLUMNS if c.endswith("_utc")] == ["start_utc", "end_utc", "first_seen_utc", "last_seen_utc", "source_published_utc"]


def test_an_open_event_nobody_mentions_any_more_goes_stale_even_with_a_far_window():
    log, _ = merged([], clean(start_utc="2026-12-09T12:05:00Z", end_utc="2028-12-09T12:05:00Z"))
    assert events.expire(log, NOW + timedelta(hours=60), stale_hours=72)[0].status == "open"
    assert events.expire(log, NOW + timedelta(hours=80), stale_hours=72)[0].status == "expired"
    assert events.expire(log, NOW + timedelta(hours=80))[0].status == "open"          # off by default
    again, _ = events.merge(log, [clean(start_utc="2026-12-09T12:05:00Z", end_utc="2028-12-09T12:05:00Z")], [], NOW + timedelta(hours=60))
    assert events.expire(again, NOW + timedelta(hours=80), stale_hours=72)[0].status == "open"       # a new mention keeps it
