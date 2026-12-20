"""可复用的单次 run 执行逻辑：CLI 与评测共用。"""

from __future__ import annotations

import json
from pathlib import Path

from langgraph.types import Command

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.budget import TokenTracker
from repopilot.checkpoint import create_checkpointer
from repopilot.config import Settings
from repopilot.costs import estimate_cost
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import BackendGate, GateResult
from repopilot.gates.frontend import FrontendGate, FrontendGateResult
from repopilot.graph.main import build_graph
from repopilot.llm import resolve_agent_models
from repopilot.project_config import (
    build_project_config,
    load_project_config,
    write_project_config,
)
from repopilot.sandbox import build_executor
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.skills import build_default_registry
from repopilot.workspace.manager import create_run_workspace


def ensure_sandbox_allowed(settings: Settings) -> None:
    """subprocess 模式会在宿主机执行生成代码，必须显式允许。"""
    if settings.sandbox_mode.strip().lower() == "subprocess" and not settings.allow_subprocess:
        raise RuntimeError(
            "subprocess 模式会在宿主机执行生成代码，必须显式设置 "
            "REPOPILOT_ALLOW_SUBPROCESS=true 才允许；推荐使用 docker 模式"
        )


def build_runtime(
    settings: Settings,
    model,
    workspace: Path,
    logger: EventLogger,
    checkpointer,
):
    ensure_sandbox_allowed(settings)
    executor = build_executor(
        settings.sandbox_mode, workspace, registry=settings.sandbox_image_registry
    )
    tracker = TokenTracker(
        budget=settings.token_budget,
        logger=logger,
        usage_path=workspace / "token_usage.json",
        max_output_tokens=settings.max_output_tokens,
    )
    frontend_registry = build_default_registry(workspace, write_prefixes=("frontend",))
    backend_registry = build_default_registry(workspace, write_prefixes=("backend",))
    models = resolve_agent_models(settings, model)
    manager = ManagerAgent(models["manager"], logger, tracker=tracker)
    architect = ArchitectAgent(models["architect"], workspace, logger, tracker=tracker)
    frontend = FrontendAgent(models["frontend"], frontend_registry, logger, tracker=tracker)
    backend = BackendAgent(models["backend"], backend_registry, logger, tracker=tracker)
    project_config = load_project_config(workspace)
    frontend_gate = FrontendGate(
        workspace,
        logger=logger,
        executor=executor,
        npm_registry=settings.npm_registry,
    )
    backend_gate = BackendGate(
        workspace, logger=logger, executor=executor, project_config=project_config
    )
    graph = build_graph(
        manager,
        architect,
        frontend,
        backend,
        frontend_gate,
        backend_gate,
        max_attempts=settings.max_node_retries + 1,
        max_rounds=settings.max_rounds,
        max_architect_attempts=settings.max_node_retries + 1,
        checkpointer=checkpointer,
    )
    return graph, tracker


def extract_interrupts(source) -> list:
    if source is None:
        return []
    if isinstance(source, dict):
        return list(source.get("__interrupt__") or [])
    raw = getattr(source, "interrupts", None)
    if raw:
        return list(raw)
    collected: list = []
    for task in getattr(source, "tasks", ()) or ():
        collected.extend(getattr(task, "interrupts", ()) or ())
    return collected


def interrupt_payload(item) -> dict:
    value = getattr(item, "value", item)
    if isinstance(value, dict):
        return value
    return {"type": "unknown", "raw": value}


def invoke_with_approvals(
    graph,
    initial_state: dict,
    config: dict,
    *,
    auto_approve: bool,
    ask_approval,
) -> dict:
    result = graph.invoke(initial_state, config=config)
    pending = extract_interrupts(result)
    while pending:
        payload = interrupt_payload(pending[0])
        decision = {"approved": True} if auto_approve else ask_approval(payload)
        result = graph.invoke(Command(resume=decision), config=config)
        pending = extract_interrupts(result)
    return result


def summarize_run(
    settings: Settings,
    workspace: Path,
    logger: EventLogger,
    tracker: TokenTracker,
    result: dict,
) -> dict:
    plan_data = result.get("plan")
    plan = DevPlan.model_validate(plan_data) if plan_data else None
    plan_path = workspace / "plan.json"
    if plan is not None:
        plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    architecture_data = result.get("architecture")
    architecture = (
        ArchitectOutput.model_validate(architecture_data) if architecture_data else None
    )
    fg: FrontendGateResult | None = result.get("frontend_gate")
    bg: GateResult | None = result.get("backend_gate")
    status = result.get("status", "failed")
    attempts = result.get("attempts", 0)

    frontend_summary = (
        None
        if fg is None
        else {
            "passed": fg.passed,
            "build_ok": fg.build_ok,
            "api_ok": fg.api_ok,
            "api_problems": fg.api_problems,
            "build_output": fg.build_output,
            "install_output": fg.install_output,
        }
    )
    project_config = load_project_config(workspace)
    backend_summary = (
        None
        if bg is None
        else {
            "passed": bg.passed,
            "pytest_ok": bg.pytest_ok,
            "contract_ok": bg.contract_ok,
            "contract_problems": bg.contract_problems,
            "pytest_output": bg.pytest_output,
            "openapi_error": bg.openapi_error,
            "stack": getattr(bg, "stack", project_config.backend.stack),
        }
    )
    token_usage = tracker.snapshot()
    estimated_cost = estimate_cost(token_usage, settings)

    gate_payload = {
        "passed": status == "done",
        "status": status,
        "attempts": attempts,
        "failure_reason": result.get("failure_reason"),
        "contract_approved": result.get("contract_approved"),
        "delivery_approved": result.get("delivery_approved"),
        "contract_approval": result.get("contract_approval"),
        "delivery_approval": result.get("delivery_approval"),
        "contract_version": result.get("contract_version"),
        "contract_hash": result.get("contract_hash"),
        "backend_stack": project_config.backend.stack,
        "project_config": project_config.model_dump(),
        "token_usage": token_usage,
        "estimated_cost": estimated_cost,
        "frontend": frontend_summary,
        "backend": backend_summary,
    }
    (workspace / "gate_result.json").write_text(
        json.dumps(gate_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.emit(
        "cli",
        "run_done",
        status=status,
        attempts=attempts,
        tokens=tracker.total_tokens,
        plan=str(plan_path),
    )

    return {
        "workspace": workspace,
        "plan": plan,
        "architecture": architecture,
        "frontend_gate": fg,
        "backend_gate": bg,
        "status": status,
        "attempts": attempts,
        "failure_reason": result.get("failure_reason"),
        "contract_approved": result.get("contract_approved"),
        "delivery_approved": result.get("delivery_approved"),
        "contract_approval": result.get("contract_approval"),
        "delivery_approval": result.get("delivery_approval"),
        "contract_version": result.get("contract_version"),
        "contract_hash": result.get("contract_hash"),
        "backend_stack": project_config.backend.stack,
        "project_config": project_config,
        "architect_error": result.get("architect_error"),
        "frontend_attempts": result.get("frontend_attempts", 0),
        "backend_attempts": result.get("backend_attempts", 0),
        "token_usage": token_usage,
        "estimated_cost": estimated_cost,
        "frontend": frontend_summary,
        "backend": backend_summary,
        "gate_payload": gate_payload,
        "plan_path": plan_path,
    }


def run_requirement(
    settings: Settings,
    model,
    requirement: str,
    *,
    auto_approve: bool = True,
    ask_approval=None,
    workspace_root: Path | None = None,
    backend_stack: str | None = None,
) -> dict:
    """创建独立工作区并执行一次完整生成流程，返回结果摘要。"""
    root = Path(workspace_root) if workspace_root is not None else settings.workspace_root
    project_config = build_project_config(backend_stack or settings.backend_stack)
    workspace = create_run_workspace(root, requirement)
    write_project_config(workspace, project_config)
    logger = EventLogger(workspace / "events.jsonl", run_id=workspace.name)
    logger.emit(
        "cli",
        "run_start",
        requirement=requirement,
        workspace=str(workspace),
        sandbox=settings.sandbox_mode,
        backend_stack=project_config.backend.stack,
    )
    checkpointer = create_checkpointer(settings.db_url)
    graph, tracker = build_runtime(settings, model, workspace, logger, checkpointer)
    config = {"configurable": {"thread_id": workspace.name}}
    approve = auto_approve or settings.auto_approve
    initial_state = {
        "requirement": requirement,
        "run_id": workspace.name,
        "project_config": project_config.model_dump(),
        "frontend_attempts": 0,
        "backend_attempts": 0,
        "attempts": 0,
        "auto_approve": approve,
    }
    try:
        result = invoke_with_approvals(
            graph,
            initial_state,
            config,
            auto_approve=approve,
            ask_approval=ask_approval or (lambda payload: True),
        )
    except Exception as exc:
        logger.emit("cli", "run_failed", error=str(exc))
        exc.workspace = workspace  # type: ignore[attr-defined]
        raise
    return summarize_run(settings, workspace, logger, tracker, result)
