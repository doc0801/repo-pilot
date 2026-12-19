import json

import pytest

from repopilot.budget import BudgetExceededError, TokenTracker
from repopilot.checkpoint import validate_resume
from repopilot.config import Settings
from repopilot.events.logger import EventLogger
from repopilot.status import collect_status
from repopilot.workspace import create_run_workspace
from repopilot.workspace.manifest import build_manifest, sha256_file


def test_ensure_sandbox_allowed():
    from repopilot.runner import ensure_sandbox_allowed

    with pytest.raises(RuntimeError):
        ensure_sandbox_allowed(
            Settings(_env_file=None, sandbox_mode="subprocess", allow_subprocess=False)
        )
    ensure_sandbox_allowed(
        Settings(_env_file=None, sandbox_mode="subprocess", allow_subprocess=True)
    )
    ensure_sandbox_allowed(
        Settings(_env_file=None, sandbox_mode="docker", allow_subprocess=False)
    )


def test_token_tracker_persists_and_reloads(tmp_path):
    usage_path = tmp_path / "token_usage.json"
    first = TokenTracker(budget=1000, usage_path=usage_path)
    first.record("manager", 10, 5)
    first.record("backend", 20, 10)
    assert usage_path.is_file()

    second = TokenTracker(budget=1000, usage_path=usage_path)
    assert second.total_tokens == 45
    assert second.by_agent["backend"]["calls"] == 1
    assert second.by_agent["manager"]["input_tokens"] == 10

    second.record("backend", 1, 1)
    assert second.total_tokens == 47
    assert second.by_agent["backend"]["output_tokens"] == 11


def test_token_tracker_check_budget_before_call():
    tracker = TokenTracker(budget=100)
    tracker.record("manager", 60, 40)
    with pytest.raises(BudgetExceededError):
        tracker.check_budget()

    unlimited = TokenTracker(budget=0)
    unlimited.record("manager", 9999, 1)
    unlimited.check_budget()


def test_tracker_reserve_and_settle():
    tracker = TokenTracker(budget=100, max_output_tokens=20)
    reserved = tracker.reserve(30)
    assert reserved == 30
    assert tracker.reserved_tokens == 30

    tracker.record("backend", 10, 5, reserved=reserved)
    assert tracker.reserved_tokens == 0
    assert tracker.total_tokens == 15

    tracker.reserve(70)
    with pytest.raises(BudgetExceededError):
        tracker.reserve(20)


def test_tracker_release_reservation():
    tracker = TokenTracker(budget=100)
    reserved = tracker.reserve(60)
    assert tracker.reserved_tokens == 60
    tracker.release(reserved)
    assert tracker.reserved_tokens == 0


def test_tracker_concurrent_record_is_thread_safe():
    from concurrent.futures import ThreadPoolExecutor

    tracker = TokenTracker(budget=100000)

    def work(_):
        tracker.record("backend", 10, 5)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(work, range(40)))

    assert tracker.total_tokens == 40 * 15
    assert tracker.calls == 40
    assert tracker.by_agent["backend"]["calls"] == 40


def test_token_tracker_marks_missing_usage():
    tracker = TokenTracker(budget=100)
    tracker.record("manager", 0, 0)
    assert tracker.usage_missing == 1
    assert tracker.snapshot()["usage_missing"] == 1


def test_event_logger_adds_run_and_event_fields(tmp_path):
    logger = EventLogger(tmp_path / "events.jsonl", echo=False, run_id="run-123")
    logger.emit("manager", "plan_done", modules=["a"])

    line = json.loads((tmp_path / "events.jsonl").read_text(encoding="utf-8").strip())
    assert line["run_id"] == "run-123"
    assert line["event_id"].endswith("-1")
    assert line["timestamp"]
    assert line["node"] == "manager"
    assert line["event"] == "plan_done"


def test_validate_resume_detects_inconsistency(tmp_path):
    workspace = create_run_workspace(tmp_path / "workspaces", "测试恢复校验")
    contract_dir = workspace / "contract"
    contract_dir.mkdir()
    contract_file = contract_dir / "openapi.json"
    contract_file.write_text('{"openapi": "3.1.0"}', encoding="utf-8")
    (workspace / "backend").mkdir()
    (workspace / "backend" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    manifest_ref = build_manifest(workspace, "backend", "backend")

    state = {
        "run_id": workspace.name,
        "contract_hash": sha256_file(contract_file),
        "backend_manifest": manifest_ref,
    }
    assert validate_resume(workspace, state) == []

    contract_file.write_text('{"openapi": "3.1.0", "tampered": true}', encoding="utf-8")
    problems = validate_resume(workspace, state)
    assert any("contract/openapi.json 哈希" in problem for problem in problems)

    contract_file.write_text('{"openapi": "3.1.0"}', encoding="utf-8")
    (workspace / "backend" / "main.py").write_text("print('changed')\n", encoding="utf-8")
    problems = validate_resume(workspace, state)
    assert any("backend: 产物哈希不一致" in problem for problem in problems)

    bad_state = {**state, "run_id": "other-run"}
    problems = validate_resume(workspace, bad_state)
    assert any("run_id 不一致" in problem for problem in problems)


def test_collect_status_reads_workspace_files(tmp_path):
    workspace = create_run_workspace(tmp_path / "workspaces", "状态查询测试")
    (workspace / "gate_result.json").write_text(
        json.dumps(
            {
                "status": "done",
                "attempts": 2,
                "contract_version": "v1-abcd1234",
                "frontend": {"passed": True, "build_ok": True, "api_ok": True},
                "backend": {"passed": True, "pytest_ok": True, "contract_ok": True},
            }
        ),
        encoding="utf-8",
    )
    (workspace / "token_usage.json").write_text(
        json.dumps(
            {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "calls": 3,
                "by_agent": {"manager": {"input_tokens": 10, "output_tokens": 5, "calls": 1}},
            }
        ),
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        workspace_root=tmp_path / "workspaces",
        db_url=f"sqlite:///{tmp_path / 'cp.db'}",
    )

    info = collect_status(settings, workspace.name, include_checkpoint=False)

    assert info["status"] == "done"
    assert info["attempts"] == 2
    assert info["requirement"] == "状态查询测试"
    assert info["token_usage"]["total_tokens"] == 150
    assert info["contract_version"] == "v1-abcd1234"
    assert info["frontend"]["passed"] is True
    assert info["events_count"] == 0
