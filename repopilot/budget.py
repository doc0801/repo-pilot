"""运行预算：线程安全地统计 token、预留/结算预算并在超出时熔断。"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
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
    usage_path: Path | None = None
    max_output_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    by_agent: dict[str, dict[str, int]] = field(default_factory=dict)
    usage_missing: int = 0
    reserved_tokens: int = 0
    lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        with self.lock:
            if self.usage_path is not None and Path(self.usage_path).is_file():
                self._load()

    def _load(self) -> None:
        try:
            data = json.loads(Path(self.usage_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.input_tokens = int(data.get("input_tokens") or 0)
        self.output_tokens = int(data.get("output_tokens") or 0)
        self.calls = int(data.get("calls") or 0)
        self.usage_missing = int(data.get("usage_missing") or 0)
        by_agent = data.get("by_agent")
        if isinstance(by_agent, dict):
            self.by_agent = {
                str(name): {
                    "input_tokens": int(stats.get("input_tokens") or 0),
                    "output_tokens": int(stats.get("output_tokens") or 0),
                    "calls": int(stats.get("calls") or 0),
                }
                for name, stats in by_agent.items()
                if isinstance(stats, dict)
            }

    def _persist(self) -> None:
        if self.usage_path is None:
            return
        path = Path(self.usage_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(self.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def check_budget(self) -> None:
        """模型调用前检查：预算已耗尽或已被预留占满则熔断。"""
        with self.lock:
            if self.budget > 0 and self.total_tokens + self.reserved_tokens >= self.budget:
                if self.logger is not None:
                    self.logger.emit(
                        "budget",
                        "budget_exceeded",
                        used=self.total_tokens + self.reserved_tokens,
                        budget=self.budget,
                    )
                raise BudgetExceededError(self.total_tokens + self.reserved_tokens, self.budget)

    def reserve(self, estimated_tokens: int) -> int:
        """调用前预留预算，避免并行分支同时通过检查后超支。"""
        with self.lock:
            amount = max(0, int(estimated_tokens))
            projected = self.total_tokens + self.reserved_tokens + amount
            if self.budget > 0 and projected > self.budget:
                if self.logger is not None:
                    self.logger.emit(
                        "budget",
                        "budget_exceeded",
                        used=projected,
                        budget=self.budget,
                    )
                raise BudgetExceededError(projected, self.budget)
            self.reserved_tokens += amount
            return amount

    def release(self, reserved: int) -> None:
        with self.lock:
            self.reserved_tokens = max(0, self.reserved_tokens - max(0, int(reserved)))

    def record(
        self,
        node: str,
        input_tokens: int,
        output_tokens: int,
        *,
        duration_ms: float | None = None,
        reserved: int = 0,
    ) -> None:
        with self.lock:
            if reserved:
                self.reserved_tokens = max(0, self.reserved_tokens - max(0, int(reserved)))
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.calls += 1
            stats = self.by_agent.setdefault(
                node, {"input_tokens": 0, "output_tokens": 0, "calls": 0}
            )
            stats["input_tokens"] += input_tokens
            stats["output_tokens"] += output_tokens
            stats["calls"] += 1
            if input_tokens == 0 and output_tokens == 0:
                self.usage_missing += 1

            if self.logger is not None:
                payload: dict[str, Any] = {
                    "agent": node,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": self.total_tokens,
                    "budget": self.budget,
                }
                if duration_ms is not None:
                    payload["duration_ms"] = round(duration_ms, 1)
                self.logger.emit("budget", "llm_usage", **payload)
                if input_tokens == 0 and output_tokens == 0:
                    self.logger.emit("budget", "usage_missing", agent=node)
            self._persist()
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
        with self.lock:
            return {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
                "calls": self.calls,
                "budget": self.budget,
                "usage_missing": self.usage_missing,
                "by_agent": self.by_agent,
            }
