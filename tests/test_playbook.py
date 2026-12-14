"""The precedent playbook: parsing, keyword matching and the point in time rule."""
from datetime import datetime, timezone

from src import playbook

UTC = timezone.utc


def test_the_committed_playbook_parses_and_has_the_named_history():
    eps = {e.id: e for e in playbook.load()}
    for pid in ("abqaiq-2019", "soleimani-2020", "russia-invasion-2022", "opec-surprise-cut-2023", "iran-israel-april-2024",
                "israel-iran-june-2025", "tanker-attacks-2019", "war-powers-votes-2020"):
        assert pid in eps, pid
        assert eps[pid].fields["Lesson"] and eps[pid].fields["Brent"] and eps[pid].fields["Certainty"]
    own = [e for e in eps.values() if e.id.startswith("own-")]
    assert own and all(e.known for e in own)
    assert any(e.id == "own-2026120711-bull" for e in own) and any(e.id == "own-2026121109-bear" for e in own)


def test_no_em_dashes_in_the_playbook():
    assert chr(0x2014) not in playbook.PLAYBOOK_PATH.read_text(encoding="utf-8")


def test_keyword_match_picks_the_obvious_episodes():
    ids = [e.id for e in playbook.top_episodes("Drone attack hits Saudi Aramco Abqaiq facility, supply outage", None)]
    assert ids[0] == "abqaiq-2019" and len(ids) == 3
    ids = [e.id for e in playbook.top_episodes("OPEC+ announces surprise output cut", None)]
    assert ids[0].startswith("opec")
    ids = [e.id for e in playbook.top_episodes("House war powers vote on Iran", None)]
    assert "war-powers-votes-2020" in ids


def test_a_query_with_no_match_still_returns_three_and_a_dated_own_episode_stays_hidden_until_known():
    eps = playbook.load()
    assert len(playbook.top_episodes("zzzz qqqq", None, 3, eps)) == 3
    early = datetime(2026, 11, 5, tzinfo=UTC)
    hidden = [e.id for e in playbook.top_episodes("Brent tops 92 after fresh incidents in the Strait of Hormuz", early, 5, eps)]
    assert "own-2026120711-bull" not in hidden
    late = datetime(2026, 12, 14, 12, tzinfo=UTC)
    shown = [e.id for e in playbook.top_episodes("Brent tops 92 after fresh incidents in the Strait of Hormuz tanker", late, 6, eps)]
    assert any(i.startswith("own-") for i in shown)


def test_an_own_episode_is_not_shown_one_second_before_its_known_time():
    ep = playbook.Episode(id="own-x", date="2026-11-01", tags=["tanker"], known="2026-11-04T10:00:00+00:00",
                          fields={"Event": "tanker", "Lesson": "l", "Brent": "b", "Certainty": "c"})
    before = datetime(2026, 11, 4, 9, 59, 59, tzinfo=UTC)
    after = datetime(2026, 11, 4, 10, 0, 0, tzinfo=UTC)
    assert [e.id for e in playbook.top_episodes("tanker attack", before, 1, [ep])] == []
    assert [e.id for e in playbook.top_episodes("tanker attack", after, 1, [ep])] == ["own-x"]
