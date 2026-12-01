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
