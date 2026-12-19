import json

from repopilot.trace import load_trace
from repopilot.workspace import create_run_workspace


def test_load_trace_builds_timeline_and_failure_summary(tmp_path):
    workspace = create_run_workspace(tmp_path / "workspaces", "链路追踪测试")
    events = [
        {"event_id": "e1", "timestamp": "2026-01-01T00:00:01.000", "node": "cli", "event": "run_start"},
        {
            "event_id": "e2",
            "timestamp": "2026-01-01T00:00:02.000",
            "node": "backend",
            "event": "tool_call",
            "skill": "read_file",
            "path": "backend/app/main.py",
            "level": "READ",
        },
        {
            "event_id": "e3",
            "timestamp": "2026-01-01T00:00:03.000",
            "node": "gate",
            "event": "backend_gate_done",
            "passed": False,
            "failure_code": "TEST_FAILED",
            "problems": 0,
        },
    ]
    (workspace / "events.jsonl").write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events), encoding="utf-8"
    )
    (workspace / "gate_result.json").write_text(
        json.dumps(
            {
                "status": "failed",
                "failure_reason": "backend_attempts_exhausted",
                "frontend": {"passed": True, "build_ok": True, "api_ok": True},
                "backend": {
                    "passed": False,
                    "pytest_ok": False,
                    "contract_ok": True,
                    "contract_problems": [],
                },
            }
        ),
        encoding="utf-8",
    )

    info = load_trace(workspace)

    assert len(info["entries"]) == 3
    assert info["entries"][1]["summary"] == "read_file(backend/app/main.py) level=READ"
    assert "TEST_FAILED" in info["entries"][2]["summary"]
    assert info["failure"]["failure_reason"] == "backend_attempts_exhausted"
    assert info["failure"]["backend"]["pytest_ok"] is False

    limited = load_trace(workspace, limit=2)
    assert len(limited["entries"]) == 2
    assert limited["entries"][0]["event_id"] == "e2"


def test_load_trace_passed_run_has_no_failure(tmp_path):
    workspace = create_run_workspace(tmp_path / "workspaces", "成功运行")
    (workspace / "gate_result.json").write_text(
        json.dumps({"status": "done", "failure_reason": None}), encoding="utf-8"
    )

    info = load_trace(workspace)

    assert info["entries"] == []
    assert info["failure"] is None
    assert info["gate"]["status"] == "done"
