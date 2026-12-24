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


@dataclass
class UsageDetails:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_miss_tokens: int = 0
    cache_reported: bool = False


def extract_usage_details(message: Any) -> UsageDetails:
    """从 LangChain AIMessage 提取输入/输出及供应商返回的缓存命中字段。"""
    details = UsageDetails()
    if message is None:
        return details
    usage = getattr(message, "usage_metadata", None)
    if isinstance(usage, dict):
        details.input_tokens = int(usage.get("input_tokens") or 0)
        details.output_tokens = int(usage.get("output_tokens") or 0)

    metadata = getattr(message, "response_metadata", None) or {}
    token_usage = metadata.get("token_usage") or metadata.get("usage") or {}
    if not isinstance(token_usage, dict):
        token_usage = {}
    if not details.input_tokens and not details.output_tokens:
        details.input_tokens = int(token_usage.get("prompt_tokens") or 0)
        details.output_tokens = int(token_usage.get("completion_tokens") or 0)

    cache_read: int | None = None
    cache_write = 0
    cache_miss: int | None = None
    if "prompt_cache_hit_tokens" in token_usage:
        cache_read = int(token_usage.get("prompt_cache_hit_tokens") or 0)
        if "prompt_cache_miss_tokens" in token_usage:
            cache_miss = int(token_usage.get("prompt_cache_miss_tokens") or 0)
    elif "cache_read_input_tokens" in token_usage:
        cache_read = int(token_usage.get("cache_read_input_tokens") or 0)
        cache_write = int(token_usage.get("cache_creation_input_tokens") or 0)
    else:
        prompt_details = token_usage.get("prompt_tokens_details")
        if isinstance(prompt_details, dict) and "cached_tokens" in prompt_details:
            cache_read = int(prompt_details.get("cached_tokens") or 0)

    if isinstance(usage, dict):
        input_details = usage.get("input_token_details")
        if isinstance(input_details, dict):
            if "cache_read" in input_details and cache_read is None:
                cache_read = int(input_details.get("cache_read") or 0)
            if "cache_creation" in input_details and not cache_write:
                cache_write = int(input_details.get("cache_creation") or 0)

    if cache_read is not None:
        details.cache_reported = True
        details.cache_read_tokens = max(0, cache_read)
        details.cache_write_tokens = max(0, cache_write)
        if cache_miss is None:
            cache_miss = max(0, details.input_tokens - details.cache_read_tokens)
        details.cache_miss_tokens = max(0, cache_miss)
    return details


def extract_usage(message: Any) -> tuple[int, int]:
    """从 LangChain AIMessage 中提取 (input_tokens, output_tokens)。"""
    details = extract_usage_details(message)
    return details.input_tokens, details.output_tokens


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
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_miss_tokens: int = 0
    cache_reported_calls: int = 0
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
        self.cache_read_tokens = int(data.get("cache_read_tokens") or 0)
        self.cache_write_tokens = int(data.get("cache_write_tokens") or 0)
        self.cache_miss_tokens = int(data.get("cache_miss_tokens") or 0)
        self.cache_reported_calls = int(data.get("cache_reported_calls") or 0)
        by_agent = data.get("by_agent")
        if isinstance(by_agent, dict):
            self.by_agent = {
                str(name): {
                    "input_tokens": int(stats.get("input_tokens") or 0),
                    "output_tokens": int(stats.get("output_tokens") or 0),
                    "calls": int(stats.get("calls") or 0),
                    "cache_read_tokens": int(stats.get("cache_read_tokens") or 0),
                    "cache_write_tokens": int(stats.get("cache_write_tokens") or 0),
                    "cache_miss_tokens": int(stats.get("cache_miss_tokens") or 0),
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
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        cache_miss_tokens: int = 0,
        cache_reported: bool = False,
    ) -> None:
        with self.lock:
            if reserved:
                self.reserved_tokens = max(0, self.reserved_tokens - max(0, int(reserved)))
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.calls += 1
            stats = self.by_agent.setdefault(
                node,
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "calls": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "cache_miss_tokens": 0,
                },
            )
            for key in ("input_tokens", "output_tokens", "calls", "cache_read_tokens", "cache_write_tokens", "cache_miss_tokens"):
                stats.setdefault(key, 0)
            stats["input_tokens"] += input_tokens
            stats["output_tokens"] += output_tokens
            stats["calls"] += 1
            if cache_reported:
                miss = cache_miss_tokens or max(0, input_tokens - cache_read_tokens)
                self.cache_read_tokens += max(0, cache_read_tokens)
                self.cache_write_tokens += max(0, cache_write_tokens)
                self.cache_miss_tokens += max(0, miss)
                self.cache_reported_calls += 1
                stats["cache_read_tokens"] += max(0, cache_read_tokens)
                stats["cache_write_tokens"] += max(0, cache_write_tokens)
                stats["cache_miss_tokens"] += max(0, miss)
            if input_tokens == 0 and output_tokens == 0:
                self.usage_missing += 1

            if self.logger is not None:
                payload: dict[str, Any] = {
                    "agent": node,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": self.total_tokens,
                    "budget": self.budget,
                    "cache_read_tokens": cache_read_tokens if cache_reported else 0,
                    "cache_write_tokens": cache_write_tokens if cache_reported else 0,
                    "cache_miss_tokens": (
                        cache_miss_tokens or max(0, input_tokens - cache_read_tokens)
                    )
                    if cache_reported
                    else 0,
                    "cache_reported": cache_reported,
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
                "cache_read_tokens": self.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "cache_miss_tokens": self.cache_miss_tokens,
                "cache_reported_calls": self.cache_reported_calls,
                "by_agent": self.by_agent,
            }
