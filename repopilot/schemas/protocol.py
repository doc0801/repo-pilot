"""跨 Agent 通信协议模型：payload 封装、门禁反馈、审批决定与产物引用。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ArtifactRef(BaseModel):
    path: str = Field(description="相对工作区根目录的路径")
    sha256: str = Field(default="", description="文件内容 SHA-256")
    size_bytes: int = Field(default=0, ge=0)
    producer: str = Field(default="", description="产出该文件的 Agent")
    version: str = Field(default="", description="产物版本（如契约版本）")


class ArtifactManifest(BaseModel):
    producer: str
    version: str = ""
    run_id: str = ""
    attempt: int = 0
    contract_version: str = ""
    created_at: str = Field(default_factory=_now_iso)
    files: list[ArtifactRef] = Field(default_factory=list)


class GateFeedback(BaseModel):
    gate_name: str
    passed: bool
    failure_code: str | None = None
    summary: str = ""
    affected_files: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    reproduction: list[str] = Field(default_factory=list)
    log_ref: str | None = None
    contract_version: str | None = None
    attempt: int = 0
    details: str = ""


class ApprovalDecision(BaseModel):
    approved: bool
    comment: str = ""
    reviewer: str = "cli-user"
    decided_at: str = Field(default_factory=_now_iso)
    decision_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    approval_id: str = ""


class AgentPayload(BaseModel):
    run_id: str
    task_id: str
    source_agent: str
    target_agent: str
    schema_version: int = 1
    payload_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[ArtifactRef] = Field(default_factory=list)
    attempt: int = 0
    created_at: str = Field(default_factory=_now_iso)
