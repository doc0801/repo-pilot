"""LangGraph 主图。

M2：START → manager → architect →（Send 并行）frontend ‖ backend → gate
门禁分别校验前后端，只回退失败且未超限的一侧；两侧都通过才交付。
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.gates.backend import BackendGate
from repopilot.gates.frontend import FrontendGate
from repopilot.graph.state import RepoPilotState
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
):
    workspace = architect.workspace

    def _commit(message: str) -> None:
        sha = commit_all(workspace, message)
        if sha and architect.logger is not None:
            architect.logger.emit("git", "commit", sha=sha, message=message)

    def manager_node(state: RepoPilotState) -> dict:
        return {"plan": manager.plan(state["requirement"])}

    def architect_node(state: RepoPilotState) -> dict:
        architecture, contract = architect.design(state["plan"])
        _commit(f"contract: {len(architecture.endpoints)} endpoints")
        return {"architecture": architecture, "contract": contract}

    def dispatch(state: RepoPilotState):
        payload = {
            "contract": state["contract"],
            "architecture": state["architecture"],
            "plan": state["plan"],
            "attempt": 1,
        }
        return [Send("frontend", payload), Send("backend", payload)]

    def frontend_node(payload: dict) -> dict:
        summary = frontend.generate(
            payload["architecture"],
            payload["contract"],
            feedback=payload.get("feedback"),
        )
        return {
            "frontend_result": summary,
            "frontend_attempts": payload.get("attempt", 1),
        }

    def backend_node(payload: dict) -> dict:
        summary = backend.generate(
            payload["architecture"],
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
        frontend_exhausted = not fg.passed and f_attempts >= max_attempts
        backend_exhausted = not bg.passed and b_attempts >= max_attempts

        if fg.passed and bg.passed:
            status = "done"
        elif frontend_exhausted or backend_exhausted:
            status = "failed"
        else:
            status = "running"

        attempts = max(f_attempts, b_attempts)
        _commit(f"round {attempts}: frontend + backend")
        return {
            "frontend_gate": fg,
            "backend_gate": bg,
            "status": status,
            "attempts": attempts,
        }

    def route_after_gate(state: RepoPilotState):
        if state["status"] in {"done", "failed"}:
            return state["status"]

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

    builder = StateGraph(RepoPilotState)
    builder.add_node("manager", manager_node)
    builder.add_node("architect", architect_node)
    builder.add_node("frontend", frontend_node)
    builder.add_node("backend", backend_node)
    builder.add_node("gate", gate_node)
    builder.add_edge(START, "manager")
    builder.add_edge("manager", "architect")
    builder.add_conditional_edges("architect", dispatch)
    builder.add_edge("frontend", "gate")
    builder.add_edge("backend", "gate")
    builder.add_conditional_edges(
        "gate",
        route_after_gate,
        {"done": END, "failed": END},
    )
    return builder.compile()
