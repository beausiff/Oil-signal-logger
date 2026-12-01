import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from scripts import backtest_feedb as bt
from src import news_b

FAKE_KEY = "FAKEKEY-9f3a1c77-DO-NOT-LEAK"
NOW = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)


def art(i, day="2026-11-20"):
    return {"title": "Oil headline %d" % i, "url": "http://x/%d" % i,
            "source": {"title": "Src"}, "dateTime": "%sT10:%02d:00Z" % (day, i % 60),
            "dateTimePub": "%sT09:%02d:00Z" % (day, i % 60), "extra": "dropped"}


def pages_poster(pages, total=None, calls=None, fail_on=None):
    """pages: list of lists of articles. Records each request body."""
    def poster(body, session=None):
        if calls is not None:
            calls.append(body)
        n = body["articlesPage"]
        if fail_on == n:
            return None, "status 500 body leak %s" % body["apiKey"]
        res = pages[n - 1] if n <= len(pages) else []
        return {"articles": {"results": res, "totalResults": total or sum(map(len, pages)),
                             "pages": len(pages)}}, ""
    return poster


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("NEWSAPI_AI_KEY", FAKE_KEY)


def mk(tmp_path, cap=400):
    return bt.RequestCounter(str(tmp_path / "used.txt"), cap)


def run_day(tmp_path, pages, **kw):
    counter = kw.pop("counter", None) or mk(tmp_path)
    return bt.fetch_day(date(2026, 11, 20), FAKE_KEY, counter, sleep=lambda s: None,
                        now=lambda: NOW, **kw), counter


def test_pages_until_pages_total_and_slim(tmp_path):
    calls = []
    pages = [[art(1), art(2)], [art(3), art(4)], [art(5)]]
    res, counter = run_day(tmp_path, pages, poster=pages_poster(pages, calls=calls))
    assert len(calls) == 3 and counter.used == 3
    assert res["meta"]["complete"] and not res["meta"]["truncated"]
    assert res["meta"]["pages_fetched"] == 3 and res["meta"]["pages_total"] == 3
    assert [a["title"] for a in res["articles"]][0] == "Oil headline 1"
    assert set(res["articles"][0]) == {"title", "source", "url", "dateTime", "dateTimePub"}
    # the live query, locked filter included
    assert calls[0]["endSourceRankPercentile"] == news_b.SOURCE_RANK_END_PERCENTILE
    assert calls[0]["dateStart"] == calls[0]["dateEnd"] == "2026-11-20"
    assert calls[0]["articlesSortBy"] == "date" and calls[0]["articlesSortByAsc"] is False


def test_truncation_flag_at_page_limit(tmp_path):
    pages = [[art(i)] for i in range(20)]
    calls = []
    res, counter = run_day(tmp_path, pages, poster=pages_poster(pages, calls=calls), page_limit=12)
    assert len(calls) == 12 and counter.used == 12
    assert res["meta"]["truncated"] is True and res["meta"]["complete"] is False


def test_exactly_page_limit_pages_is_not_truncated(tmp_path):
    pages = [[art(i)] for i in range(12)]
    res, _ = run_day(tmp_path, pages, poster=pages_poster(pages), page_limit=12)
    assert res["meta"]["truncated"] is False and res["meta"]["complete"] is True


def test_empty_first_page_stops(tmp_path):
    calls = []
    res, counter = run_day(tmp_path, [[]], poster=pages_poster([[]], calls=calls))
    assert counter.used == 1 and res["meta"]["complete"] and res["articles"] == []


def test_duplicates_across_pages_collapsed(tmp_path):
    pages = [[art(1), art(2)], [art(2), art(3)]]
    res, _ = run_day(tmp_path, pages, poster=pages_poster(pages))
    assert len(res["articles"]) == 3


def test_request_cap_enforced_and_written_before(tmp_path):
    counter = mk(tmp_path, cap=2)
    pages = [[art(i)] for i in range(5)]
    seen_in_file = []

    def poster(body, session=None):
        seen_in_file.append(int(open(counter.path).read()))
        return pages_poster(pages)(body, session)

    with pytest.raises(bt.RequestCapExceeded):
        bt.fetch_day(date(2026, 11, 20), FAKE_KEY, counter, poster=poster, sleep=lambda s: None, now=lambda: NOW)
    assert seen_in_file == [1, 2]            # count on disk already includes the request being made
    assert counter.used == 2
    assert bt.RequestCounter(counter.path, 2).used == 2     # persisted across runs
    with pytest.raises(bt.RequestCapExceeded):
        bt.RequestCounter(counter.path, 2).consume()


def test_complete_day_never_refetched_but_recent_days_are(tmp_path):
    arch = str(tmp_path / "arch")
    counter = mk(tmp_path)
    calls = []
    pages = [[art(1)]]
    today = date(2026, 12, 1)
    # first pass at 18:00 on Dec 1
    st = bt.fetch_all(today, FAKE_KEY, counter, arch, poster=pages_poster(pages, calls=calls),
                      sleep=lambda s: None, now=lambda: NOW)
    assert len(st) == 30 and counter.used == 30
    assert all(s["status"] == "saved" for s in st)
    # second pass the same moment: every day but today is final (fetched after it ended)
    st2 = bt.fetch_all(today, FAKE_KEY, counter, arch, poster=pages_poster(pages, calls=calls),
                       sleep=lambda s: None, now=lambda: NOW)
    assert counter.used == 31
    assert [s["status"] for s in st2].count("kept") == 29 and st2[-1]["status"] == "saved"
    # a day fetched while it was still running is refetched on the next day
    next_day = date(2026, 12, 2)
    st3 = bt.fetch_all(next_day, FAKE_KEY, counter, arch, poster=pages_poster(pages, calls=calls),
                       sleep=lambda s: None, now=lambda: NOW + timedelta(days=1))
    kinds = {s["day"]: s["status"] for s in st3}
    assert kinds["2026-12-01"] == "saved"                  # was only a same day fetch
    assert kinds["2026-11-30"] == "kept"
    assert kinds["2026-11-03"] == "kept"
    assert kinds["2026-12-02"] == "saved"
    assert counter.used == 33


def test_truncated_day_is_refetched_not_final(tmp_path):
    arch = str(tmp_path / "arch")
    bt.save_day(date(2026, 11, 20), {"day": "2026-11-20", "complete": False, "truncated": True,
                                     "fetched_at": "2026-12-01T10:00:00Z"}, [art(1)], arch)
    assert not bt.is_final(date(2026, 11, 20), bt.load_day(date(2026, 11, 20), arch))
    bt.save_day(date(2026, 11, 20), {"day": "2026-11-20", "complete": True, "truncated": False,
                                     "fetched_at": "2026-11-20T10:00:00Z"}, [art(1)], arch)
    assert not bt.is_final(date(2026, 11, 20), bt.load_day(date(2026, 11, 20), arch))
    bt.save_day(date(2026, 11, 20), {"day": "2026-11-20", "complete": True, "truncated": False,
                                     "fetched_at": "2026-11-21T00:00:01Z"}, [art(1)], arch)
    assert bt.is_final(date(2026, 11, 20), bt.load_day(date(2026, 11, 20), arch))


def test_cap_mid_run_stops_and_keeps_saved_days(tmp_path):
    arch = str(tmp_path / "arch")
    counter = mk(tmp_path, cap=5)
    pages = [[art(1)]]
    st = bt.fetch_all(date(2026, 12, 1), FAKE_KEY, counter, arch, poster=pages_poster(pages),
                      sleep=lambda s: None, now=lambda: NOW)
    assert counter.used == 5
    assert st[-1]["status"] == "cap_reached" and len(st) == 6
    assert len([f for f in os.listdir(arch) if f.endswith(".jsonl")]) == 5


def test_key_never_in_output_or_files(tmp_path, capsys):
    arch = str(tmp_path / "arch")
    counter = mk(tmp_path)
    pages = [[art(1)], [art(2)]]
    st = bt.fetch_all(date(2026, 12, 1), FAKE_KEY, counter, arch,
                      poster=pages_poster(pages, fail_on=2), sleep=lambda s: None, now=lambda: NOW)
    text = bt.summary_text(st, counter)
    bt.say(text)
    out = capsys.readouterr().out
    assert FAKE_KEY not in out and FAKE_KEY not in text
    for name in os.listdir(arch):
        assert FAKE_KEY not in open(os.path.join(arch, name)).read()
    assert FAKE_KEY not in open(counter.path).read()


def test_three_failed_days_in_a_row_stop_spending(tmp_path):
    arch = str(tmp_path / "arch")
    counter = mk(tmp_path)
    st = bt.fetch_all(date(2026, 12, 1), FAKE_KEY, counter, arch, poster=pages_poster([[art(1)]], fail_on=1),
                      sleep=lambda s: None, now=lambda: NOW)
    assert counter.used == 3
    assert [s["status"][:6] for s in st[:3]] == ["failed"] * 3
    assert st[3]["status"] == "skipped_after_failures"


# ======================================================== the backtest proper ====
import csv as _csv

from src import config, feed_b, outcomes, scorer


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def banked(i, index, pub, day=None, title=None):
    return {"title": title or "Oil price headline number %d" % i, "source": "Reuters",
            "url": "http://x/%d" % i, "dateTime": index, "dateTimePub": pub,
            "_day": day or index[:10], "_idx": utc(index.replace("Z", ""))}


def fake_book(tmp_path, start, hours, price=90.0, cap=1500):
    book = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=bt.RequestCounter(str(tmp_path / "pu.txt"), cap, "OilPriceAPI request"),
                        offline=True)
    t = start - timedelta(hours=3)
    k = 0
    while t <= start + timedelta(hours=hours + 80):
        book._points[t] = price + 0.01 * k
        t += timedelta(minutes=2)
        k += 1
    book._sorted = None
    return book


class _Inner:
    class messages:
        @staticmethod
        def create(**kw):
            return "ok"


def fake_score(calls):
    def fn(headlines, recent, client=None, window_minutes=None):
        client.messages.create()                  # every model call goes through the counting client
        calls.append(len(headlines))
        return (scorer.Score(score=7, confidence="high", direction="escalation", key_headlines=["k"],
                             new_information=True, reasoning="r"),
                scorer.Usage(input_tokens=1000, output_tokens=100, attempts=1))
    return fn


def factory_for(calls, model_cap=800, tmp_path=None):
    counter = bt.RequestCounter(str(tmp_path / "calls.txt"), model_cap, "model call")

    def factory(cache, current):
        return bt.make_score_fn(cache, current, bt.CountedClient(_Inner, counter), counter,
                                scorer_fn=fake_score(calls))
    return factory, counter


def sim(tmp_path, arts, n_hours=4, start="2026-11-20T10:05:00", calls=None, cache=None, model_cap=800):
    calls = [] if calls is None else calls
    times = [utc(start) + timedelta(hours=i) for i in range(n_hours)]
    book = fake_book(tmp_path, times[0], n_hours)
    cache = cache or bt.ScoreCache(str(tmp_path / "scores.jsonl"))
    factory, counter = factory_for(calls, model_cap, tmp_path)
    api = bt.SimApi(arts)
    res = bt.simulate(times, api, book, factory, cache)
    return res, calls, api, cache, counter, book


def test_sim_api_has_no_look_ahead_and_same_shape_as_the_real_one():
    arts = [banked(1, "2026-11-20T10:00:00Z", "2026-11-20T09:58:00Z"),
            banked(2, "2026-11-20T10:30:00Z", "2026-11-20T10:01:00Z")]     # published before, indexed AFTER the run
    api = bt.SimApi(arts)
    api.now = utc("2026-11-20T10:05:00")
    body = news_b.build_body("k", date(2026, 11, 20), date(2026, 11, 20), 1, 30)
    data, err = api.poster(body)
    page = news_b.parse_page(data)
    assert err == "" and page["total"] == 1 and [a["url"] for a in page["results"]] == ["http://x/1"]
    api.now = utc("2026-11-20T10:31:00")
    page = news_b.parse_page(api.poster(body)[0])
    assert [a["url"] for a in page["results"]] == ["http://x/2", "http://x/1"]       # newest first
    assert all("_idx" not in a and "_day" not in a for a in page["results"])


def test_sim_api_pages_of_100_and_day_filter():
    arts = [banked(i, "2026-11-20T%02d:%02d:00Z" % (i // 60 % 24, i % 60), "2026-11-20T00:00:00Z") for i in range(250)]
    arts.append(banked(999, "2026-11-21T00:10:00Z", "2026-11-21T00:09:00Z"))
    api = bt.SimApi(arts)
    api.now = utc("2026-11-30T00:00:00")
    body = news_b.build_body("k", date(2026, 11, 20), date(2026, 11, 20), 3, 30)
    page = news_b.parse_page(api.poster(body)[0])
    assert page["total"] == 250 and page["pages"] == 3 and len(page["results"]) == 50


def test_simulated_run_excludes_news_indexed_after_the_run_time(tmp_path):
    arts = [banked(1, "2026-11-20T10:00:00Z", "2026-11-20T09:58:00Z"),       # visible at 10:05
            banked(2, "2026-11-20T10:20:00Z", "2026-11-20T10:01:00Z")]       # published in window, indexed 15 minutes later
    res, calls, *_ = sim(tmp_path, arts, n_hours=2)
    rows = res.store.tabs[feed_b.SIGNALS_B]
    heads = res.store.tabs[feed_b.HEADLINES_B]
    first = [h for h in heads if h["run_utc"].startswith("2026-11-20T10:05")]
    assert [h["url"] for h in first] == ["http://x/1"]
    second = [h for h in heads if h["run_utc"].startswith("2026-11-20T11:05")]
    assert [h["url"] for h in second] == ["http://x/2"]          # seen one hour later, once indexed
    assert rows[0]["new_headline_count"] == "1" and rows[1]["new_headline_count"] == "1"


def test_simulation_uses_the_live_window_dedupe_and_forty_cap(tmp_path):
    arts = [banked(i, "2026-11-20T10:%02d:00Z" % (i % 5), "2026-11-20T10:%02d:00Z" % (i % 5)) for i in range(60)]
    arts.append(banked(100, "2026-11-20T08:00:00Z", "2026-11-20T08:00:00Z"))       # outside the 90 minute window
    res, calls, *_ = sim(tmp_path, arts, n_hours=1)
    assert calls == [40]                                         # newest 40 only
    row = res.store.tabs[feed_b.SIGNALS_B][0]
    assert "news_window_min=90" in row["notes"] and row["rules_version"] == "v2" and row["feed"] == "B"


def test_run_two_hours_later_has_a_90_minute_window_from_the_gap(tmp_path):
    res, *_ = sim(tmp_path, [banked(1, "2026-11-20T10:00:00Z", "2026-11-20T10:00:00Z")], n_hours=3)
    notes = [r["notes"] for r in res.store.tabs[feed_b.SIGNALS_B]]
    assert all("news_window_min=90" in n for n in notes)


def test_resumable_a_rerun_never_rescoresfinished_rows(tmp_path):
    arts = [banked(i, "2026-11-20T%02d:30:00Z" % (9 + i), "2026-11-20T%02d:30:00Z" % (9 + i)) for i in range(0, 6)]
    cache = bt.ScoreCache(str(tmp_path / "scores.jsonl"))
    res1, calls1, *_ = sim(tmp_path, arts, n_hours=3, cache=cache)
    assert res1.done == 3 and len(calls1) == 3
    # a second process: reload the cache from disk, run MORE hours
    cache2 = bt.ScoreCache(str(tmp_path / "scores.jsonl"))
    res2, calls2, *_ = sim(tmp_path, arts, n_hours=5, cache=cache2)
    assert res2.done == 5 and len(calls2) == 2            # only the two new hours reach the model
    rows1 = res1.store.tabs[feed_b.SIGNALS_B]
    rows2 = res2.store.tabs[feed_b.SIGNALS_B]
    assert [r["score"] for r in rows2[:3]] == [r["score"] for r in rows1] and rows1[0]["notes"] == rows2[0]["notes"]
    assert bt.ScoreCache(str(tmp_path / "scores.jsonl")).spend_usd() == pytest.approx(5 * 0.0030)


def test_offline_report_mode_stops_at_the_first_missing_answer(tmp_path):
    arts = [banked(i, "2026-11-20T%02d:30:00Z" % (9 + i), "2026-11-20T%02d:30:00Z" % (9 + i)) for i in range(0, 6)]
    cache = bt.ScoreCache(str(tmp_path / "scores.jsonl"))
    sim(tmp_path, arts, n_hours=2, cache=cache)
    times = [utc("2026-11-20T10:05:00") + timedelta(hours=i) for i in range(4)]
    book = fake_book(tmp_path, times[0], 4)
    res = bt.simulate(times, bt.SimApi(arts), book, lambda c, cur: bt.make_score_fn(c, cur, None, None),
                      bt.ScoreCache(str(tmp_path / "scores.jsonl")))
    assert res.done == 2 and "no model answer" in res.stopped


def test_model_call_cap_is_enforced_and_counted_before_each_call(tmp_path):
    arts = [banked(i, "2026-11-20T%02d:30:00Z" % (9 + i), "2026-11-20T%02d:30:00Z" % (9 + i)) for i in range(0, 8)]
    res, calls, api, cache, counter, book = sim(tmp_path, arts, n_hours=6, model_cap=3)
    assert res.stopped.startswith("model call cap reached")
    assert counter.used <= counter.cap and len(calls) == 2 and counter.used == 2      # never a call past the cap

    class Inner:
        class messages:
            @staticmethod
            def create(**kw):
                seen.append(int(open(path).read()))
                return "ok"
    seen = []
    path = str(tmp_path / "c2.txt")
    c = bt.RequestCounter(path, 2, "model call")
    client = bt.CountedClient(Inner, c)
    assert client.messages.create() == "ok" and client.messages.create() == "ok"
    with pytest.raises(bt.RequestCapExceeded):
        client.messages.create()
    assert seen == [1, 2] and c.used == 2


def test_price_request_cap_enforced_and_each_hour_fetched_once(tmp_path):
    calls = []

    def fetcher(start, end):
        calls.append(start)
        return [(end - timedelta(minutes=2), 90.0)]
    counter = bt.RequestCounter(str(tmp_path / "pu.txt"), 3, "OilPriceAPI request")
    book = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=counter, fetcher=fetcher)
    t = utc("2026-11-20T10:05:00")
    for i in range(3):
        book.ensure(t + timedelta(hours=i) - timedelta(minutes=60), t + timedelta(hours=i))
    book.ensure(t - timedelta(minutes=60), t)                  # already fetched: no new request
    assert counter.used == 3 and len(calls) == 3
    with pytest.raises(bt.RequestCapExceeded):
        book.ensure(t + timedelta(hours=9) - timedelta(minutes=60), t + timedelta(hours=9))
    assert len(calls) == 3
    # a fresh process reads the cache and the counter from disk
    book2 = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=bt.RequestCounter(str(tmp_path / "pu.txt"), 3, "x"), fetcher=fetcher)
    book2.ensure(t - timedelta(minutes=60), t)
    assert len(calls) == 3 and book2.latest_at_or_before(t)[1] == 90.0


def test_empty_price_window_is_asked_for_twice_then_left_alone(tmp_path):
    calls = []
    counter = bt.RequestCounter(str(tmp_path / "pu.txt"), 50, "OilPriceAPI request")
    book = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=counter, fetcher=lambda s, e: calls.append(s) or [])
    t = utc("2026-11-20T10:05:00")
    for _ in range(4):
        book.ensure(t - timedelta(minutes=60), t)
    assert len(calls) == 2


def test_closed_market_hour_carries_the_last_quote_with_its_own_time(tmp_path):
    book = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=bt.RequestCounter(str(tmp_path / "pu.txt"), 5, "x"), offline=True)
    book._points[utc("2026-11-20T21:55:00")] = 91.5          # Friday close
    book._sorted = None
    price, ptime = bt.quote_for(book, utc("2026-11-22T10:05:00"))      # Sunday morning, market shut
    assert price == "91.5" and ptime.startswith("2026-11-20T21:55")
    row = bt.main_row_for(utc("2026-11-22T10:05:00"), book)
    assert row["market_open"] == "FALSE" and outcomes.quote_age_minutes(row) > 30 * 60


def test_history_floor_search_uses_few_requests(tmp_path):
    first_with_data = date(2026, 11, 5)

    def fetcher(start, end):
        return [(end - timedelta(minutes=1), 90.0)] if end.date() >= first_with_data else []
    counter = bt.RequestCounter(str(tmp_path / "pu.txt"), 50, "x")
    book = bt.PriceBook(path=str(tmp_path / "p.csv"), counter=counter, fetcher=fetcher)
    floor = bt.find_history_floor(book, date(2026, 11, 2), date(2026, 12, 1))
    assert floor == date(2026, 11, 5) and counter.used <= 5
    none_book = bt.PriceBook(path=str(tmp_path / "p2.csv"), counter=bt.RequestCounter(str(tmp_path / "pu2.txt"), 50, "x"),
                             fetcher=lambda s, e: [])
    assert bt.find_history_floor(none_book, date(2026, 11, 2), date(2026, 12, 1)) is None


def test_run_times_are_minute_five_and_end_before_the_fetch():
    assert bt.last_run_before(utc("2026-12-01T17:38:18")) == utc("2026-12-01T17:05:00")
    assert bt.last_run_before(utc("2026-12-01T17:03:00")) == utc("2026-12-01T16:05:00")
    ts = bt.run_times(date(2026, 11, 2), utc("2026-11-02T05:05:00"))
    assert ts[0] == utc("2026-11-02T02:05:00") and len(ts) == 4 and all(t.minute == 5 for t in ts)


def test_real_key_never_reaches_the_simulation_or_its_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NEWSAPI_AI_KEY", FAKE_KEY)
    seen = []
    orig = feed_b.run_once

    def spy(store, **kw):
        seen.append(os.environ.get("NEWSAPI_AI_KEY"))
        return orig(store, **kw)
    monkeypatch.setattr(feed_b, "run_once", spy)
    arts = [banked(1, "2026-11-20T10:00:00Z", "2026-11-20T10:00:00Z", title="Oil falls as %s leaks" % "x")]
    res, *_ = sim(tmp_path, arts, n_hours=2)
    assert seen == [bt.PLACEHOLDER_KEY] * 2                  # the real key was swapped out while simulating
    assert os.environ["NEWSAPI_AI_KEY"] == FAKE_KEY          # and restored
    out_rows = tmp_path / "rows.csv"
    bt.write_rows(str(out_rows), res.store.tabs[feed_b.SIGNALS_B], feed_b.SIGNALS_B_SCHEMA)
    for name in os.listdir(tmp_path):
        assert FAKE_KEY not in (tmp_path / name).read_text()
    assert FAKE_KEY not in capsys.readouterr().out


def test_standings_start_at_100_on_the_first_simulated_row(tmp_path):
    from scripts import leaderboard
    arts = [banked(i, "2026-11-20T%02d:30:00Z" % (9 + i), "2026-11-20T%02d:30:00Z" % (9 + i)) for i in range(0, 6)]
    res, *_rest = sim(tmp_path, arts, n_hours=1)
    book = _rest[-1]
    rows = bt.finished_rows(res.store, book, [], [])
    table = leaderboard.standings(rows, with_luck=False)
    assert table["started"] and table["race_rows"] == 1 and table["race_start"] == rows[0]["run_utc"]
    assert all(b["trades"] == 0 and b["balance"] == pytest.approx(100.0) for b in table["bots"])
    assert table["cohort2"]["started"] and table["cohort2"]["start_utc"] == rows[0]["run_utc"]
    assert table["benchmark"]["balance_now"] == pytest.approx(100.0)


def test_context_columns_are_rebuilt_with_the_live_functions():
    daily = [((date(2026, 1, 1) + timedelta(days=i)).isoformat(), 80.0 + (i % 7)) for i in range(300)]
    rows = [{"run_utc": "2026-11-18T14:05:00+00:00", "brent_price": "90.0", "price_time_utc": "2026-11-18T14:03:00.000Z"},
            {"run_utc": "2026-11-18T15:05:00+00:00", "brent_price": "91.0", "price_time_utc": "2026-11-18T15:03:00.000Z"}]
    # 2026-11-18 is a Wednesday: 14:05 UTC is inside the EIA window, 10:30 New York is 15:30 UTC
    bt.add_context(rows, daily, [])
    assert rows[0]["context_version"] == "c1" and rows[0]["event_flags"] == "eia_window"
    assert float(rows[0]["ma200"]) > 0 and float(rows[0]["vol20_pct"]) > 0
    # an earlier row's later days must not leak: daily closes dated on or after the run date are dropped
    far = [("2026-11-18", 500.0)]
    r2 = [{"run_utc": "2026-11-18T14:05:00+00:00", "brent_price": "90.0", "price_time_utc": "2026-11-18T14:03:00.000Z"}]
    bt.add_context(r2, daily + far, [])
    assert r2[0]["ma200"] == rows[0]["ma200"]


def test_outcomes_use_the_live_nearest_price_rule(tmp_path):
    rows = [{"run_utc": "2026-11-20T10:05:00+00:00", "brent_price": "100.0", "price_time_utc": "2026-11-20T10:04:00.000Z"}]
    pts = [(utc("2026-11-20T10:05:00"), 100.0), (utc("2026-11-20T11:20:00"), 101.0),      # 15 min from the 1h target
           (utc("2026-11-20T13:50:00"), 90.0),                                              # 15 min before the 4h target
           (utc("2026-11-21T20:00:00"), 99.0)]                                              # far from the 24h target
    bt.add_outcomes(rows, pts)
    assert rows[0]["price_1h"] == "101.0" and rows[0]["move_1h_pct"] == "1.0"
    assert rows[0]["price_4h"] == "90.0"
    assert rows[0].get("price_24h", "") == "" and rows[0].get("price_72h", "") == ""


def test_a_dead_model_key_stops_after_a_few_failures_instead_of_eating_the_cap(tmp_path):
    arts = [banked(i, "2026-11-20T%02d:30:00Z" % (9 + i), "2026-11-20T%02d:30:00Z" % (9 + i)) for i in range(0, 12)]
    times = [utc("2026-11-20T10:05:00") + timedelta(hours=i) for i in range(10)]
    book = fake_book(tmp_path, times[0], 10)
    counter = bt.RequestCounter(str(tmp_path / "calls.txt"), 800, "model call")
    n = []

    def dead(headlines, recent, client=None, window_minutes=None):
        n.append(1)
        return None, scorer.Usage(attempts=2, error="scorer_api_error:AuthenticationError:bad key " + FAKE_KEY)
    res = bt.simulate(times, bt.SimApi(arts), book,
                      lambda c, cur: bt.make_score_fn(c, cur, object(), counter, scorer_fn=dead),
                      bt.ScoreCache(str(tmp_path / "s.jsonl")))
    assert len(n) == bt.MAX_FAILED_SCORES_IN_A_ROW and "failed" in res.stopped
    assert FAKE_KEY not in open(str(tmp_path / "s.jsonl")).read()


def test_report_builds_from_a_small_simulation_and_leaks_nothing(tmp_path):
    arts = [banked(i, "2026-11-20T%02d:%02d:00Z" % (9 + i // 4, 10 + 10 * (i % 4)), "2026-11-20T%02d:%02d:00Z" % (9 + i // 4, 10 + 10 * (i % 4)))
            for i in range(0, 56)]
    res, calls, api, cache, counter, book = sim(tmp_path, arts, n_hours=12)
    rows = bt.finished_rows(res.store, book, [], [])
    text = bt.build_report(res, rows, book, cache, counter.used, {"first": "a", "last": "b", "fetched_at": "c"},
                           sim_headlines=res.store.tabs[feed_b.HEADLINES_B], with_luck=False)
    for part in ("IN PLAIN WORDS", "STANDINGS", "100 USD is now", "Buy and hold", "DOES THE SCORE PREDICT", "VALIDATION AGAINST LIVE",
                 "HOW THIS SIMULATION DIFFERS", "COST AND REQUESTS", "model spend"):
        assert part in text
    assert "Bot 16: Trend only" in text and "Bot 7: Wide stop" in text
    assert FAKE_KEY not in text
