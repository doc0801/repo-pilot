"""运行状态查询：聚合工作区文件与 checkpoint 中的状态信息。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from repopilot.checkpoint import create_checkpointer
from repopilot.config import Settings
from repopilot.events.logger import EventLogger
from repopilot.project_config import load_project_config
from repopilot.runner import build_runtime, extract_interrupts, interrupt_payload


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def collect_status(
    settings: Settings,
    run_id: str,
    *,
    include_checkpoint: bool = True,
) -> dict[str, Any]:
    workspace = Path(settings.workspace_root) / run_id
    if not workspace.is_dir():
        raise FileNotFoundError(f"工作区不存在: {workspace}")

    meta = _read_json(workspace / "run_meta.json")
    gate = _read_json(workspace / "gate_result.json")
    usage = _read_json(workspace / "token_usage.json") or gate.get("token_usage") or {}
    plan = _read_json(workspace / "plan.json")
    events_path = workspace / "events.jsonl"
    events_count = 0
    if events_path.is_file():
        events_count = sum(1 for _ in events_path.open(encoding="utf-8"))

    info: dict[str, Any] = {
        "run_id": run_id,
        "workspace": str(workspace),
        "requirement": meta.get("requirement")
        or (plan.get("requirement") or {}).get("summary")
        or "",
        "created_at": meta.get("created_at"),
        "status": gate.get("status", "unknown"),
        "failure_reason": gate.get("failure_reason"),
        "attempts": gate.get("attempts", 0),
        "backend_stack": gate.get("backend_stack")
        or load_project_config(workspace).backend.stack,
        "contract_version": gate.get("contract_version"),
        "contract_approved": gate.get("contract_approved"),
        "delivery_approved": gate.get("delivery_approved"),
        "token_usage": usage,
        "pending_approval": None,
        "next_nodes": [],
        "frontend": gate.get("frontend"),
        "backend": gate.get("backend"),
        "events_count": events_count,
    }

    if include_checkpoint:
        try:
            checkpointer = create_checkpointer(settings.db_url)
            logger = EventLogger(events_path, echo=False, run_id=run_id)
            graph, _ = build_runtime(settings, None, workspace, logger, checkpointer)
            snapshot = graph.get_state({"configurable": {"thread_id": run_id}})
            values = getattr(snapshot, "values", None) or {}
            if values:
                pending = extract_interrupts(snapshot)
                if pending:
                    info["pending_approval"] = interrupt_payload(pending[0]).get("type")
                info["next_nodes"] = list(getattr(snapshot, "next", ()) or ())
                info["status"] = values.get("status", info["status"])
                info["failure_reason"] = values.get("failure_reason", info["failure_reason"])
                info["attempts"] = values.get("attempts", info["attempts"])
                info["contract_version"] = values.get(
                    "contract_version", info["contract_version"]
                )
        except Exception as exc:  # noqa: BLE001
            info["checkpoint_error"] = str(exc)

    return info
