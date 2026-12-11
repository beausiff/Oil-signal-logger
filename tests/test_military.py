"""USNI weekly tracker parsing. The fixture is a trimmed copy of the page's own wording."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import military

UTC = timezone.utc

PAGE = [
    "These are the approximate positions of the U.S. Navy's deployed carrier strike groups as of Nov. 9, 2026.",
    "In the Mediterranean Sea",
    "Interior Communications Electrician checks equipment aboard USS Bulkeley (DDG-84) in the Mediterranean Sea, Oct. 22, 2026. US Navy photo",
    "The independently deployed guided-missile destroyers operating in the Mediterranean Sea include:",
    "In the Arabian Sea",
    "USS George Washington (CVN-73) comes alongside USNS Wally Schirra during a replenishment-at-sea evolution, Nov. 7, 2026. US Navy photo",
    "Aircraft carrier USS George Washington (CVN-73), along with embarked Carrier Air Wing (CVW) 5 and USS Shoup (DDG-86), are operating in the Arabian Sea in support of U.S. operations in the Middle East.",
    "Carrier Strike Group 5",
    "USS George Washington (CVN-73), homeported in Yokosuka, Japan.",
    "The George H.W. Bush Carrier Strike Group is operating in the Arabian Sea in support of U.S. operations in the Middle East.",
    "Carrier Strike Group 10",
    "In the Indian Ocean",
    "Aircraft carrier USS Theodore Roosevelt (CVN-71) arrived Friday and departed Monday from Singapore and was operating in the Andaman Sea, according to ship spotters.",
    "Strike Group 9 is composed of Theodore Roosevelt, Carrier Air Wing (CVW) 11, Destroyer Squadron 23 and USS Chosin (CG-65).",
    "Aircraft carrier USS Ronald Reagan (CVN-76) is operating in the Eastern Pacific. Strike Group 9 is composed of Ronald Reagan, CVW 2.",
    "USS Ronald Reagan (CVN-76), homeported at Naval Base Kitsap, Wash.",
    "Amphibious assault ship USS Boxer (LHD-4) is operating in the Indian Ocean in the vicinity of the Laccadive Sea.",
    "In the Atlantic Ocean",
    "Aircraft carrier USS Nimitz (CVN-68) returned last Monday to Norfolk, Va., according to ship spotters.",
]

NEXT = [
    "In the Arabian Sea",
    "The George H.W. Bush Carrier Strike Group is operating in the Arabian Sea in support of U.S. operations in the Middle East.",
    "In the Indian Ocean",
    "Aircraft carrier USS George Washington (CVN-73), along with embarked Carrier Air Wing (CVW) 5 has departed the U.S. 5th Fleet area of responsibility and is now operating in U.S. 7th Fleet.",
    "In the Atlantic Ocean",
    "Aircraft carrier USS Gerald R. Ford (CVN-78) is transiting the Atlantic en route to the Mediterranean Sea.",
]


def by_name(state):
    return {c["name"]: c for c in state["carriers"]}


def test_carriers_get_a_region_and_group_from_the_status_sentence():
    state = military.parse_tracker(PAGE)
    c = by_name(state)
    assert c["George Washington"]["region"] == "Arabian Sea" and c["George Washington"]["group"] == "CENTCOM"
    assert c["George H.W. Bush"]["hull"] == 77 and c["George H.W. Bush"]["group"] == "CENTCOM"      # named without a hull number
    assert c["Theodore Roosevelt"]["group"] == "elsewhere" or c["Theodore Roosevelt"]["region"] == "Andaman Sea"
    assert c["Nimitz"]["group"] == "elsewhere"
    assert state["centcom_carriers"] == ["George Washington", "George H.W. Bush"]


def test_photo_captions_and_composition_lines_are_not_status_sentences():
    state = military.parse_tracker(PAGE)
    gw = by_name(state)["George Washington"]
    assert "replenishment" not in gw["line"] and "operating in the Arabian Sea" in gw["line"]
    assert all("Strike Group 9 is composed" not in c["line"] for c in state["carriers"])


def test_a_status_sentence_glued_to_the_composition_note_still_counts():
    c = by_name(military.parse_tracker(PAGE))["Ronald Reagan"]
    assert c["region"] == "Eastern Pacific" and "composed" not in c["line"] and "homeported" not in c["line"]


def test_amphibious_ships_are_listed_with_their_region():
    state = military.parse_tracker(PAGE)
    assert [a["name"] for a in state["amphibs"]] == ["Boxer"] and state["amphibs"][0]["group"] == "Indian Ocean"


def test_a_ship_that_left_5th_fleet_is_not_in_centcom_and_a_transit_is_flagged():
    state = military.parse_tracker(NEXT)
    c = by_name(state)
    assert c["George Washington"]["group"] == "left CENTCOM"
    assert c["Gerald R. Ford"]["toward_mideast"] is True and "Gerald R. Ford" in state["toward"]
    assert state["centcom_carriers"] == ["George H.W. Bush"]


def test_changes_between_weekly_pages_name_arrivals_and_departures():
    a, b = military.parse_tracker(PAGE), military.parse_tracker(NEXT)
    changes = military.diff_states(a, b)
    assert any("George Washington" in c and "left CENTCOM" in c for c in changes)
    assert military.diff_states(None, b) == []


def test_render_tells_the_model_the_age_and_what_changed():
    b = military.parse_tracker(NEXT)
    b["changes"] = military.diff_states(military.parse_tracker(PAGE), b)
    text = military.render(b, datetime(2026, 11, 12, 12, tzinfo=UTC), "2026-11-09T14:18:38+00:00")
    assert "2.9 days old" in text and "CENTCOM area" in text and "HEADING TOWARD THE REGION" in text
    assert "Changed since the previous weekly page" in text


def test_render_without_a_state_says_it_is_headlines_only():
    text = military.render(None, datetime(2026, 11, 12, tzinfo=UTC), status="usni_failed(HTTPError)")
    assert "unavailable" in text and "headlines only" in text


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def post(day, gmt, slug="usni-news-fleet-and-marine-tracker-nov-9-2026", lines=PAGE):
    return {"date": day, "date_gmt": gmt, "link": "https://news.usni.org/2026/11/09/%s" % slug,
            "title": {"rendered": "USNI News Fleet &amp; Marine Tracker: Nov. 9, 2026"},
            "content": {"rendered": "".join("<p>%s</p>" % ln for ln in lines)}}


def test_fetch_pages_uses_gmt_dates_and_keeps_only_tracker_posts_oldest_first():
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append((url, params))
        return FakeResponse(200, [
            post("2026-11-09T14:18:38", "2026-11-09T19:18:38"),
            {"date": "2026-11-06T09:04:35", "date_gmt": "2026-11-06T14:04:35", "link": "https://news.usni.org/2026/11/06/a-carrier-story",
             "title": {"rendered": "x"}, "content": {"rendered": "<p>x</p>"}},
            post("2026-11-02T16:46:18", "2026-11-02T21:46:18", slug="usni-news-fleet-and-marine-tracker-nov-2-2026"),
        ])

    pages = military.fetch_pages(get, datetime(2026, 10, 14, tzinfo=UTC))
    assert len(calls) == 1 and calls[0][1]["_fields"].startswith("id,date_gmt")
    assert [p.published_utc for p in pages] == ["2026-11-02T21:46:18+00:00", "2026-11-09T19:18:38+00:00"]
    assert "Fleet & Marine Tracker" in pages[0].title and "Aircraft carrier USS George Washington" in " ".join(pages[0].lines)


def test_fetch_pages_raises_on_a_blocked_response():
    with pytest.raises(RuntimeError, match="usni_http_403"):
        military.fetch_pages(lambda *a, **k: FakeResponse(403, []), datetime(2026, 10, 14, tzinfo=UTC))


def test_a_page_is_available_only_from_its_publication_time():
    states = [{"published_utc": "2026-11-02T21:46:18+00:00", "n": 1}, {"published_utc": "2026-11-09T19:18:38+00:00", "n": 2}]
    assert military.latest_before(states, datetime(2026, 11, 2, 21, 0, tzinfo=UTC)) is None
    assert military.latest_before(states, datetime(2026, 11, 9, 19, 0, tzinfo=UTC))["n"] == 1
    assert military.latest_before(states, datetime(2026, 11, 9, 20, 0, tzinfo=UTC))["n"] == 2


def test_state_round_trips_as_json():
    s = military.state_for_page(military.Page("2026-11-09T19:18:38+00:00", "u", "t", PAGE))
    assert json.loads(military.dumps(s)) == s
