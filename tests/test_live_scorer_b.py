"""The live position is Bot 1 and trades on the scorer Bot 1 reads (scorer B since
2026-12-02), so the OANDA demo mirror follows the leaderboard's Bot 1."""
from src import config, main
from src.sheets import SIGNALS
from tests.test_scorer_b import wire_b
from tests.test_main import fake_headline, wire_news, wire_price, wire_score, wired  # noqa: F401


def _live_b(monkeypatch):
    monkeypatch.setattr(config, "LIVE_DECISION_SCORER", "B")


def test_the_live_decision_follows_scorer_b(wired, monkeypatch):
    _live_b(monkeypatch)
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 2, confidence="low")
    wire_b(monkeypatch, score=7)
    assert main.run() == 0
    row = wired.records(SIGNALS)[0]
    assert row["action"] == "buy" and row["score"] == 2 and row["score_b2"] == 7
    assert "decision_scorer=B" in row["notes"]


def test_scorer_a_alone_cannot_trade_the_live_position(wired, monkeypatch):
    _live_b(monkeypatch)
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)
    wire_b(monkeypatch, score=1, confidence="low")
    assert main.run() == 0
    assert wired.records(SIGNALS)[0]["action"] == "flat"


def test_a_blank_scorer_b_is_no_signal(wired, monkeypatch):
    _live_b(monkeypatch)
    wire_news(monkeypatch, [fake_headline()])
    wire_price(monkeypatch, 80.0)
    wire_score(monkeypatch, 8)
    wire_b(monkeypatch, fail=True)
    main.run()
    assert wired.records(SIGNALS)[0]["action"] == "error"
