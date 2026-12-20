"""Revision（增量修订）模式的数据模型。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

RevisionScope = Literal["frontend", "backend", "both", "architect"]
RiskLevel = Literal["low", "medium", "high"]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class RevisionPlan(BaseModel):
    """Manager 对一次修订的范围判断结果。"""

    scope: RevisionScope = Field(description="影响范围：frontend/backend/both/architect")
    user_request: str = Field(description="用户的修改需求原文")
    reason: str = Field(description="scope 判断依据，必须结合项目事实说明")
    affected_modules: list[str] = Field(default_factory=list, description="受影响的模块名称")
    affected_files: list[str] = Field(
        default_factory=list, description="预计修改的文件（工作区相对路径，必须真实存在）"
    )
    contract_change: bool = Field(default=False, description="是否需要修改 API 契约")
    database_change: bool = Field(default=False, description="是否需要修改数据库模型/迁移")
    acceptance_criteria: list[str] = Field(
        default_factory=list, description="本次修订的可验证验收条件"
    )
    risk_level: RiskLevel = Field(default="low")
    required_agents: list[str] = Field(default_factory=list)
    base_revision: str = Field(default="initial", description="本次修订依赖的项目版本")
    change_summary: str = Field(default="", description="一句话修改摘要")
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    stack_change_required: bool = Field(
        default=False, description="用户是否要求更换目标软件技术栈（修订模式不支持）"
    )


class RevisionRecord(BaseModel):
    """持久化到 revisions.json / revision_record.json 的修订记录。"""

    revision_id: str
    run_id: str
    thread_id: str
    base_revision: str = "initial"
    scope: str = ""
    user_request: str = ""
    change_summary: str = ""
    status: str = "pending"
    workspace: str = ""
    created_at: str = Field(default_factory=_now_iso)
    finished_at: str | None = None
    git_commit: str | None = None
    diff_stat: str = ""
    failure_reason: str | None = None
    token_usage: dict | None = None
    gate_result: dict | None = None
