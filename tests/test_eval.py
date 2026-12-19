import json
from pathlib import Path

import pytest

from repopilot.config import Settings
from repopilot.eval_runner import load_tasks, render_markdown, run_eval, select_tasks


def test_load_tasks_from_repo():
    tasks = load_tasks()
    assert len(tasks) >= 3
    ids = {task["id"] for task in tasks}
    assert "book-management" in ids
    assert all(task["requirement"] for task in tasks)


def test_select_tasks_filters_and_validates():
    tasks = [
        {"id": "a", "requirement": "需求 A"},
        {"id": "b", "requirement": "需求 B"},
    ]
    assert [t["id"] for t in select_tasks(tasks, ["b"])] == ["b"]
    assert [t["id"] for t in select_tasks(tasks, limit=1)] == ["a"]
    with pytest.raises(ValueError):
        select_tasks(tasks, ["missing"])


def test_run_eval_aggregates_and_writes_results(tmp_path):
    tasks = [
        {"id": "task-ok", "requirement": "需求一"},
        {"id": "task-fail", "requirement": "需求二"},
    ]

    def fake_runner(task):
        if task["id"] == "task-ok":
            return {
                "status": "done",
                "attempts": 2,
                "failure_reason": None,
                "frontend_attempts": 1,
                "backend_attempts": 2,
                "frontend": {"passed": True, "build_ok": True, "api_ok": True},
                "backend": {"passed": True, "pytest_ok": True, "contract_ok": True},
                "token_usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "total_tokens": 150,
                    "calls": 3,
                    "budget": 1000,
                },
                "estimated_cost": 0.01,
                "workspace": Path("/tmp/ws-ok"),
            }
        raise RuntimeError("boom")

    settings = Settings(_env_file=None)
    payload = run_eval(
        settings,
        tasks,
        runner=fake_runner,
        results_dir=tmp_path,
    )

    summary = payload["summary"]
    assert summary["total_tasks"] == 2
    assert summary["success_count"] == 1
    assert summary["success_rate"] == 0.5
    assert summary["avg_repair_rounds"] == 0.5
    assert summary["total_tokens"] == 150

    ok, failed = payload["tasks"]
    assert ok["delivered"] is True
    assert ok["repair_rounds"] == 1
    assert failed["delivered"] is False
    assert failed["status"] == "error"
    assert failed["failure_reason"] == "exception"
    assert "boom" in failed["error"]

    assert (tmp_path / "latest.json").is_file()
    assert len(list(tmp_path.glob("*.json"))) == 2
    saved = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert saved["summary"]["success_count"] == 1

    markdown = render_markdown(payload)
    assert "| task-ok | 是 | 1 | 通过 | 通过 | 通过 | 通过 | 150 |" in markdown
    assert "| task-fail | 否 | 0 | 未通过 | 未通过 | 未通过 | 未通过 | 0 |" in markdown
