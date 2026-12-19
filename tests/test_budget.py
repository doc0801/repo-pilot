import pytest
from langchain_core.messages import AIMessage

from repopilot.agents.manager import ManagerAgent
from repopilot.budget import BudgetExceededError, TokenTracker, extract_usage
from repopilot.schemas.plan import DevPlan, ModuleSpec, RequirementSpec


def test_extract_usage_from_usage_metadata():
    message = AIMessage(
        content="ok",
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )
    assert extract_usage(message) == (10, 5)


def test_extract_usage_fallback_to_response_metadata():
    message = AIMessage(
        content="ok",
        response_metadata={"token_usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    )
    assert extract_usage(message) == (7, 3)
    assert extract_usage(None) == (0, 0)


def test_tracker_logs_usage_without_keyword_conflict(tmp_path):
    from repopilot.events.logger import EventLogger

    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    tracker = TokenTracker(budget=1000, logger=logger)
    tracker.record("manager", 10, 5)
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert '"agent": "manager"' in lines[0]


def test_tracker_accumulates_and_enforces_budget():
    tracker = TokenTracker(budget=100)
    tracker.record("manager", 40, 20)
    assert tracker.total_tokens == 60
    assert tracker.calls == 1

    with pytest.raises(BudgetExceededError):
        tracker.record("backend", 30, 20)
    assert tracker.total_tokens == 110
    assert tracker.snapshot()["budget"] == 100


def test_tracker_without_budget_never_raises():
    tracker = TokenTracker(budget=0)
    tracker.record("manager", 5000, 5000)
    assert tracker.total_tokens == 10000


class _StructuredWithRaw:
    def __init__(self, result):
        self.result = result

    def invoke(self, messages):
        return self.result


class _RawStructuredModel:
    def __init__(self, result):
        self.result = result

    def with_structured_output(self, schema, **kwargs):
        assert kwargs.get("include_raw") is True
        return _StructuredWithRaw(self.result)


def _plan() -> DevPlan:
    return DevPlan(
        requirement=RequirementSpec(
            summary="测试系统",
            target_users=[],
            core_modules=[],
            acceptance_criteria=[],
        ),
        modules=[ModuleSpec(name="模块", description="说明")],
        auth_required=False,
    )


def test_manager_records_usage_and_triggers_budget_error():
    raw = AIMessage(
        content="",
        usage_metadata={"input_tokens": 1400, "output_tokens": 500, "total_tokens": 1900},
    )
    model = _RawStructuredModel({"raw": raw, "parsed": _plan(), "parsing_error": None})
    tracker = TokenTracker(budget=1500)
    agent = ManagerAgent(model, tracker=tracker)

    with pytest.raises(BudgetExceededError):
        agent.plan("做一个测试系统")

    assert tracker.input_tokens == 1400
    assert tracker.output_tokens == 500
    assert tracker.total_tokens == 1900
    assert tracker.reserved_tokens == 0
