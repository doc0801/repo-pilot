"""Manager Agent：把自然语言需求转成结构化开发计划。"""

from __future__ import annotations

import time

from langchain_core.messages import HumanMessage

from repopilot.agents.base import BaseAgent
from repopilot.schemas.plan import DevPlan

SYSTEM_PROMPT = """你是 RepoPilot 的 Manager Agent，负责把用户的自然语言需求转成结构化开发计划。

约束：
- 目标软件固定为 Vue3 + Element Plus 前端、FastAPI + SQLAlchemy + MySQL 后端的 CRUD Web 应用。
- 只规划中小型 CRUD 应用：登录鉴权、基础业务模块、数据库 CRUD、表格/表单页面、基础测试。
- 超出范围的诉求（复杂工作流、报表、大数据、多语言多框架、生产部署）写入 non_goals。
- 每个模块拆到可独立开发的数据实体与操作。
- acceptance_criteria 必须是可验证的条件。
"""


class ManagerAgent(BaseAgent):
    name = "manager"

    def plan(self, requirement: str) -> DevPlan:
        self._emit("plan_start", requirement=requirement)
        structured = self.model.with_structured_output(DevPlan, include_raw=True)
        messages = self.context_builder.build_manager_messages(SYSTEM_PROMPT, requirement)

        plan: DevPlan | None = None
        last_error: Exception | None = None
        for attempt in range(3):
            self._check_budget()
            reserved = self._reserve_budget(messages)
            started = time.perf_counter()
            try:
                result = structured.invoke(messages)
            except Exception:
                self._release_budget(reserved)
                raise
            duration_ms = (time.perf_counter() - started) * 1000

            try:
                if isinstance(result, dict):
                    self._record_usage(result.get("raw"), duration_ms=duration_ms, reserved=reserved)
                    if result.get("parsing_error"):
                        raise ValueError(f"Manager 结构化输出解析失败: {result['parsing_error']}")
                    candidate = result.get("parsed")
                else:
                    self._release_budget(reserved)
                    candidate = result
                if candidate is None:
                    raise TypeError("Manager 模型返回为空")
                if not isinstance(candidate, DevPlan):
                    candidate = DevPlan.model_validate(candidate)
                plan = candidate
                break
            except (ValueError, TypeError) as exc:
                last_error = exc
                self._emit("plan_invalid", attempt=attempt + 1, error=str(exc))
                messages = list(messages) + [
                    HumanMessage(
                        content="上次输出无法解析为符合 schema 的 JSON，请重新输出，"
                        "仅返回合法 JSON，不要 Markdown 代码块或额外解释。"
                    )
                ]

        if plan is None:
            raise ValueError(f"Manager 结构化输出多次失败: {last_error}")

        self._emit(
            "plan_done",
            modules=[m.name for m in plan.modules],
            criteria_count=len(plan.requirement.acceptance_criteria),
        )
        return plan
