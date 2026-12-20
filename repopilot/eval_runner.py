"""评测执行器：在固定需求集上运行完整流水线并汇总指标。"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from repopilot.config import Settings
from repopilot.llm import build_chat_model
from repopilot.runner import run_requirement

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TASKS_PATH = PROJECT_ROOT / "evals" / "tasks.json"
DEFAULT_RESULTS_DIR = PROJECT_ROOT / "evals" / "results"


def load_tasks(path: Path | None = None) -> list[dict[str, Any]]:
    tasks_path = Path(path) if path is not None else DEFAULT_TASKS_PATH
    data = json.loads(tasks_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise TypeError(f"评测集格式错误，应为数组: {tasks_path}")
    for task in data:
        if not isinstance(task, dict) or not task.get("id") or not task.get("requirement"):
            raise ValueError(f"评测任务缺少 id 或 requirement: {task!r}")
    return data


def select_tasks(
    tasks: list[dict[str, Any]],
    task_ids: list[str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    if task_ids:
        wanted = set(task_ids)
        selected = [task for task in tasks if task["id"] in wanted]
        missing = wanted - {task["id"] for task in selected}
        if missing:
            raise ValueError(f"未知的评测任务: {sorted(missing)}")
    else:
        selected = list(tasks)
    if limit is not None:
        selected = selected[: max(limit, 0)]
    return selected


def _record_from_summary(
    task: dict[str, Any], summary: dict[str, Any], duration: float
) -> dict[str, Any]:
    frontend = summary.get("frontend") or {}
    backend = summary.get("backend") or {}
    status = summary.get("status", "failed")
    attempts = int(summary.get("attempts") or 0)
    delivered = (
        status == "done" and bool(frontend.get("passed")) and bool(backend.get("passed"))
    )
    workspace = summary.get("workspace")
    return {
        "id": task["id"],
        "requirement": task["requirement"],
        "delivered": delivered,
        "status": status,
        "failure_reason": summary.get("failure_reason"),
        "backend_stack": summary.get("backend_stack"),
        "attempts": attempts,
        "repair_rounds": max(attempts - 1, 0),
        "frontend_attempts": summary.get("frontend_attempts", 0),
        "backend_attempts": summary.get("backend_attempts", 0),
        "frontend": {
            "passed": bool(frontend.get("passed")),
            "build_ok": bool(frontend.get("build_ok")),
            "api_ok": bool(frontend.get("api_ok")),
        }
        if frontend
        else None,
        "backend": {
            "passed": bool(backend.get("passed")),
            "pytest_ok": bool(backend.get("pytest_ok")),
            "contract_ok": bool(backend.get("contract_ok")),
        }
        if backend
        else None,
        "token_usage": summary.get("token_usage"),
        "estimated_cost": summary.get("estimated_cost"),
        "workspace": str(workspace) if workspace else None,
        "duration_seconds": round(duration, 2),
    }


def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(results)
    success = sum(1 for item in results if item.get("delivered"))
    total_tokens = sum(
        int((item.get("token_usage") or {}).get("total_tokens") or 0) for item in results
    )
    costs = [item["estimated_cost"] for item in results if item.get("estimated_cost") is not None]
    return {
        "total_tasks": count,
        "success_count": success,
        "success_rate": round(success / count, 4) if count else 0.0,
        "avg_attempts": round(sum(item.get("attempts", 0) for item in results) / count, 2)
        if count
        else 0.0,
        "avg_repair_rounds": round(
            sum(item.get("repair_rounds", 0) for item in results) / count, 2
        )
        if count
        else 0.0,
        "total_tokens": total_tokens,
        "avg_tokens": round(total_tokens / count, 1) if count else 0.0,
        "total_estimated_cost": round(sum(costs), 6) if costs else None,
        "total_duration_seconds": round(
            sum(item.get("duration_seconds", 0) for item in results), 2
        ),
    }


def render_markdown(payload: dict[str, Any]) -> str:
    """生成可直接粘贴进 README 的评测结果表。"""
    lines = [
        "| 任务 | 是否交付 | 修复轮数 | 前端构建 | 接口覆盖 | 后端测试 | 契约一致 | Token |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in payload.get("tasks", []):
        frontend = item.get("frontend") or {}
        backend = item.get("backend") or {}
        tokens = (item.get("token_usage") or {}).get("total_tokens", 0)

        def mark(value: bool) -> str:
            return "通过" if value else "未通过"

        lines.append(
            "| {id} | {delivered} | {repairs} | {build} | {api} | {pytest} | {contract} | {tokens} |".format(
                id=item.get("id", ""),
                delivered="是" if item.get("delivered") else "否",
                repairs=item.get("repair_rounds", 0),
                build=mark(bool(frontend.get("build_ok"))),
                api=mark(bool(frontend.get("api_ok"))),
                pytest=mark(bool(backend.get("pytest_ok"))),
                contract=mark(bool(backend.get("contract_ok"))),
                tokens=tokens,
            )
        )
    return "\n".join(lines)


def run_eval(
    settings: Settings,
    tasks: list[dict[str, Any]],
    *,
    task_ids: list[str] | None = None,
    limit: int | None = None,
    runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    model=None,
    results_dir: Path | None = None,
    backend_stack: str | None = None,
) -> dict[str, Any]:
    selected = select_tasks(tasks, task_ids, limit)
    resolved_stack = backend_stack or settings.backend_stack
    if runner is None:
        if model is None:
            model = build_chat_model(settings)

        def runner(task: dict[str, Any]) -> dict[str, Any]:
            return run_requirement(
                settings,
                model,
                task["requirement"],
                auto_approve=True,
                backend_stack=task.get("backend_stack") or resolved_stack,
            )

    results: list[dict[str, Any]] = []
    for task in selected:
        started = time.perf_counter()
        try:
            summary = runner(task)
            duration = time.perf_counter() - started
            record = _record_from_summary(task, summary, duration)
        except Exception as exc:  # noqa: BLE001
            duration = time.perf_counter() - started
            workspace = getattr(exc, "workspace", None)
            record = {
                "id": task["id"],
                "requirement": task["requirement"],
                "delivered": False,
                "status": "error",
                "failure_reason": "exception",
                "error": str(exc),
                "attempts": 0,
                "repair_rounds": 0,
                "frontend_attempts": 0,
                "backend_attempts": 0,
                "frontend": None,
                "backend": None,
                "token_usage": None,
                "estimated_cost": None,
                "workspace": str(workspace) if workspace else None,
                "duration_seconds": round(duration, 2),
            }
        results.append(record)

    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": settings.model_name,
        "agent_models": settings.agent_model_summary(),
        "backend_stack": resolved_stack,
        "sandbox_mode": settings.sandbox_mode,
        "tasks": results,
        "summary": _aggregate(results),
    }

    out_dir = Path(results_dir) if results_dir is not None else DEFAULT_RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (out_dir / f"{stamp}.json").write_text(text, encoding="utf-8")
    (out_dir / "latest.json").write_text(text, encoding="utf-8")
    return payload
