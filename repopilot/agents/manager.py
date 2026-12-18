"""Manager Agent：把自然语言需求转成结构化开发计划。"""

from __future__ import annotations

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
        structured = self.model.with_structured_output(DevPlan)
        plan = structured.invoke([("system", SYSTEM_PROMPT), ("human", requirement)])
        if not isinstance(plan, DevPlan):
            raise TypeError(f"模型返回的不是 DevPlan: {type(plan)!r}")
        self._emit(
            "plan_done",
            modules=[m.name for m in plan.modules],
            criteria_count=len(plan.requirement.acceptance_criteria),
        )
        return plan
