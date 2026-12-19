import json

from git import Repo
from langchain_core.messages import AIMessage

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.config import Settings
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
from repopilot.workspace import create_run_workspace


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
    """奇数次返回 write_file 工具调用，偶数次返回最终总结。"""

    def __init__(self, path: str):
        self.path = path
        self.invocations = 0

    def bind_tools(self, tools):
        assert any(tool["function"]["name"] == "write_file" for tool in tools)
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


class _FakeFrontendGate:
    def __init__(self, results):
        self.results = list(results)
        self.run_count = 0

    def run(self, **kwargs):
        self.run_count += 1
        return self.results[min(self.run_count - 1, len(self.results) - 1)]


class _FakeBackendGate:
    def __init__(self, results):
        self.results = list(results)
        self.run_count = 0

    def run(self, **kwargs):
        self.run_count += 1
        return self.results[min(self.run_count - 1, len(self.results) - 1)]


def _frontend_pass() -> FrontendGateResult:
    return FrontendGateResult(passed=True, build_ok=True, api_ok=True)


def _backend_pass() -> GateResult:
    return GateResult(passed=True, pytest_ok=True, contract_ok=True)


def _build_agents(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    Repo.init(workspace)
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    registry = build_default_registry(workspace)
    manager = ManagerAgent(_FakeStructuredModel(_plan()), logger)
    architect = ArchitectAgent(_FakeStructuredModel(_architecture()), workspace, logger)
    frontend = FrontendAgent(_FakeToolModel("frontend/src/api/students.js"), registry, logger)
    backend = BackendAgent(_FakeToolModel("backend/app/main.py"), registry, logger)
    return workspace, logger, manager, architect, frontend, backend


def _invoke(graph, workspace):
    return graph.invoke(
        {
            "requirement": "做一个学生信息管理系统",
            "run_id": workspace.name,
            "frontend_attempts": 0,
            "backend_attempts": 0,
            "attempts": 0,
            "auto_approve": True,
        }
    )


def test_parallel_generation_and_git_commits(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate([_frontend_pass()])
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)
    result = _invoke(graph, workspace)

    assert result["status"] == "done"
    assert result["frontend_attempts"] == 1
    assert result["backend_attempts"] == 1
    assert (workspace / "contract" / "openapi.json").is_file()
    assert (workspace / "contract" / "meta.json").is_file()
    assert result["contract_version"].startswith("v1-")
    assert len(result["contract_hash"]) == 64
    assert (workspace / "frontend" / "src" / "api" / "students.js").is_file()
    assert (workspace / "backend" / "app" / "main.py").is_file()
    assert result["frontend_manifest"] == "manifests/frontend.json"
    assert result["backend_manifest"] == "manifests/backend.json"
    assert (workspace / "manifests" / "frontend.json").is_file()
    assert (workspace / "manifests" / "backend.json").is_file()
    assert len(list(Repo(workspace).iter_commits())) >= 2


def test_retry_only_failed_side(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate(
        [
            FrontendGateResult(
                passed=False,
                build_ok=False,
                api_ok=True,
                build_output="build failed",
            ),
            _frontend_pass(),
        ]
    )
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)
    result = _invoke(graph, workspace)

    assert result["status"] == "done"
    assert result["frontend_attempts"] == 2
    assert result["backend_attempts"] == 1
    assert fg.run_count == 2
    assert bg.run_count == 1


def test_retry_only_backend_side(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate([_frontend_pass()])
    bg = _FakeBackendGate(
        [
            GateResult(
                passed=False,
                pytest_ok=False,
                contract_ok=True,
                pytest_output="1 failed",
            ),
            _backend_pass(),
        ]
    )

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)
    result = _invoke(graph, workspace)

    assert result["status"] == "done"
    assert result["frontend_attempts"] == 1
    assert result["backend_attempts"] == 2
    assert fg.run_count == 1
    assert bg.run_count == 2
    assert result["frontend_result"]
    assert result["backend_result"]


def test_both_sides_fail_and_retry(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate(
        [
            FrontendGateResult(passed=False, build_ok=False, api_ok=True, build_output="boom"),
            _frontend_pass(),
        ]
    )
    bg = _FakeBackendGate(
        [
            GateResult(passed=False, pytest_ok=False, contract_ok=True, pytest_output="fail"),
            _backend_pass(),
        ]
    )

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)
    result = _invoke(graph, workspace)

    assert result["status"] == "done"
    assert result["frontend_attempts"] == 2
    assert result["backend_attempts"] == 2
    assert fg.run_count == 2
    assert bg.run_count == 2
    assert result["frontend_gate"].passed is True
    assert result["backend_gate"].passed is True
    assert result["frontend_result"]
    assert result["backend_result"]


def test_concurrent_runs_isolated(tmp_path):
    from repopilot.checkpoint import create_checkpointer

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    ws_a, _la, m_a, ar_a, fe_a, be_a = _build_agents(root_a)
    ws_b, _lb, m_b, ar_b, fe_b, be_b = _build_agents(root_b)
    checkpointer = create_checkpointer(str(tmp_path / "cp.db"))
    fg_a, bg_a = _FakeFrontendGate([_frontend_pass()]), _FakeBackendGate([_backend_pass()])
    fg_b, bg_b = _FakeFrontendGate([_frontend_pass()]), _FakeBackendGate([_backend_pass()])
    graph_a = build_graph(m_a, ar_a, fe_a, be_a, fg_a, bg_a, checkpointer=checkpointer)
    graph_b = build_graph(m_b, ar_b, fe_b, be_b, fg_b, bg_b, checkpointer=checkpointer)

    state_a = {
        "requirement": "需求A",
        "run_id": ws_a.name,
        "frontend_attempts": 0,
        "backend_attempts": 0,
        "attempts": 0,
        "auto_approve": True,
    }
    state_b = {**state_a, "requirement": "需求B", "run_id": ws_b.name}
    result_a = graph_a.invoke(
        state_a, config={"configurable": {"thread_id": ws_a.name}}
    )
    result_b = graph_b.invoke(
        state_b, config={"configurable": {"thread_id": ws_b.name}}
    )

    assert result_a["status"] == "done"
    assert result_b["status"] == "done"
    assert result_a["run_id"] == ws_a.name
    assert result_b["run_id"] == ws_b.name
    assert ws_a != ws_b
    assert (ws_a / "contract" / "openapi.json").is_file()
    assert (ws_b / "contract" / "openapi.json").is_file()
    assert (ws_a / "manifests" / "backend.json").is_file()
    assert (ws_b / "manifests" / "backend.json").is_file()
    assert result_a["contract_hash"] == result_b["contract_hash"]


def test_fails_after_max_attempts(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate(
        [FrontendGateResult(passed=False, build_ok=False, api_ok=True, build_output="boom")]
    )
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=2)
    result = _invoke(graph, workspace)

    assert result["status"] == "failed"
    assert result["frontend_attempts"] == 2
    assert result["backend_attempts"] == 1
    assert fg.run_count == 2
    assert bg.run_count == 1


class _SequenceStructuredModel:
    def __init__(self, results):
        self.results = list(results)
        self.invocations = 0

    def with_structured_output(self, schema, **kwargs):
        parent = self

        class _Runner:
            def invoke(self, messages):
                index = min(parent.invocations, len(parent.results) - 1)
                parent.invocations += 1
                return parent.results[index]

        return _Runner()


def _invalid_arch() -> ArchitectOutput:
    return ArchitectOutput(
        summary="bad",
        auth_required=False,
        entities=[],
        schemas=[],
        endpoints=[],
        frontend_pages=[],
    )


def test_architect_retry_on_invalid_design(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    Repo.init(workspace)
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    registry = build_default_registry(workspace)
    manager = ManagerAgent(_FakeStructuredModel(_plan()), logger)
    architect_model = _SequenceStructuredModel([_invalid_arch(), _invalid_arch(), _architecture()])
    architect = ArchitectAgent(architect_model, workspace, logger)
    frontend = FrontendAgent(_FakeToolModel("frontend/src/api/students.js"), registry, logger)
    backend = BackendAgent(_FakeToolModel("backend/app/main.py"), registry, logger)
    fg = _FakeFrontendGate([_frontend_pass()])
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)
    result = _invoke(graph, workspace)

    assert result["status"] == "done"
    assert result["architect_attempts"] == 2
    assert architect_model.invocations == 3


def test_architect_failure_exhausted(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    Repo.init(workspace)
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    registry = build_default_registry(workspace)
    manager = ManagerAgent(_FakeStructuredModel(_plan()), logger)
    architect = ArchitectAgent(_SequenceStructuredModel([_invalid_arch()]), workspace, logger)
    frontend = FrontendAgent(_FakeToolModel("frontend/src/api/students.js"), registry, logger)
    backend = BackendAgent(_FakeToolModel("backend/app/main.py"), registry, logger)
    fg = _FakeFrontendGate([_frontend_pass()])
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(
        manager, architect, frontend, backend, fg, bg, max_attempts=3, max_architect_attempts=2
    )
    result = _invoke(graph, workspace)

    assert result["status"] == "failed"
    assert result["failure_reason"] == "architect_failed"
    assert result["architect_attempts"] == 2
    assert fg.run_count == 0
    assert bg.run_count == 0
    assert not (workspace / "backend" / "app" / "main.py").exists()


def test_global_max_rounds_limit(tmp_path):
    workspace, _logger, manager, architect, frontend, backend = _build_agents(tmp_path)
    fg = _FakeFrontendGate(
        [
            FrontendGateResult(passed=False, build_ok=False, api_ok=True, build_output="boom"),
            _frontend_pass(),
        ]
    )
    bg = _FakeBackendGate([_backend_pass()])

    graph = build_graph(
        manager, architect, frontend, backend, fg, bg, max_attempts=3, max_rounds=1
    )
    result = _invoke(graph, workspace)

    assert result["status"] == "failed"
    assert result["failure_reason"] == "max_rounds_exceeded"
    assert result["attempts"] == 1
    assert fg.run_count == 1


def test_workspace_names_are_unique(tmp_path):
    first = create_run_workspace(tmp_path, "需求")
    second = create_run_workspace(tmp_path, "需求")
    assert first != second
    assert (second / ".git").exists()
    gitignore = (second / ".gitignore").read_text(encoding="utf-8")
    assert "frontend/node_modules/" in gitignore
    meta = json.loads((second / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["run_id"] == second.name
    assert meta["requirement"] == "需求"
    assert meta["created_at"]


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("REPOPILOT_MODEL_NAME", "demo-model")
    monkeypatch.setenv("REPOPILOT_MAX_ROUNDS", "3")
    monkeypatch.setenv("REPOPILOT_NPM_REGISTRY", "https://registry.npmmirror.com")
    settings = Settings(_env_file=None)
    assert settings.model_name == "demo-model"
    assert settings.max_rounds == 3
    assert settings.npm_registry == "https://registry.npmmirror.com"
