"""Manager Agent：把自然语言需求转成结构化开发计划。"""

from __future__ import annotations

import time

from langchain_core.messages import HumanMessage

from repopilot.agents.base import BaseAgent
from repopilot.project_config import backend_stack_of
from repopilot.revision.context import normalize_revision_plan
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.revision import RevisionPlan

SYSTEM_PROMPT = """你是 RepoPilot 的 Manager Agent，负责把用户的自然语言需求转成结构化开发计划。

约束：
- 目标软件是前后端分离的 CRUD Web 应用，具体技术栈以下方提供的 Project Config 为准（未提供时默认为 Vue3 + Element Plus 前端、FastAPI + SQLAlchemy + MySQL 后端）。
- 只规划中小型 CRUD 应用：登录鉴权、基础业务模块、数据库 CRUD、表格/表单页面、基础测试。
- 超出范围的诉求（复杂工作流、报表、大数据、多语言多框架、生产部署）写入 non_goals。
- 每个模块拆到可独立开发的数据实体与操作。
- acceptance_criteria 必须是可验证的条件。
"""


REVISION_SYSTEM_PROMPT = """你是 RepoPilot 的 Manager Agent（增量修订模式），负责根据已有项目的真实情况判断用户修改需求的影响范围，并输出结构化 RevisionPlan。

scope 判断规则（必须结合项目事实，不能只看用户文本里的关键词）：
- frontend：只影响页面布局、交互、样式或已有接口的调用方式，现有后端接口与数据结构足够。
- backend：只影响后端内部逻辑（如查询筛选、业务规则），API 契约的路径/参数/响应字段不变。
- both：页面与后端逻辑都需要变化，但不涉及契约字段/数据库模型变化。
- architect：涉及数据库模型/表结构、API 路径/参数/响应字段/鉴权约定、认证机制等，需要 Architect 先更新契约或数据模型。
- 如果 contract_change 或 database_change 为 true，scope 必须是 architect。
- affected_files 只能从提供的项目文件清单中选择真实存在的相对路径；不确定时留空并说明。
- risk_level=high 或 confidence<0.6 时应升级为 architect。
- 验收条件必须可验证；required_agents 按 scope 填写。
- 当前项目技术栈固定，修订中不能更换后端技术栈；如果用户需求是迁移技术栈，将 stack_change_required 设为 true 并在 reason 中说明。
"""


class ManagerAgent(BaseAgent):
    name = "manager"

    def plan_revision(
        self,
        project_context: dict,
        user_request: str,
        *,
        base_revision: str = "initial",
    ) -> RevisionPlan:
        self._emit(
            "revision_plan_start",
            project_run_id=project_context.get("run_id", ""),
            base_revision=base_revision,
        )
        structured = self.model.with_structured_output(RevisionPlan, include_raw=True)
        messages = self.context_builder.build_revision_manager_messages(
            REVISION_SYSTEM_PROMPT, project_context, user_request
        )
        plan: RevisionPlan | None = None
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
                if isinstance(result, dict) and ("raw" in result or "parsed" in result):
                    self._record_usage(result.get("raw"), duration_ms=duration_ms, reserved=reserved)
                    if result.get("parsing_error"):
                        raise ValueError(
                            f"Manager RevisionPlan 解析失败: {result['parsing_error']}"
                        )
                    candidate = result.get("parsed")
                else:
                    self._release_budget(reserved)
                    candidate = result
                if candidate is None:
                    raise TypeError("Manager 模型返回为空")
                if not isinstance(candidate, RevisionPlan):
                    candidate = RevisionPlan.model_validate(candidate)
                plan = candidate
                break
            except (ValueError, TypeError) as exc:
                last_error = exc
                self._emit("revision_plan_invalid", attempt=attempt + 1, error=str(exc))
                messages = list(messages) + [
                    HumanMessage(
                        content="上次输出无法解析为符合 RevisionPlan schema 的 JSON，请重新输出，"
                        "仅返回合法 JSON，不要 Markdown 代码块或额外解释。"
                    )
                ]

        if plan is None:
            raise ValueError(f"Manager RevisionPlan 结构化输出多次失败: {last_error}")

        plan.base_revision = base_revision
        if not plan.user_request:
            plan.user_request = user_request
        plan, notes = normalize_revision_plan(plan, project_context)
        for note in notes:
            self._emit("revision_plan_adjusted", note=note)
        self._emit(
            "revision_plan_done",
            scope=plan.scope,
            contract_change=plan.contract_change,
            database_change=plan.database_change,
            affected_files=len(plan.affected_files),
            confidence=plan.confidence,
        )
        return plan

    def plan(self, requirement: str, project_config=None) -> DevPlan:
        self._emit(
            "plan_start",
            requirement=requirement,
            backend_stack=backend_stack_of(project_config),
        )
        structured = self.model.with_structured_output(DevPlan, include_raw=True)
        messages = self.context_builder.build_manager_messages(
            SYSTEM_PROMPT, requirement, project_config=project_config
        )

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
