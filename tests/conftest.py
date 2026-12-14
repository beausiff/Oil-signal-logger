"""No test may touch the network through the context feeds.

src/main.py gathers market context on every run (src/context.py). Without this,
each test that calls main.run would make real FRED, EIA and CFTC requests. Every
feed is made to fail instantly instead; tests/test_context.py swaps in its own.
"""

import pytest

from src import context


@pytest.fixture(autouse=True)
def offline_context(monkeypatch):
    def offline(now_utc, budget_seconds=context.TOTAL_BUDGET_SECONDS):
        return {name: context.FeedResult(False, None, "offline_in_tests")
                for name in context.feed_jobs(now_utc)}

    offline.real = context.fetch_all  # for the one test of the real thing
    monkeypatch.setattr(context, "fetch_all", offline)


@pytest.fixture(autouse=True)
def offline_scorer_b(monkeypatch):
    """The extra scorer B call (src/main.py) must never reach the network from a test.
    A test that wants scorer B patches scorer.score_news_b itself."""
    from src import config, scorer

    monkeypatch.setattr(config, "SCORER_B_ENABLED", True)    # the switch itself is tested on its own
    # Rule tests predate the live switch to scorer B and wire scorer A; the switch
    # has its own tests in tests/test_live_scorer_b.py.
    monkeypatch.setattr(config, "LIVE_DECISION_SCORER", "A")

    def unavailable(headlines, recent_signals, client=None, window_minutes=None):
        return None, scorer.Usage(error="offline_in_tests")

    unavailable.real = scorer.score_news_b      # for the test of the real thing
    monkeypatch.setattr(scorer, "score_news_b", unavailable)


@pytest.fixture(autouse=True)
def offline_bot17(monkeypatch):
    """Bot 17 (src/anticipation.py) makes model calls and one USNI request. Off in every test
    that runs main.run; tests/test_live_bot17.py switches it on with fakes."""
    from src import config

    monkeypatch.setattr(config, "BOT17_ENABLED", False)


@pytest.fixture(autouse=True)
def offline_bot18(monkeypatch):
    """Bot 18 (src/edge18.py) makes model calls. Off in every test that runs main.run;
    tests/test_live_bot18.py switches it on with fakes."""
    from src import config

    monkeypatch.setattr(config, "BOT18_ENABLED", False)


@pytest.fixture(autouse=True)
def offline_bot19(monkeypatch):
    """Bot 19 (src/panel19.py) makes model calls. Off in every test that runs main.run;
    tests/test_live_bot19.py switches it on with fakes."""
    from src import config

    monkeypatch.setattr(config, "BOT19_ENABLED", False)
