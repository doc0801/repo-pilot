"""运行预算：统计 token 用量并在超出预算时熔断。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from repopilot.events.logger import EventLogger


class BudgetExceededError(RuntimeError):
    def __init__(self, used: int, budget: int) -> None:
        super().__init__(f"Token 预算熔断：已使用 {used} tokens，超过预算 {budget}")
        self.used = used
        self.budget = budget


def extract_usage(message: Any) -> tuple[int, int]:
    """从 LangChain AIMessage 中提取 (input_tokens, output_tokens)。"""
    if message is None:
        return 0, 0
    usage = getattr(message, "usage_metadata", None)
    if isinstance(usage, dict):
        input_tokens = int(usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        if input_tokens or output_tokens:
            return input_tokens, output_tokens
    metadata = getattr(message, "response_metadata", None) or {}
    token_usage = metadata.get("token_usage") or metadata.get("usage") or {}
    if not isinstance(token_usage, dict):
        return 0, 0
    return (
        int(token_usage.get("prompt_tokens") or 0),
        int(token_usage.get("completion_tokens") or 0),
    )


@dataclass
class TokenTracker:
    budget: int
    logger: EventLogger | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def record(self, node: str, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.calls += 1
        if self.logger is not None:
            self.logger.emit(
                "budget",
                "llm_usage",
                agent=node,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=self.total_tokens,
                budget=self.budget,
            )
        if self.budget > 0 and self.total_tokens > self.budget:
            if self.logger is not None:
                self.logger.emit(
                    "budget",
                    "budget_exceeded",
                    used=self.total_tokens,
                    budget=self.budget,
                )
            raise BudgetExceededError(self.total_tokens, self.budget)

    def snapshot(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "calls": self.calls,
            "budget": self.budget,
        }
