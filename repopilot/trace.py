"""轻量链路追踪：从 events.jsonl 重建运行时间线并汇总失败定位信息。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _event_summary(event: dict[str, Any]) -> str:
    name = event.get("event")
    if name == "tool_call":
        return f"{event.get('skill')}({event.get('path') or '-'}) level={event.get('level', '-')}"
    if name == "tool_result":
        return (
            f"{event.get('skill')} ok={event.get('ok')} "
            f"duration={event.get('duration_ms', '-')}ms chars={event.get('chars', 0)}"
        )
    if name == "llm_usage":
        return (
            f"agent={event.get('agent')} in={event.get('input_tokens')} "
            f"out={event.get('output_tokens')} total={event.get('total_tokens')} "
            f"duration={event.get('duration_ms', '-')}ms"
        )
    if name in {"backend_gate_done", "frontend_gate_done"}:
        return (
            f"passed={event.get('passed')} failure_code={event.get('failure_code')} "
            f"problems={event.get('problems', 0)}"
        )
    if name in {"approval_required", "approval_decided", "approval_skipped"}:
        return (
            f"kind={event.get('kind')} approved={event.get('approved', '-')} "
            f"approval_id={event.get('approval_id', '-')}"
        )
    if name == "commit":
        return f"{event.get('sha')} {event.get('message')}"
    if name == "plan_done":
        return f"modules={event.get('modules')}"
    if name == "design_done":
        return f"entities={event.get('entities')} endpoints={event.get('endpoints')}"
    if name == "run_done":
        return (
            f"status={event.get('status')} attempts={event.get('attempts')} "
            f"tokens={event.get('tokens')}"
        )
    if name in {"run_start", "run_failed", "run_resume", "run_paused"}:
        extra = {
            key: value
            for key, value in event.items()
            if key not in {"event_id", "timestamp", "ts", "run_id", "node", "event"}
        }
        return json.dumps(extra, ensure_ascii=False)[:200]
    return ""


def load_trace(workspace: Path, *, limit: int | None = None) -> dict[str, Any]:
    workspace = Path(workspace)
    events_path = workspace / "events.jsonl"
    entries: list[dict[str, Any]] = []
    if events_path.is_file():
        for line in events_path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            entries.append(
                {
                    "event_id": event.get("event_id", ""),
                    "timestamp": event.get("timestamp") or event.get("ts", ""),
                    "node": event.get("node", ""),
                    "event": event.get("event", ""),
                    "duration_ms": event.get("duration_ms"),
                    "summary": _event_summary(event),
                }
            )
    if limit is not None and limit > 0:
        entries = entries[-limit:]

    gate = _read_json(workspace / "gate_result.json")
    failure = None
    if gate and gate.get("status") not in (None, "done"):
        failure = {
            "status": gate.get("status"),
            "failure_reason": gate.get("failure_reason"),
            "frontend": gate.get("frontend"),
            "backend": gate.get("backend"),
            "token_usage": gate.get("token_usage"),
        }
    return {
        "workspace": str(workspace),
        "entries": entries,
        "failure": failure,
        "gate": gate,
    }
