"""LangGraph 主图。

M3：START → manager → architect（校验失败可回退重试）→ approve_contract
     →（Send 并行）frontend ‖ backend → gate → approve_delivery → END
人工审批通过 interrupt 实现；传入 checkpointer 时支持中断持久化与恢复。
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.gates.backend import BackendGate
from repopilot.gates.frontend import FrontendGate
from repopilot.graph.state import RepoPilotState
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.workspace.git import commit_all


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

    def _approval_decision(raw) -> bool:
        if isinstance(raw, dict):
            return bool(raw.get("approved"))
        return bool(raw)

    def manager_node(state: RepoPilotState) -> dict:
        plan = manager.plan(state["requirement"])
        return {"plan": plan.model_dump()}

    def architect_node(state: RepoPilotState) -> dict:
        attempts = state.get("architect_attempts", 0) + 1
        try:
            architecture, contract = architect.design(
                DevPlan.model_validate(state["plan"]),
                feedback=state.get("architect_error"),
            )
        except ValueError as exc:
            _emit("architect", "design_failed", attempt=attempts, error=str(exc))
            update: dict = {"architect_attempts": attempts, "architect_error": str(exc)}
            if attempts >= max_architect_attempts:
                update["status"] = "failed"
                update["failure_reason"] = "architect_failed"
            return update

        _commit(f"contract: {len(architecture.endpoints)} endpoints")
        return {
            "architecture": architecture.model_dump(),
            "contract": contract,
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
        if state.get("auto_approve"):
            _emit("approval", "approval_skipped", kind="contract")
            return {"contract_approved": True}

        architecture = ArchitectOutput.model_validate(state["architecture"])
        payload = {
            "type": "contract_approval",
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
        }
        _emit(
            "approval",
            "approval_required",
            kind="contract",
            endpoints=len(payload["endpoints"]),
        )
        raw = interrupt(payload)
        approved = _approval_decision(raw)
        _emit("approval", "approval_decided", kind="contract", approved=approved)
        if approved:
            return {"contract_approved": True}
        return {
            "contract_approved": False,
            "status": "rejected",
            "failure_reason": "contract_rejected",
        }

    def after_contract_approval(state: RepoPilotState):
        if not state.get("contract_approved"):
            return "rejected"
        payload = {
            "contract": state["contract"],
            "architecture": state["architecture"],
            "plan": state["plan"],
            "attempt": 1,
        }
        return [Send("frontend", payload), Send("backend", payload)]

    def frontend_node(payload: dict) -> dict:
        summary = frontend.generate(
            ArchitectOutput.model_validate(payload["architecture"]),
            payload["contract"],
            feedback=payload.get("feedback"),
        )
        return {
            "frontend_result": summary,
            "frontend_attempts": payload.get("attempt", 1),
        }

    def backend_node(payload: dict) -> dict:
        summary = backend.generate(
            ArchitectOutput.model_validate(payload["architecture"]),
            payload["contract"],
            feedback=payload.get("feedback"),
        )
        return {
            "backend_result": summary,
            "backend_attempts": payload.get("attempt", 1),
        }

    def gate_node(state: RepoPilotState) -> dict:
        previous_frontend = state.get("frontend_gate")
        if previous_frontend is not None and previous_frontend.passed:
            fg = previous_frontend
        else:
            fg = frontend_gate.run()

        previous_backend = state.get("backend_gate")
        if previous_backend is not None and previous_backend.passed:
            bg = previous_backend
        else:
            bg = backend_gate.run()

        f_attempts = state.get("frontend_attempts", 0)
        b_attempts = state.get("backend_attempts", 0)
        rounds = state.get("attempts", 0) + 1

        frontend_exhausted = not fg.passed and f_attempts >= max_attempts
        backend_exhausted = not bg.passed and b_attempts >= max_attempts
        rounds_exhausted = rounds >= max_rounds

        reason: str | None = None
        if fg.passed and bg.passed:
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

        payload = {
            "contract": state["contract"],
            "architecture": state["architecture"],
            "plan": state["plan"],
        }
        sends = []
        if not state["frontend_gate"].passed:
            sends.append(
                Send(
                    "frontend",
                    {
                        **payload,
                        "attempt": state["frontend_attempts"] + 1,
                        "feedback": state["frontend_gate"],
                    },
                )
            )
        if not state["backend_gate"].passed:
            sends.append(
                Send(
                    "backend",
                    {
                        **payload,
                        "attempt": state["backend_attempts"] + 1,
                        "feedback": state["backend_gate"],
                    },
                )
            )
        return sends

    def approve_delivery_node(state: RepoPilotState) -> dict:
        if state.get("auto_approve"):
            _emit("approval", "approval_skipped", kind="delivery")
            return {"delivery_approved": True}

        fg = state["frontend_gate"]
        bg = state["backend_gate"]
        payload = {
            "type": "delivery_approval",
            "run_id": state.get("run_id", ""),
            "workspace": str(workspace),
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
        _emit(
            "approval",
            "approval_required",
            kind="delivery",
            attempts=payload["attempts"],
        )
        raw = interrupt(payload)
        approved = _approval_decision(raw)
        _emit("approval", "approval_decided", kind="delivery", approved=approved)
        if approved:
            return {"delivery_approved": True}
        return {
            "delivery_approved": False,
            "status": "rejected",
            "failure_reason": "delivery_rejected",
        }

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
