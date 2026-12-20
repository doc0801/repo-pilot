"""LangGraph 主图。

M3：START → manager → architect（校验失败可回退重试）→ approve_contract
     →（Send 并行）frontend ‖ backend → gate → approve_delivery → END
人工审批通过 interrupt 实现；传入 checkpointer 时支持中断持久化与恢复。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.gates.backend import BackendGate
from repopilot.gates.frontend import FrontendGate
from repopilot.graph.state import RepoPilotState
from repopilot.project_config import backend_stack_of, load_project_config
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.protocol import AgentPayload, ApprovalDecision, ArtifactRef, GateFeedback
from repopilot.workspace.git import commit_all
from repopilot.workspace.manifest import build_manifest


def build_graph(
    manager: ManagerAgent,
    architect: ArchitectAgent,
    frontend: FrontendAgent,
    backend: BackendAgent,
    frontend_gate: FrontendGate,
    backend_gate: BackendGate,
    *,
    max_attempts: int = 3,
    max_rounds: int = 5,
    max_architect_attempts: int = 2,
    checkpointer=None,
):
    workspace = architect.workspace
    logger = architect.logger

    def _emit(node: str, event: str, **payload) -> None:
        if logger is not None:
            logger.emit(node, event, **payload)

    def _commit(message: str) -> None:
        sha = commit_all(workspace, message)
        if sha:
            _emit("git", "commit", sha=sha, message=message)

    def _normalize_decision(raw, approval_id: str = "") -> ApprovalDecision:
        if isinstance(raw, ApprovalDecision):
            decision = raw
        elif isinstance(raw, dict):
            decision = ApprovalDecision(
                approved=bool(raw.get("approved")),
                comment=str(raw.get("comment") or ""),
                reviewer=str(raw.get("reviewer") or "cli-user"),
            )
        else:
            decision = ApprovalDecision(approved=bool(raw))
        if approval_id and not decision.approval_id:
            decision.approval_id = approval_id
        return decision

    def _emit_unique(event: str, *, dedup_key: str, **payload) -> None:
        if logger is not None:
            logger.emit_unique("approval", event, dedup_key=dedup_key, **payload)

    def _validate_worker_envelope(envelope: AgentPayload, expected_target: str) -> None:
        if envelope.schema_version != 1:
            raise ValueError(f"不支持的协议版本: {envelope.schema_version}")
        if envelope.target_agent != expected_target:
            raise ValueError(
                f"AgentPayload 目标不匹配: 期望 {expected_target}，实际 {envelope.target_agent}"
            )
        if envelope.task_id != f"{expected_target}.generate":
            raise ValueError(f"AgentPayload task_id 不匹配: {envelope.task_id}")
        if not envelope.run_id:
            raise ValueError("AgentPayload 缺少 run_id")
        if envelope.attempt < 1:
            raise ValueError(f"AgentPayload attempt 非法: {envelope.attempt}")
        if not envelope.artifact_refs:
            raise ValueError("AgentPayload 缺少 artifact_refs")
        contract_hash = envelope.payload.get("contract_hash")
        if contract_hash and envelope.artifact_refs[0].sha256 != contract_hash:
            raise ValueError("AgentPayload 契约引用与 payload 哈希不一致")

    def _project_config(state: RepoPilotState) -> dict:
        config = state.get("project_config")
        if config:
            return config
        return load_project_config(workspace).model_dump()

    def _contract_ref(state: RepoPilotState) -> ArtifactRef:
        contract_path = workspace / "contract" / "openapi.json"
        size = contract_path.stat().st_size if contract_path.is_file() else 0
        return ArtifactRef(
            path="contract/openapi.json",
            sha256=state.get("contract_hash") or "",
            size_bytes=size,
            producer="architect",
            version=state.get("contract_version") or "",
        )

    def _worker_payload(
        state: RepoPilotState,
        target: str,
        attempt: int,
        feedback=None,
    ) -> dict:
        payload_data = {
            "contract": state["contract"],
            "architecture": state["architecture"],
            "plan": state["plan"],
            "project_config": _project_config(state),
            "contract_version": state.get("contract_version"),
            "contract_hash": state.get("contract_hash"),
        }
        if feedback is not None:
            feedback_obj = feedback.feedback if hasattr(feedback, "feedback") else feedback
            if isinstance(feedback_obj, GateFeedback):
                payload_data["feedback"] = feedback_obj.model_dump()
        envelope = AgentPayload(
            run_id=state.get("run_id", ""),
            task_id=f"{target}.generate",
            source_agent="architect",
            target_agent=target,
            payload_type="generation_request",
            payload=payload_data,
            artifact_refs=[_contract_ref(state)],
            attempt=attempt,
        )
        return envelope.model_dump()

    def manager_node(state: RepoPilotState) -> dict:
        config = _project_config(state)
        plan = manager.plan(state["requirement"], project_config=config)
        return {"plan": plan.model_dump(), "project_config": config}

    def architect_node(state: RepoPilotState) -> dict:
        attempts = state.get("architect_attempts", 0) + 1
        config = _project_config(state)
        try:
            architecture, contract = architect.design(
                DevPlan.model_validate(state["plan"]),
                feedback=state.get("architect_error"),
                project_config=config,
            )
        except ValueError as exc:
            _emit("architect", "design_failed", attempt=attempts, error=str(exc))
            update: dict = {"architect_attempts": attempts, "architect_error": str(exc)}
            if attempts >= max_architect_attempts:
                update["status"] = "failed"
                update["failure_reason"] = "architect_failed"
            return update

        contract_path = workspace / "contract" / "openapi.json"
        contract_hash = hashlib.sha256(contract_path.read_bytes()).hexdigest()
        contract_version = f"v1-{contract_hash[:8]}"
        meta = {
            "version": contract_version,
            "sha256": contract_hash,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        (workspace / "contract" / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        _commit(f"contract: {len(architecture.endpoints)} endpoints")
        return {
            "architecture": architecture.model_dump(),
            "contract": contract,
            "contract_version": contract_version,
            "contract_hash": contract_hash,
            "architect_attempts": attempts,
            "architect_error": None,
        }

    def after_architect(state: RepoPilotState):
        if state.get("architecture") is None:
            if state.get("architect_attempts", 0) < max_architect_attempts:
                return "retry"
            return "failed"
        return "approve"

    def approve_contract_node(state: RepoPilotState) -> dict:
        approval_id = f"{state.get('run_id', '')}:contract"
        if state.get("auto_approve"):
            decision = ApprovalDecision(
                approved=True, reviewer="auto-approve", approval_id=approval_id
            )
            _emit_unique(
                "approval_skipped",
                dedup_key=f"{approval_id}:skipped",
                kind="contract",
                decision_id=decision.decision_id,
            )
            return {
                "contract_approved": True,
                "contract_approval": decision.model_dump(),
            }

        architecture = ArchitectOutput.model_validate(state["architecture"])
        payload = {
            "type": "contract_approval",
            "approval_id": approval_id,
            "run_id": state.get("run_id", ""),
            "summary": architecture.summary,
            "entities": [entity.name for entity in architecture.entities],
            "endpoints": [
                {
                    "method": endpoint.method,
                    "path": endpoint.path,
                    "auth_required": endpoint.auth_required,
                }
                for endpoint in architecture.endpoints
            ],
            "frontend_pages": [
                {"name": page.name, "route": page.route} for page in architecture.frontend_pages
            ],
            "contract_path": str(workspace / "contract" / "openapi.json"),
            "contract_version": state.get("contract_version"),
            "contract_hash": state.get("contract_hash"),
        }
        _emit_unique(
            "approval_required",
            dedup_key=f"{approval_id}:required",
            kind="contract",
            approval_id=approval_id,
            endpoints=len(payload["endpoints"]),
            contract_version=state.get("contract_version"),
        )
        raw = interrupt(payload)
        decision = _normalize_decision(raw, approval_id)
        _emit_unique(
            "approval_decided",
            dedup_key=f"{approval_id}:decided",
            kind="contract",
            approval_id=approval_id,
            approved=decision.approved,
            reviewer=decision.reviewer,
            decision_id=decision.decision_id,
            comment=decision.comment,
        )
        update = {
            "contract_approved": decision.approved,
            "contract_approval": decision.model_dump(),
        }
        if not decision.approved:
            update["status"] = "rejected"
            update["failure_reason"] = "contract_rejected"
        return update

    def after_contract_approval(state: RepoPilotState):
        if not state.get("contract_approved"):
            return "rejected"
        return [
            Send("frontend", _worker_payload(state, "frontend", 1)),
            Send("backend", _worker_payload(state, "backend", 1)),
        ]

    def _feedback_from_payload(data: dict):
        feedback_data = data.get("feedback")
        if not feedback_data:
            return None
        return GateFeedback.model_validate(feedback_data)

    def frontend_node(payload: dict) -> dict:
        envelope = AgentPayload.model_validate(payload)
        _validate_worker_envelope(envelope, "frontend")
        data = envelope.payload
        summary = frontend.generate(
            ArchitectOutput.model_validate(data["architecture"]),
            data["contract"],
            feedback=_feedback_from_payload(data),
        )
        manifest = build_manifest(
            workspace,
            "frontend",
            "frontend",
            run_id=envelope.run_id,
            attempt=envelope.attempt,
            contract_version=str(data.get("contract_version") or ""),
        )
        return {
            "frontend_result": summary,
            "frontend_attempts": envelope.attempt,
            "frontend_manifest": manifest,
        }

    def backend_node(payload: dict) -> dict:
        envelope = AgentPayload.model_validate(payload)
        _validate_worker_envelope(envelope, "backend")
        data = envelope.payload
        summary = backend.generate(
            ArchitectOutput.model_validate(data["architecture"]),
            data["contract"],
            feedback=_feedback_from_payload(data),
            project_config=data.get("project_config"),
        )
        manifest = build_manifest(
            workspace,
            "backend",
            "backend",
            run_id=envelope.run_id,
            attempt=envelope.attempt,
            contract_version=str(data.get("contract_version") or ""),
        )
        return {
            "backend_result": summary,
            "backend_attempts": envelope.attempt,
            "backend_manifest": manifest,
        }

    def gate_node(state: RepoPilotState) -> dict:
        f_attempts = state.get("frontend_attempts", 0)
        b_attempts = state.get("backend_attempts", 0)
        previous_frontend = state.get("frontend_gate")
        if previous_frontend is not None and previous_frontend.passed:
            fg = previous_frontend
        else:
            fg = frontend_gate.run(
                attempt=f_attempts,
                expected_contract_hash=state.get("contract_hash"),
                manifest_path=state.get("frontend_manifest"),
            )

        previous_backend = state.get("backend_gate")
        if previous_backend is not None and previous_backend.passed:
            bg = previous_backend
        else:
            bg = backend_gate.run(
                attempt=b_attempts,
                expected_contract_hash=state.get("contract_hash"),
                manifest_path=state.get("backend_manifest"),
            )

        rounds = state.get("attempts", 0) + 1
        frontend_exhausted = not fg.passed and f_attempts >= max_attempts
        backend_exhausted = not bg.passed and b_attempts >= max_attempts
        rounds_exhausted = rounds >= max_rounds
        contract_mismatch = any(
            gate_result is not None
            and getattr(gate_result, "feedback", None) is not None
            and gate_result.feedback.failure_code == "CONTRACT_VERSION_MISMATCH"
            for gate_result in (fg, bg)
        )

        reason: str | None = None
        if contract_mismatch:
            status, reason = "failed", "contract_version_mismatch"
        elif fg.passed and bg.passed:
            status = "done"
        elif frontend_exhausted and backend_exhausted:
            status, reason = "failed", "frontend_and_backend_attempts_exhausted"
        elif frontend_exhausted:
            status, reason = "failed", "frontend_attempts_exhausted"
        elif backend_exhausted:
            status, reason = "failed", "backend_attempts_exhausted"
        elif rounds_exhausted:
            status, reason = "failed", "max_rounds_exceeded"
        else:
            status = "running"

        _commit(f"round {rounds}: frontend + backend")
        if reason:
            _emit("gate", "gate_failed", reason=reason, rounds=rounds)
        return {
            "frontend_gate": fg,
            "backend_gate": bg,
            "status": status,
            "failure_reason": reason,
            "attempts": rounds,
        }

    def route_after_gate(state: RepoPilotState):
        if state["status"] == "done":
            return "approve"
        if state["status"] == "failed":
            return "failed"

        sends = []
        if not state["frontend_gate"].passed:
            sends.append(
                Send(
                    "frontend",
                    _worker_payload(
                        state,
                        "frontend",
                        state["frontend_attempts"] + 1,
                        feedback=state["frontend_gate"],
                    ),
                )
            )
        if not state["backend_gate"].passed:
            sends.append(
                Send(
                    "backend",
                    _worker_payload(
                        state,
                        "backend",
                        state["backend_attempts"] + 1,
                        feedback=state["backend_gate"],
                    ),
                )
            )
        return sends

    def approve_delivery_node(state: RepoPilotState) -> dict:
        approval_id = f"{state.get('run_id', '')}:delivery"
        if state.get("auto_approve"):
            decision = ApprovalDecision(
                approved=True, reviewer="auto-approve", approval_id=approval_id
            )
            _emit_unique(
                "approval_skipped",
                dedup_key=f"{approval_id}:skipped",
                kind="delivery",
                decision_id=decision.decision_id,
            )
            return {
                "delivery_approved": True,
                "delivery_approval": decision.model_dump(),
            }

        fg = state["frontend_gate"]
        bg = state["backend_gate"]
        payload = {
            "type": "delivery_approval",
            "approval_id": approval_id,
            "run_id": state.get("run_id", ""),
            "backend_stack": backend_stack_of(state.get("project_config")),
            "workspace": str(workspace),
            "contract_version": state.get("contract_version"),
            "frontend": {
                "passed": fg.passed,
                "build_ok": fg.build_ok,
                "api_ok": fg.api_ok,
            },
            "backend": {
                "passed": bg.passed,
                "pytest_ok": bg.pytest_ok,
                "contract_ok": bg.contract_ok,
            },
            "attempts": state.get("attempts", 0),
        }
        _emit_unique(
            "approval_required",
            dedup_key=f"{approval_id}:required",
            kind="delivery",
            approval_id=approval_id,
            attempts=payload["attempts"],
            contract_version=state.get("contract_version"),
        )
        raw = interrupt(payload)
        decision = _normalize_decision(raw, approval_id)
        _emit_unique(
            "approval_decided",
            dedup_key=f"{approval_id}:decided",
            kind="delivery",
            approval_id=approval_id,
            approved=decision.approved,
            reviewer=decision.reviewer,
            decision_id=decision.decision_id,
            comment=decision.comment,
        )
        update = {
            "delivery_approved": decision.approved,
            "delivery_approval": decision.model_dump(),
        }
        if not decision.approved:
            update["status"] = "rejected"
            update["failure_reason"] = "delivery_rejected"
        return update

    builder = StateGraph(RepoPilotState)
    builder.add_node("manager", manager_node)
    builder.add_node("architect", architect_node)
    builder.add_node("approve_contract", approve_contract_node)
    builder.add_node("frontend", frontend_node)
    builder.add_node("backend", backend_node)
    builder.add_node("gate", gate_node)
    builder.add_node("approve_delivery", approve_delivery_node)
    builder.add_edge(START, "manager")
    builder.add_edge("manager", "architect")
    builder.add_conditional_edges(
        "architect",
        after_architect,
        {"approve": "approve_contract", "retry": "architect", "failed": END},
    )
    builder.add_conditional_edges(
        "approve_contract",
        after_contract_approval,
        {"rejected": END},
    )
    builder.add_edge("frontend", "gate")
    builder.add_edge("backend", "gate")
    builder.add_conditional_edges(
        "gate",
        route_after_gate,
        {"approve": "approve_delivery", "failed": END},
    )
    builder.add_edge("approve_delivery", END)
    return builder.compile(checkpointer=checkpointer)
