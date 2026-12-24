"""Agent 基类：统一持有模型、事件日志、Token 预算追踪器与上下文构建器。"""

from __future__ import annotations

import json
from typing import Any

from repopilot.agents.context_builder import ContextBuilder, estimate_tokens
from repopilot.budget import TokenTracker, extract_usage_details
from repopilot.events.logger import EventLogger


class BaseAgent:
    name: str = "agent"

    def __init__(
        self,
        model: Any,
        logger: EventLogger | None = None,
        tracker: TokenTracker | None = None,
        context_builder: ContextBuilder | None = None,
    ) -> None:
        self.model = model
        self.logger = logger
        self.tracker = tracker
        self.context_builder = context_builder or ContextBuilder()

    def _emit(self, event: str, **payload: Any) -> None:
        if self.logger is not None:
            self.logger.emit(self.name, event, **payload)

    def _check_budget(self) -> None:
        if self.tracker is not None:
            self.tracker.check_budget()

    @staticmethod
    def _estimate_messages_tokens(messages: Any) -> int:
        parts: list[str] = []
        for message in messages:
            if isinstance(message, (tuple, list)) and len(message) == 2:
                parts.append(str(message[1]))
            else:
                content = getattr(message, "content", "")
                parts.append(content if isinstance(content, str) else str(content))
                tool_calls = getattr(message, "tool_calls", None)
                if tool_calls:
                    parts.append(json.dumps(tool_calls, ensure_ascii=False, default=str))
        return estimate_tokens("\n".join(parts))

    def _reserve_budget(self, messages: Any) -> int:
        if self.tracker is None:
            return 0
        estimate = self._estimate_messages_tokens(messages) + self.tracker.max_output_tokens
        return self.tracker.reserve(estimate)

    def _release_budget(self, reserved: int) -> None:
        if self.tracker is not None and reserved:
            self.tracker.release(reserved)

    def _record_usage(
        self,
        message: Any,
        *,
        duration_ms: float | None = None,
        reserved: int = 0,
    ) -> None:
        if self.tracker is None:
            return
        if message is None:
            self._release_budget(reserved)
            return
        details = extract_usage_details(message)
        self.tracker.record(
            self.name,
            details.input_tokens,
            details.output_tokens,
            duration_ms=duration_ms,
            reserved=reserved,
            cache_read_tokens=details.cache_read_tokens,
            cache_write_tokens=details.cache_write_tokens,
            cache_miss_tokens=details.cache_miss_tokens,
            cache_reported=details.cache_reported,
        )
