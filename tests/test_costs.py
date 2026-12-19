from repopilot.config import Settings
from repopilot.costs import estimate_cost


def test_estimate_cost_returns_none_when_prices_unset():
    settings = Settings(_env_file=None)
    assert estimate_cost({"input_tokens": 1000, "output_tokens": 500}, settings) is None


def test_estimate_cost_calculates_from_prices(monkeypatch):
    monkeypatch.setenv("REPOPILOT_PRICE_INPUT_PER_M", "2")
    monkeypatch.setenv("REPOPILOT_PRICE_OUTPUT_PER_M", "8")
    settings = Settings(_env_file=None)

    cost = estimate_cost({"input_tokens": 1_000_000, "output_tokens": 500_000}, settings)

    assert cost == 6.0
