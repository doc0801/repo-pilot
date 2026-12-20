"""LangGraph 共享状态定义。

约定：产物落盘，State 只保存可序列化的路径、摘要、状态与指标；
并行分支各自写独立字段，不共享同一 key。
"""

from typing import Any, TypedDict

from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult


class RepoPilotState(TypedDict, total=False):
    requirement: str
    run_id: str
    project_config: dict[str, Any] | None
    plan: dict[str, Any] | None
    architecture: dict[str, Any] | None
    contract: dict[str, Any] | None
    contract_version: str | None
    contract_hash: str | None

    auto_approve: bool
    contract_approved: bool | None
    delivery_approved: bool | None
    contract_approval: dict[str, Any] | None
    delivery_approval: dict[str, Any] | None

    architect_attempts: int
    architect_error: str | None

    # 并行分支各自的结果与门禁，互不覆盖
    frontend_result: str | None
    backend_result: str | None
    frontend_gate: FrontendGateResult | None
    backend_gate: GateResult | None
    frontend_attempts: int
    backend_attempts: int
    frontend_manifest: str | None
    backend_manifest: str | None

    attempts: int  # 全局已执行的门禁轮次
    token_usage: dict[str, Any] | None
    status: str  # running | done | failed | rejected
    failure_reason: str | None

    # Revision（增量修订）模式
    project_run_id: str | None
    revision_id: str | None
    base_revision: str | None
    user_request: str | None
    revision_plan: dict[str, Any] | None
    revision_scope: str | None
    active_frontend: bool
    active_backend: bool
