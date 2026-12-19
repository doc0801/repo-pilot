from git import Repo
from langchain_core.messages import AIMessage
from langgraph.types import Command

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.checkpoint import create_checkpointer
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.graph import build_graph
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
    SchemaSpec,
)
from repopilot.schemas.plan import DevPlan, ModuleSpec, RequirementSpec
from repopilot.skills import build_default_registry


def _plan() -> DevPlan:
    return DevPlan(
        requirement=RequirementSpec(
            summary="学生信息管理系统",
            target_users=["教务管理员"],
            core_modules=["学生管理"],
            acceptance_criteria=["可以对学生信息增删改查"],
        ),
        modules=[
            ModuleSpec(
                name="学生管理",
                description="学生信息的增删改查",
                entities=["Student"],
                operations=["增删改查"],
            )
        ],
        auth_required=True,
    )


def _architecture() -> ArchitectOutput:
    return ArchitectOutput(
        summary="学生管理架构",
        auth_required=True,
        entities=[
            EntitySpec(
                name="Student",
                table_name="students",
                fields=[FieldSpec(name="id", type="integer"), FieldSpec(name="name", type="string")],
            )
        ],
        schemas=[
            SchemaSpec(
                name="StudentOut",
                fields=[FieldSpec(name="id", type="integer"), FieldSpec(name="name", type="string")],
            )
        ],
        endpoints=[
            EndpointSpec(
                method="GET",
                path="/api/students",
                summary="学生列表",
                auth_required=True,
                response_schema="StudentOut",
            )
        ],
    )


class _FakeStructured:
    def __init__(self, result):
        self.result = result

    def invoke(self, messages):
        return self.result


class _FakeStructuredModel:
    def __init__(self, result):
        self.result = result

    def with_structured_output(self, schema, **kwargs):
        return _FakeStructured(self.result)


class _FakeToolModel:
    def __init__(self, path: str):
        self.path = path
        self.invocations = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.invocations += 1
        if self.invocations % 2 == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": self.path, "content": "// generated\n"},
                        "id": f"call_{self.invocations}",
                    }
                ],
            )
        return AIMessage(content="已完成")


class _FakeGate:
    def __init__(self, result):
        self.result = result
        self.run_count = 0

    def run(self, **kwargs):
        self.run_count += 1
        return self.result


def _build(tmp_path, thread_id="thread-1"):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    if not (workspace / ".git").exists():
        Repo.init(workspace)
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    registry = build_default_registry(workspace)
    manager = ManagerAgent(_FakeStructuredModel(_plan()), logger)
    architect = ArchitectAgent(_FakeStructuredModel(_architecture()), workspace, logger)
    frontend = FrontendAgent(_FakeToolModel("frontend/src/api/students.js"), registry, logger)
    backend = BackendAgent(_FakeToolModel("backend/app/main.py"), registry, logger)
    fg = _FakeGate(FrontendGateResult(passed=True, build_ok=True, api_ok=True))
    bg = _FakeGate(GateResult(passed=True, pytest_ok=True, contract_ok=True))
    checkpointer = create_checkpointer(str(tmp_path / "cp.db"))
    graph = build_graph(
        manager, architect, frontend, backend, fg, bg, checkpointer=checkpointer
    )
    config = {"configurable": {"thread_id": thread_id}}
    return workspace, graph, config


def _initial(workspace):
    return {
        "requirement": "做一个学生信息管理系统",
        "run_id": workspace.name,
        "frontend_attempts": 0,
        "backend_attempts": 0,
        "attempts": 0,
        "auto_approve": False,
    }


def _interrupts(result) -> list:
    if isinstance(result, dict):
        return list(result.get("__interrupt__") or [])
    return []


def _resume(graph, config, approved: bool):
    return graph.invoke(Command(resume={"approved": approved}), config=config)


def test_contract_and_delivery_approval(tmp_path):
    workspace, graph, config = _build(tmp_path)

    result = graph.invoke(_initial(workspace), config=config)
    pending = _interrupts(result)
    assert len(pending) == 1
    assert pending[0].value["type"] == "contract_approval"
    assert "contract" in pending[0].value["contract_path"]
    assert "openapi.json" in pending[0].value["contract_path"]
    assert pending[0].value["contract_version"].startswith("v1-")
    assert len(pending[0].value["contract_hash"]) == 64
    assert not (workspace / "backend" / "app" / "main.py").exists()

    result = _resume(graph, config, True)
    pending = _interrupts(result)
    assert len(pending) == 1
    assert pending[0].value["type"] == "delivery_approval"
    assert result["status"] == "done"
    assert (workspace / "backend" / "app" / "main.py").is_file()

    result = _resume(graph, config, True)
    assert _interrupts(result) == []
    assert result["status"] == "done"
    assert result["contract_approved"] is True
    assert result["delivery_approved"] is True


def test_approval_records_comment_and_reviewer(tmp_path):
    workspace, graph, config = _build(tmp_path, thread_id="thread-comment")

    graph.invoke(_initial(workspace), config=config)
    result = graph.invoke(
        Command(
            resume={
                "approved": False,
                "comment": "缺少学生详情接口",
                "reviewer": "reviewer-1",
            }
        ),
        config=config,
    )

    assert result["status"] == "rejected"
    record = result["contract_approval"]
    assert record["approved"] is False
    assert record["comment"] == "缺少学生详情接口"
    assert record["reviewer"] == "reviewer-1"
    assert record["decided_at"]
    assert record["decision_id"]


def test_resume_does_not_duplicate_approval_events(tmp_path):
    workspace, graph, config = _build(tmp_path, thread_id="thread-dedup")
    events_path = tmp_path / "events.jsonl"

    def count_required(kind: str) -> int:
        if not events_path.is_file():
            return 0
        return sum(
            1
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if '"event": "approval_required"' in line and f'"kind": "{kind}"' in line
        )

    result = graph.invoke(_initial(workspace), config=config)
    assert _interrupts(result)[0].value["approval_id"] == f"{workspace.name}:contract"
    assert count_required("contract") == 1

    result = _resume(graph, config, True)
    assert _interrupts(result)[0].value["type"] == "delivery_approval"
    assert count_required("contract") == 1
    assert count_required("delivery") == 1

    result = _resume(graph, config, True)
    assert result["status"] == "done"
    assert count_required("delivery") == 1


def test_contract_rejected(tmp_path):
    workspace, graph, config = _build(tmp_path, thread_id="thread-reject-contract")

    result = graph.invoke(_initial(workspace), config=config)
    assert _interrupts(result)[0].value["type"] == "contract_approval"

    result = _resume(graph, config, False)
    assert _interrupts(result) == []
    assert result["status"] == "rejected"
    assert result["failure_reason"] == "contract_rejected"
    assert not (workspace / "backend" / "app" / "main.py").exists()


def test_delivery_rejected(tmp_path):
    workspace, graph, config = _build(tmp_path, thread_id="thread-reject-delivery")

    graph.invoke(_initial(workspace), config=config)
    result = _resume(graph, config, True)
    assert _interrupts(result)[0].value["type"] == "delivery_approval"

    result = _resume(graph, config, False)
    assert _interrupts(result) == []
    assert result["status"] == "rejected"
    assert result["failure_reason"] == "delivery_rejected"


def test_resume_with_new_graph_instance(tmp_path):
    workspace, graph, config = _build(tmp_path, thread_id="thread-persist")
    result = graph.invoke(_initial(workspace), config=config)
    assert _interrupts(result)[0].value["type"] == "contract_approval"

    # 用同一个 SQLite 文件重新创建 checkpointer 与 graph，模拟进程重启
    _, graph2, config2 = _build(tmp_path, thread_id="thread-persist")
    snapshot = graph2.get_state(config2)
    assert snapshot.values["run_id"] == workspace.name
    from repopilot.runner import extract_interrupts

    pending = extract_interrupts(snapshot)
    assert pending and pending[0].value["type"] == "contract_approval"

    result = _resume(graph2, config2, True)
    assert _interrupts(result)[0].value["type"] == "delivery_approval"
    result = _resume(graph2, config2, True)
    assert result["status"] == "done"
