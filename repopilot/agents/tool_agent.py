"""基于 Skills 工具循环的 Agent 基类。"""

from __future__ import annotations

import json

from langchain_core.messages import ToolMessage

from repopilot.agents.base import BaseAgent
from repopilot.budget import TokenTracker
from repopilot.skills.registry import SkillError, SkillRegistry


class ToolLoopAgent(BaseAgent):
    def __init__(
        self,
        model,
        registry: SkillRegistry,
        logger=None,
        max_steps: int = 60,
        tracker: TokenTracker | None = None,
    ) -> None:
        super().__init__(model, logger, tracker)
        self.registry = registry
        self.max_steps = max_steps

    def _tool_schemas(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["args_schema"],
                },
            }
            for spec in self.registry.spec()
        ]

    def _run_tool_loop(self, messages: list) -> str:
        bound = self.model.bind_tools(self._tool_schemas())
        for step in range(self.max_steps):
            ai_message = bound.invoke(messages)
            self._record_usage(ai_message)
            messages.append(ai_message)
            tool_calls = getattr(ai_message, "tool_calls", None) or []
            if not tool_calls:
                content = ai_message.content
                return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)

            for call in tool_calls:
                name = call["name"]
                args = call.get("args") or {}
                self._emit("tool_call", step=step, skill=name, path=args.get("path"))
                try:
                    result = self.registry.invoke(name, **args)
                    content = (
                        result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                    )
                except SkillError as exc:
                    content = f"错误: {exc}"
                messages.append(ToolMessage(content=content, tool_call_id=call["id"]))

        raise RuntimeError(f"{self.name} 工具调用超过 {self.max_steps} 步仍未完成")
