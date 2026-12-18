"""Agent 基类：统一持有模型与事件日志。"""

from __future__ import annotations

from typing import Any

from repopilot.events.logger import EventLogger


class BaseAgent:
    name: str = "agent"

    def __init__(self, model: Any, logger: EventLogger | None = None) -> None:
        self.model = model
        self.logger = logger

    def _emit(self, event: str, **payload: Any) -> None:
        if self.logger is not None:
            self.logger.emit(self.name, event, **payload)
