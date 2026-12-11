from datetime import datetime, timedelta, timezone

from src import trend

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, 5, tzinfo=UTC)


def rows(prices, step_h=6, score=lambda i: 2, start=None):
    start = start or NOW - timedelta(hours=step_h * len(prices))
    return [{"run_utc": (start + timedelta(hours=step_h * i)).isoformat(), "brent_price": str(p), "score": str(score(i)),
             "key_headlines": "Lead %d | second" % i} for i, p in enumerate(prices)]


def test_the_summary_gives_price_changes_scores_and_days():
    prices = [100 - i * 0.5 for i in range(32)]               # eight days of a slow fall
    text = trend.summarise(rows(prices), NOW)
    assert "Brent 84.50" in text and "24h -" in text and "7d -" in text
    assert "mean +2.0" in text and "By UTC day" in text and "Lead" in text


def test_rows_at_or_after_now_are_never_read():
    base = rows([100, 100, 100, 100])
    future = [{"run_utc": (NOW + timedelta(hours=1)).isoformat(), "brent_price": "50", "score": "9", "key_headlines": "Future | x"}]
    assert trend.summarise(base + future, NOW) == trend.summarise(base, NOW)
    assert "50.00" not in trend.summarise(base + future, NOW)
    assert trend.price_path(base + future, NOW) == trend.price_path(base, NOW)


def test_no_rows_is_said_plainly():
    assert "no trend" in trend.summarise([], NOW)
    assert trend.price_path([], NOW) == "(no price)"


def test_escalatory_news_against_a_falling_price_is_called_out():
    prices = [100 - i * 0.6 for i in range(28)]
    assert "leaned escalatory while the price fell" in trend.summarise(rows(prices, score=lambda i: 3), NOW)
    assert "leaned easing while the price rose" in trend.summarise(rows([90 + i * 0.6 for i in range(28)], score=lambda i: -3), NOW)


def test_price_path_uses_fixed_look_backs_and_the_current_price():
    prices = [100.0] * 20 + [110.0]
    text = trend.price_path(rows(prices, step_h=1), NOW, price_now=112.0)
    assert text.startswith("now 112.00") and "1h ago" in text and "24h range" in text and "112.00" in text
