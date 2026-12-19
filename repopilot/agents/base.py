"""Agent 基类：统一持有模型、事件日志与 Token 预算追踪器。"""

from __future__ import annotations

from typing import Any

from repopilot.budget import TokenTracker, extract_usage
from repopilot.events.logger import EventLogger


class BaseAgent:
    name: str = "agent"

    def __init__(
        self,
        model: Any,
        logger: EventLogger | None = None,
        tracker: TokenTracker | None = None,
    ) -> None:
        self.model = model
        self.logger = logger
        self.tracker = tracker

    def _emit(self, event: str, **payload: Any) -> None:
        if self.logger is not None:
            self.logger.emit(self.name, event, **payload)

    def _record_usage(self, message: Any) -> None:
        if self.tracker is None or message is None:
            return
        input_tokens, output_tokens = extract_usage(message)
        self.tracker.record(self.name, input_tokens, output_tokens)
