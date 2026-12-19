"""成本估算：按配置的每百万 token 单价计算。"""

from __future__ import annotations

from typing import Any

from repopilot.config import Settings


def estimate_cost(snapshot: dict[str, Any], settings: Settings) -> float | None:
    """按 input/output token 单价估算成本；未配置单价时返回 None。"""
    price_input = settings.price_input_per_m
    price_output = settings.price_output_per_m
    if price_input <= 0 and price_output <= 0:
        return None
    input_tokens = int(snapshot.get("input_tokens") or 0)
    output_tokens = int(snapshot.get("output_tokens") or 0)
    cost = input_tokens / 1_000_000 * price_input + output_tokens / 1_000_000 * price_output
    return round(cost, 6)
