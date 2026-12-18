"""LangGraph 共享状态定义。

约定：产物落盘，State 只保存路径、摘要、状态与指标；
并行分支各自写独立字段，不共享同一 key。
"""

from typing import Any, TypedDict

from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan


class RepoPilotState(TypedDict, total=False):
    requirement: str
    run_id: str
    plan: DevPlan | None
    architecture: ArchitectOutput | None
    contract: dict[str, Any] | None

    # 并行分支各自的结果与门禁，互不覆盖
    frontend_result: str | None
    backend_result: str | None
    frontend_gate: FrontendGateResult | None
    backend_gate: GateResult | None
    frontend_attempts: int
    backend_attempts: int

    attempts: int
    status: str  # running | done | failed
