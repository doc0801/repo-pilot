"""Revision 编排服务：隔离工作区、修订图运行、结果汇总与合并回写。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.budget import BudgetExceededError, TokenTracker
from repopilot.checkpoint import create_checkpointer
from repopilot.config import Settings
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import BackendGate
from repopilot.gates.frontend import FrontendGate
from repopilot.graph.revision import build_revision_graph
from repopilot.llm import resolve_agent_models
from repopilot.project_config import load_project_config
from repopilot.revision.context import load_project_context, validate_revision_project
from repopilot.revision.workspace import (
    accept_revision,
    baseline_commit,
    compute_revision_diff,
    create_revision_workspace,
    next_revision_id,
    write_json_atomic,
    write_revision_record,
)
from repopilot.runner import ensure_sandbox_allowed, invoke_with_approvals, summarize_run
from repopilot.sandbox import build_executor
from repopilot.schemas.revision import RevisionPlan, RevisionRecord
from repopilot.skills import build_default_registry


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def build_revision_runtime(
    settings: Settings,
    model,
    workspace: Path,
    logger: EventLogger,
    checkpointer,
    project_context: dict,
):
    """组装修订模式运行时（隔离工作区内的 Agents、Gates 与修订图）。"""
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
    graph = build_revision_graph(
        manager,
        architect,
        frontend,
        backend,
        frontend_gate,
        backend_gate,
        project_context,
        max_attempts=settings.max_node_retries + 1,
        max_rounds=settings.max_rounds,
        max_architect_attempts=settings.max_node_retries + 1,
        checkpointer=checkpointer,
    )
    return graph, tracker


def build_revision_initial_state(
    project_context: dict,
    *,
    project_run_id: str,
    revision_workspace: Path,
    revision_id: str,
    base_revision: str,
    user_request: str,
    auto_approve: bool,
) -> dict:
    """构造修订图初始状态：沿用原项目计划/架构/契约，run_id 使用修订工作区名。"""
    return {
        "requirement": project_context.get("requirement", ""),
        "run_id": Path(revision_workspace).name,
        "project_run_id": project_run_id,
        "revision_id": revision_id,
        "base_revision": base_revision,
        "user_request": user_request,
        "project_config": project_context.get("project_config")
        or load_project_config(revision_workspace).model_dump(),
        "plan": project_context.get("plan"),
        "architecture": project_context.get("architecture"),
        "contract": project_context.get("contract"),
        "contract_version": project_context.get("contract_version"),
        "contract_hash": project_context.get("contract_hash"),
        "frontend_attempts": 0,
        "backend_attempts": 0,
        "attempts": 0,
        "auto_approve": auto_approve,
    }


def _mark_failed(
    workspace: Path,
    base_sha: str,
    record: RevisionRecord,
    tracker: TokenTracker,
    logger: EventLogger,
    reason: str,
) -> None:
    record.status = "failed"
    record.failure_reason = reason
    record.token_usage = tracker.snapshot()
    record.finished_at = _now_iso()
    gate_payload = {
        "passed": False,
        "status": "failed",
        "failure_reason": reason,
        "project_run_id": record.run_id,
        "revision_id": record.revision_id,
        "base_revision": record.base_revision,
        "token_usage": record.token_usage,
    }
    record.gate_result = gate_payload
    write_json_atomic(workspace / "gate_result.json", gate_payload)
    diff_stat, patch = compute_revision_diff(workspace, base_sha)
    record.diff_stat = diff_stat
    if patch:
        (workspace / "diff.patch").write_text(patch, encoding="utf-8")
    write_revision_record(workspace, record)
    logger.emit("cli", "revision_failed", revision_id=record.revision_id, reason=reason)


def _finalize_revision(
    settings: Settings,
    canonical: Path,
    revision_workspace: Path,
    base_sha: str,
    logger: EventLogger,
    tracker: TokenTracker,
    record: RevisionRecord,
    result: dict,
) -> dict:
    summary = summarize_run(settings, revision_workspace, logger, tracker, result)
    plan_data = result.get("revision_plan")
    plan = RevisionPlan.model_validate(plan_data) if plan_data else None
    gate_payload = dict(summary["gate_payload"])
    gate_payload.update(
        {
            "project_run_id": record.run_id,
            "revision_id": record.revision_id,
            "base_revision": record.base_revision,
            "scope": result.get("revision_scope"),
            "revision_plan": plan.model_dump() if plan is not None else None,
        }
    )
    write_json_atomic(revision_workspace / "gate_result.json", gate_payload)
    if plan is not None:
        write_json_atomic(revision_workspace / "revision_plan.json", plan.model_dump())

    record.scope = result.get("revision_scope") or ""
    record.change_summary = plan.change_summary if plan is not None else ""
    record.token_usage = summary["token_usage"]
    record.gate_result = gate_payload

    diff_stat, patch = compute_revision_diff(revision_workspace, base_sha)
    record.diff_stat = diff_stat
    if patch:
        (revision_workspace / "diff.patch").write_text(patch, encoding="utf-8")

    status = summary.get("status", "failed")
    accepted = False
    merge_error: str | None = None
    if status == "done" and plan is None:
        status = "failed"
        record.failure_reason = "revision_plan_missing"
        record.status = "failed"
        record.finished_at = _now_iso()
        write_revision_record(revision_workspace, record)
        logger.emit(
            "cli", "revision_failed", revision_id=record.revision_id, reason="revision_plan_missing"
        )
    elif status == "done":
        write_revision_record(revision_workspace, record)
        try:
            record = accept_revision(
                canonical,
                revision_workspace,
                record.revision_id,
                record,
                plan,
                gate_payload,
                diff_stat=diff_stat,
            )
            accepted = True
        except ValueError as exc:
            record.status = "failed"
            record.failure_reason = f"base_revision_conflict: {exc}"
            record.finished_at = _now_iso()
            merge_error = str(exc)
            write_revision_record(revision_workspace, record)
            logger.emit(
                "cli",
                "revision_merge_failed",
                revision_id=record.revision_id,
                error=str(exc),
            )
    else:
        record.status = status
        record.failure_reason = summary.get("failure_reason")
        record.finished_at = _now_iso()
        write_revision_record(revision_workspace, record)
        logger.emit(
            "cli",
            "revision_failed",
            revision_id=record.revision_id,
            status=status,
            reason=record.failure_reason,
        )

    summary.update(
        {
            "revision_id": record.revision_id,
            "project_run_id": record.run_id,
            "base_revision": record.base_revision,
            "revision_workspace": revision_workspace,
            "canonical_workspace": canonical,
            "revision_plan": plan,
            "revision_record": record,
            "accepted": accepted,
            "merge_error": merge_error,
            "diff_stat": diff_stat,
            "gate_payload": gate_payload,
            "status": "done" if accepted else ("failed" if status == "done" else status),
        }
    )
    if accepted:
        logger.emit(
            "cli",
            "revision_accepted",
            revision_id=record.revision_id,
            git_commit=record.git_commit,
            scope=record.scope,
        )
    return summary


def run_revision(
    settings: Settings,
    model,
    run_id: str,
    user_request: str,
    *,
    auto_approve: bool = True,
    ask_approval=None,
    workspace_root: Path | None = None,
) -> dict:
    """在隔离工作区执行一次增量修订；验收通过后合并回原项目，失败则保留原项目不变。"""
    root = Path(workspace_root) if workspace_root is not None else settings.workspace_root
    canonical = root / run_id
    problems = validate_revision_project(canonical)
    if problems:
        raise ValueError("项目不满足修订条件: " + "; ".join(problems))

    project_context = load_project_context(canonical)
    base_revision = project_context.get("current_revision", "initial")
    revision_id = next_revision_id(canonical, root)
    revision_workspace = create_revision_workspace(
        root, canonical, revision_id, base_revision=base_revision
    )
    base_sha = baseline_commit(revision_workspace)

    project_config = load_project_config(revision_workspace)
    logger = EventLogger(revision_workspace / "events.jsonl", run_id=revision_workspace.name)
    logger.emit(
        "cli",
        "revision_start",
        project_run_id=run_id,
        revision_id=revision_id,
        base_revision=base_revision,
        backend_stack=project_config.backend.stack,
        user_request=user_request,
        workspace=str(revision_workspace),
        sandbox=settings.sandbox_mode,
    )
    record = RevisionRecord(
        revision_id=revision_id,
        run_id=run_id,
        thread_id=f"{run_id}:{revision_id}",
        base_revision=base_revision,
        user_request=user_request,
        workspace=str(revision_workspace),
    )
    checkpointer = create_checkpointer(settings.db_url)
    graph, tracker = build_revision_runtime(
        settings, model, revision_workspace, logger, checkpointer, project_context
    )
    config = {"configurable": {"thread_id": record.thread_id}}
    approve = auto_approve or settings.auto_approve
    initial_state = build_revision_initial_state(
        project_context,
        project_run_id=run_id,
        revision_workspace=revision_workspace,
        revision_id=revision_id,
        base_revision=base_revision,
        user_request=user_request,
        auto_approve=approve,
    )
    try:
        result = invoke_with_approvals(
            graph,
            initial_state,
            config,
            auto_approve=approve,
            ask_approval=ask_approval or (lambda payload: True),
        )
    except Exception as exc:
        reason = (
            "token_budget_exceeded"
            if isinstance(exc, BudgetExceededError)
            else f"error: {exc}"
        )
        _mark_failed(revision_workspace, base_sha, record, tracker, logger, reason)
        raise

    return _finalize_revision(
        settings,
        canonical,
        revision_workspace,
        base_sha,
        logger,
        tracker,
        record,
        result,
    )
