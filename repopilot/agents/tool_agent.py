"""基于 Skills 工具循环的 Agent 基类。"""

from __future__ import annotations

import json
import time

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

    @staticmethod
    def _contract_read_guard(name: str, args: dict) -> str | None:
        if name != "read_file":
            return None
        raw = str(args.get("path") or "").replace("\\", "/")
        while raw.startswith("./"):
            raw = raw[2:]
        if raw not in {"contract/openapi.json", "contract/architecture.json"}:
            return None
        if args.get("start_line") is not None or args.get("end_line") is not None:
            return None
        return (
            "提示：当前上下文已提供完整契约摘要与架构摘要（全部字段、约束、接口、状态码与鉴权），"
            "请直接基于摘要开发，不要整文件读取。若确需核对细节，请用 read_file 指定 "
            "start_line/end_line 分段读取。"
        )

    def _run_tool_loop(self, messages: list) -> str:
        bound = self.model.bind_tools(self._tool_schemas())
        levels = {spec["name"]: spec["level"] for spec in self.registry.spec()}
        repeat_counts: dict[str, int] = {}
        for step in range(self.max_steps):
            self._check_budget()
            messages = self.context_builder.trim_tool_history(messages)
            reserved = self._reserve_budget(messages)
            started = time.perf_counter()
            try:
                ai_message = bound.invoke(messages)
            except Exception:
                self._release_budget(reserved)
                raise
            self._record_usage(
                ai_message,
                duration_ms=(time.perf_counter() - started) * 1000,
                reserved=reserved,
            )
            messages.append(ai_message)
            tool_calls = getattr(ai_message, "tool_calls", None) or []
            if not tool_calls:
                content = ai_message.content
                return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)

            for call in tool_calls:
                name = call["name"]
                args = call.get("args") or {}
                level = levels.get(name, "UNKNOWN")
                self._emit(
                    "tool_call",
                    step=step,
                    skill=name,
                    level=level,
                    path=args.get("path"),
                )
                signature = json.dumps(
                    {"name": name, "args": args}, sort_keys=True, ensure_ascii=False, default=str
                )
                repeat_counts[signature] = repeat_counts.get(signature, 0) + 1
                if repeat_counts[signature] > 5:
                    content = (
                        "错误: 检测到重复调用相同工具与参数，请改变策略"
                        "（如使用 read_file 的 start_line/end_line 分段读取，或基于已有信息继续）"
                    )
                    self._emit(
                        "tool_result",
                        step=step,
                        skill=name,
                        level=level,
                        ok=False,
                        duration_ms=0.0,
                        chars=len(content),
                    )
                    messages.append(ToolMessage(content=content, tool_call_id=call["id"]))
                    continue
                started = time.perf_counter()
                ok = True
                contract_read_guard = self._contract_read_guard(name, args)
                if contract_read_guard is not None:
                    content = contract_read_guard
                    ok = False
                else:
                    try:
                        result = self.registry.invoke(name, **args)
                        content = (
                            result
                            if isinstance(result, str)
                            else json.dumps(result, ensure_ascii=False)
                        )
                        content = self.context_builder.truncate_tool_output(content)
                    except SkillError as exc:
                        ok = False
                        content = f"错误: {exc}"
                duration_ms = (time.perf_counter() - started) * 1000
                self._emit(
                    "tool_result",
                    step=step,
                    skill=name,
                    level=level,
                    ok=ok,
                    duration_ms=round(duration_ms, 1),
                    chars=len(content),
                )
                messages.append(ToolMessage(content=content, tool_call_id=call["id"]))

        raise RuntimeError(f"{self.name} 工具调用超过 {self.max_steps} 步仍未完成")
