import hashlib
import json
from pathlib import Path

import pytest
from git import Repo
from langchain_core.messages import AIMessage
from langgraph.types import Command

from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.budget import TokenTracker
from repopilot.checkpoint import create_checkpointer
from repopilot.config import Settings
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import GateResult
from repopilot.gates.contract import compile_openapi
from repopilot.gates.frontend import FrontendGateResult
from repopilot.graph.revision import build_revision_graph, next_contract_version
from repopilot.revision import (
    accept_revision,
    baseline_commit,
    compute_revision_diff,
    create_revision_workspace,
    load_project_context,
    next_revision_id,
    normalize_revision_plan,
    read_revisions,
    validate_revision_project,
)
from repopilot.revision.service import build_revision_initial_state, run_revision
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
    SchemaSpec,
)
from repopilot.schemas.plan import DevPlan, ModuleSpec, RequirementSpec
from repopilot.schemas.revision import RevisionPlan, RevisionRecord
from repopilot.skills import build_default_registry
from repopilot.workspace import commit_all, create_run_workspace, sha256_file
from repopilot.workspace.manifest import load_manifest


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
                fields=[
                    FieldSpec(name="id", type="integer"),
                    FieldSpec(name="name", type="string"),
                ],
            )
        ],
        schemas=[
            SchemaSpec(
                name="StudentOut",
                fields=[
                    FieldSpec(name="id", type="integer"),
                    FieldSpec(name="name", type="string"),
                ],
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


def _revised_architecture() -> ArchitectOutput:
    arch = _architecture()
    for schema in [*arch.entities, *arch.schemas]:
        schema.fields.append(FieldSpec(name="email", type="string", required=False))
    return arch


def _invalid_architecture() -> ArchitectOutput:
    return ArchitectOutput(
        summary="bad",
        auth_required=False,
        entities=[],
        schemas=[],
        endpoints=[],
        frontend_pages=[],
    )


def _seed_project(root: Path) -> Path:
    workspace = create_run_workspace(root, "学生信息管理系统")
    plan = _plan()
    arch = _architecture()
    contract = compile_openapi(arch)
    (workspace / "plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    contract_dir = workspace / "contract"
    contract_dir.mkdir(parents=True, exist_ok=True)
    (contract_dir / "openapi.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (contract_dir / "architecture.json").write_text(
        arch.model_dump_json(indent=2), encoding="utf-8"
    )
    contract_hash = hashlib.sha256((contract_dir / "openapi.json").read_bytes()).hexdigest()
    version = f"v1-{contract_hash[:8]}"
    (contract_dir / "meta.json").write_text(
        json.dumps(
            {"version": version, "sha256": contract_hash, "created_at": "2026-01-01T00:00:00+00:00"},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    (workspace / "frontend" / "src" / "api").mkdir(parents=True)
    (workspace / "frontend" / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    (workspace / "frontend" / "src" / "api" / "students.js").write_text(
        "export const list = () => http.get('/api/students')\n", encoding="utf-8"
    )
    (workspace / "frontend" / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "frontend" / "node_modules" / "pkg" / "index.js").write_text(
        "// dep\n", encoding="utf-8"
    )
    (workspace / "backend" / "app").mkdir(parents=True)
    (workspace / "backend" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "backend" / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")
    (workspace / "backend" / "tests").mkdir(parents=True)
    (workspace / "backend" / "tests" / "test_api.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (workspace / "backend" / "app" / "__pycache__").mkdir()
    (workspace / "backend" / "app" / "__pycache__" / "main.cpython-313.pyc").write_bytes(b"pyc")
    (workspace / "backend" / "app.db").write_bytes(b"sqlite")
    (workspace / "gate_result.json").write_text(
        json.dumps(
            {
                "passed": True,
                "status": "done",
                "attempts": 1,
                "contract_version": version,
                "contract_hash": contract_hash,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    commit_all(workspace, "initial project")
    return workspace


class _FakeStructuredModel:
    def __init__(self, result):
        self.result = result
        self.invocations = 0

    def with_structured_output(self, schema, **kwargs):
        parent = self

        class _Runner:
            def invoke(self, messages):
                parent.invocations += 1
                return parent.result

        return _Runner()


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


class _FakeToolModel:
    def __init__(self, path: str, content: str = "// revised\n"):
        self.path = path
        self.content = content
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
                        "args": {"path": self.path, "content": self.content},
                        "id": f"call_{self.invocations}",
                    }
                ],
            )
        return AIMessage(content="修订完成")


class _RecordingGate:
    def __init__(self, results):
        self.results = list(results)
        self.calls: list[dict] = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        return self.results[min(len(self.calls) - 1, len(self.results) - 1)]


def _frontend_pass() -> FrontendGateResult:
    return FrontendGateResult(passed=True, build_ok=True, api_ok=True)


def _backend_pass() -> GateResult:
    return GateResult(passed=True, pytest_ok=True, contract_ok=True)


def _frontend_fail() -> FrontendGateResult:
    return FrontendGateResult(
        passed=False, build_ok=False, api_ok=True, build_output="build failed"
    )


def _backend_fail() -> GateResult:
    return GateResult(
        passed=False, pytest_ok=False, contract_ok=True, pytest_output="1 failed"
    )


def _build_revision_env(
    root: Path,
    canonical: Path,
    *,
    revision_id: str = "rev1",
    revision_plan: RevisionPlan | None = None,
    architect_output: ArchitectOutput | None = None,
    architect_model=None,
    frontend_path: str = "frontend/src/views/Students.vue",
    backend_path: str = "backend/app/routers/students.py",
) -> dict:
    base_revision = read_revisions(canonical)["current_revision"]
    workspace = create_revision_workspace(
        root, canonical, revision_id, base_revision=base_revision
    )
    project_context = load_project_context(canonical)
    logger = EventLogger(workspace / "events.jsonl", echo=False, run_id=workspace.name)
    plan = revision_plan or RevisionPlan(
        scope="frontend", user_request="调整学生列表页面", reason="仅页面布局变化"
    )
    manager_model = _FakeStructuredModel(plan)
    architect_model = architect_model or _FakeStructuredModel(
        architect_output or _revised_architecture()
    )
    manager = ManagerAgent(manager_model, logger)
    architect = ArchitectAgent(architect_model, workspace, logger)
    frontend_model = _FakeToolModel(frontend_path)
    backend_model = _FakeToolModel(backend_path)
    frontend = FrontendAgent(
        frontend_model,
        build_default_registry(workspace, write_prefixes=("frontend",)),
        logger,
    )
    backend = BackendAgent(
        backend_model,
        build_default_registry(workspace, write_prefixes=("backend",)),
        logger,
    )
    return {
        "workspace": workspace,
        "project_context": project_context,
        "logger": logger,
        "manager": manager,
        "architect": architect,
        "frontend": frontend,
        "backend": backend,
        "manager_model": manager_model,
        "architect_model": architect_model,
        "frontend_model": frontend_model,
        "backend_model": backend_model,
        "base_revision": base_revision,
    }


def _initial_state(env: dict, canonical: Path, *, user_request: str, auto_approve: bool) -> dict:
    return build_revision_initial_state(
        env["project_context"],
        project_run_id=canonical.name,
        revision_workspace=env["workspace"],
        revision_id=env["workspace"].name.rsplit("--", 1)[-1],
        base_revision=env["base_revision"],
        user_request=user_request,
        auto_approve=auto_approve,
    )


def test_revision_rejects_stack_change_request(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    plan = RevisionPlan(
        scope="architect",
        user_request="把后端技术栈换成 Go",
        reason="技术栈迁移",
        stack_change_required=True,
    )
    env = _build_revision_env(root, canonical, revision_plan=plan)
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="把后端技术栈换成 Go", auto_approve=True)
    )

    assert result["status"] == "failed"
    assert result["failure_reason"] == "stack_change_unsupported"
    assert env["architect_model"].invocations == 0
    assert fg.calls == []
    assert bg.calls == []


def test_revision_frontend_only(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(
        root,
        canonical,
        revision_plan=RevisionPlan(
            scope="frontend", user_request="调整学生列表页面布局", reason="只改页面"
        ),
    )
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="调整学生列表页面布局", auto_approve=True)
    )

    assert result["status"] == "done"
    assert result["revision_scope"] == "frontend"
    assert result["active_frontend"] is True
    assert result["active_backend"] is False
    assert env["frontend_model"].invocations == 2
    assert env["backend_model"].invocations == 0
    assert env["architect_model"].invocations == 0
    assert result["contract_version"] == env["project_context"]["contract_version"]
    assert result["contract_hash"] == env["project_context"]["contract_hash"]
    assert result["frontend_attempts"] == 1
    assert result["backend_attempts"] == 0
    assert (env["workspace"] / "frontend" / "src" / "views" / "Students.vue").is_file()
    assert fg.calls == [
        {
            "attempt": 1,
            "expected_contract_hash": env["project_context"]["contract_hash"],
            "manifest_path": "manifests/frontend.json",
        }
    ]
    assert bg.calls == [
        {
            "attempt": 0,
            "expected_contract_hash": env["project_context"]["contract_hash"],
            "manifest_path": "manifests/backend.json",
        }
    ]
    assert load_manifest(env["workspace"], "manifests/frontend.json").attempt == 1
    assert load_manifest(env["workspace"], "manifests/backend.json").attempt == 0
    assert read_revisions(canonical)["current_revision"] == "initial"
    assert not (canonical / "revisions.json").exists()


def test_revision_backend_only(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(
        root,
        canonical,
        revision_plan=RevisionPlan(
            scope="backend", user_request="调整后端查询逻辑", reason="契约不变，仅后端逻辑"
        ),
    )
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="调整后端查询逻辑", auto_approve=True)
    )

    assert result["status"] == "done"
    assert result["revision_scope"] == "backend"
    assert result["active_frontend"] is False
    assert result["active_backend"] is True
    assert env["frontend_model"].invocations == 0
    assert env["backend_model"].invocations == 2
    assert env["architect_model"].invocations == 0
    assert result["contract_version"] == env["project_context"]["contract_version"]
    assert result["frontend_attempts"] == 0
    assert result["backend_attempts"] == 1
    assert (env["workspace"] / "backend" / "app" / "routers" / "students.py").is_file()
    assert fg.calls[0]["attempt"] == 0
    assert bg.calls[0]["attempt"] == 1
    assert load_manifest(env["workspace"], "manifests/frontend.json").attempt == 0
    assert load_manifest(env["workspace"], "manifests/backend.json").attempt == 1


def test_revision_contract_change_forces_architect_and_approval(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    plan = RevisionPlan(
        scope="frontend",
        user_request="给学生增加邮箱字段",
        reason="只改页面",
        contract_change=True,
    )
    env = _build_revision_env(root, canonical, revision_plan=plan)
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    checkpointer = create_checkpointer(str(tmp_path / "cp.db"))
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
        checkpointer=checkpointer,
    )
    config = {"configurable": {"thread_id": f"{canonical.name}:rev1"}}
    state = _initial_state(env, canonical, user_request="给学生增加邮箱字段", auto_approve=False)
    result = graph.invoke(state, config=config)

    assert result["revision_scope"] == "architect"
    assert env["architect_model"].invocations == 1
    assert env["frontend_model"].invocations == 0
    assert env["backend_model"].invocations == 0
    pending = result.get("__interrupt__")
    assert pending and pending[0].value["type"] == "contract_approval"
    payload = pending[0].value
    assert payload["revision_id"] == "rev1"
    assert payload["base_revision"] == "initial"
    new_version = payload["contract_version"]
    assert new_version.startswith("v2-")
    meta = json.loads((env["workspace"] / "contract" / "meta.json").read_text(encoding="utf-8"))
    assert meta["version"] == new_version
    assert meta["revision_id"] == "rev1"
    new_hash = sha256_file(env["workspace"] / "contract" / "openapi.json")
    assert payload["contract_hash"] == new_hash
    assert new_hash != env["project_context"]["contract_hash"]

    result = graph.invoke(
        Command(resume={"approved": True, "reviewer": "tester"}), config=config
    )
    assert result["status"] == "done"
    assert result["contract_approved"] is True
    assert env["frontend_model"].invocations == 2
    assert env["backend_model"].invocations == 2
    assert fg.calls[0]["attempt"] == 1
    assert bg.calls[0]["attempt"] == 1
    assert fg.calls[0]["expected_contract_hash"] == new_hash
    assert bg.calls[0]["expected_contract_hash"] == new_hash
    pending = result.get("__interrupt__")
    assert pending and pending[0].value["type"] == "delivery_approval"
    assert pending[0].value["revision_id"] == "rev1"
    assert pending[0].value["scope"] == "architect"

    result = graph.invoke(Command(resume={"approved": True}), config=config)
    assert result["status"] == "done"
    assert result["delivery_approved"] is True
    assert load_manifest(env["workspace"], "manifests/frontend.json").attempt == 1
    assert load_manifest(env["workspace"], "manifests/backend.json").attempt == 1
    assert load_manifest(env["workspace"], "manifests/frontend.json").contract_version == new_version


def test_revision_both_scope_without_contract_change(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(
        root,
        canonical,
        revision_plan=RevisionPlan(
            scope="both", user_request="列表筛选与页面联动", reason="前后端逻辑变化，契约不变"
        ),
    )
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="列表筛选与页面联动", auto_approve=True)
    )

    assert result["status"] == "done"
    assert result["revision_scope"] == "both"
    assert env["architect_model"].invocations == 0
    assert env["frontend_model"].invocations == 2
    assert env["backend_model"].invocations == 2
    assert result["contract_version"] == env["project_context"]["contract_version"]
    assert fg.calls[0]["attempt"] == 1
    assert bg.calls[0]["attempt"] == 1


def test_revision_frontend_retry_only_active_side(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(root, canonical)
    fg = _RecordingGate([_frontend_fail(), _frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="调整学生列表页面", auto_approve=True)
    )

    assert result["status"] == "done"
    assert env["frontend_model"].invocations == 4
    assert env["backend_model"].invocations == 0
    assert result["frontend_attempts"] == 2
    assert result["backend_attempts"] == 0
    assert [call["attempt"] for call in fg.calls] == [1, 2]
    assert [call["attempt"] for call in bg.calls] == [0]


def test_revision_inactive_side_regression_fails(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(root, canonical)
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_fail()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="调整学生列表页面", auto_approve=True)
    )

    assert result["status"] == "failed"
    assert result["failure_reason"] == "backend_regression_failed"
    assert env["backend_model"].invocations == 0
    assert len(fg.calls) == 1
    assert len(bg.calls) == 1


def test_revision_architect_retry_and_exhaustion(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(
        root,
        canonical,
        revision_plan=RevisionPlan(
            scope="architect", user_request="改契约", reason="契约变化", contract_change=True
        ),
        architect_model=_SequenceStructuredModel(
            [_invalid_architecture(), _invalid_architecture(), _revised_architecture()]
        ),
    )
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
        max_architect_attempts=2,
    )
    result = graph.invoke(
        _initial_state(env, canonical, user_request="改契约", auto_approve=True)
    )
    assert result["status"] == "done"
    assert result["architect_attempts"] == 2
    assert env["architect_model"].invocations == 3
    assert result["contract_version"].startswith("v2-")

    # 持续无效输出：耗尽 architect 重试次数后失败，不进入 Worker
    root2 = tmp_path / "workspaces2"
    canonical2 = _seed_project(root2)
    env2 = _build_revision_env(
        root2,
        canonical2,
        revision_plan=RevisionPlan(
            scope="architect", user_request="改契约", reason="契约变化", contract_change=True
        ),
        architect_model=_SequenceStructuredModel([_invalid_architecture()]),
    )
    fg2 = _RecordingGate([_frontend_pass()])
    bg2 = _RecordingGate([_backend_pass()])
    graph2 = build_revision_graph(
        env2["manager"],
        env2["architect"],
        env2["frontend"],
        env2["backend"],
        fg2,
        bg2,
        env2["project_context"],
        max_attempts=3,
        max_architect_attempts=2,
    )
    result2 = graph2.invoke(
        _initial_state(env2, canonical2, user_request="改契约", auto_approve=True)
    )
    assert result2["status"] == "failed"
    assert result2["failure_reason"] == "architect_failed"
    assert result2["architect_attempts"] == 2
    assert env2["frontend_model"].invocations == 0
    assert env2["backend_model"].invocations == 0
    assert fg2.calls == []
    assert bg2.calls == []


def test_revision_contract_rejected(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    env = _build_revision_env(
        root,
        canonical,
        revision_plan=RevisionPlan(
            scope="architect", user_request="改契约", reason="契约变化", contract_change=True
        ),
    )
    fg = _RecordingGate([_frontend_pass()])
    bg = _RecordingGate([_backend_pass()])
    checkpointer = create_checkpointer(str(tmp_path / "cp.db"))
    graph = build_revision_graph(
        env["manager"],
        env["architect"],
        env["frontend"],
        env["backend"],
        fg,
        bg,
        env["project_context"],
        max_attempts=3,
        checkpointer=checkpointer,
    )
    config = {"configurable": {"thread_id": f"{canonical.name}:rev1"}}
    result = graph.invoke(
        _initial_state(env, canonical, user_request="改契约", auto_approve=False), config=config
    )
    assert result.get("__interrupt__")
    result = graph.invoke(
        Command(resume={"approved": False, "comment": "字段设计不合理"}), config=config
    )
    assert result["status"] == "rejected"
    assert result["failure_reason"] == "contract_rejected"
    assert env["frontend_model"].invocations == 0
    assert env["backend_model"].invocations == 0
    assert fg.calls == []
    assert bg.calls == []


def test_create_revision_workspace_isolated_copy(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    rev = create_revision_workspace(root, canonical, "rev1", base_revision="initial")

    assert rev.name == f"{canonical.name}--rev1"
    meta = json.loads((rev / "revision_meta.json").read_text(encoding="utf-8"))
    assert meta["project_run_id"] == canonical.name
    assert meta["revision_id"] == "rev1"
    assert meta["base_revision"] == "initial"
    assert (rev / "plan.json").is_file()
    assert (rev / "run_meta.json").is_file()
    assert (rev / "contract" / "openapi.json").is_file()
    assert (rev / "frontend" / "src" / "api" / "students.js").is_file()
    assert (rev / "backend" / "app" / "main.py").is_file()
    assert not (rev / "frontend" / "node_modules").exists()
    assert not (rev / "backend" / "app" / "__pycache__").exists()
    assert not (rev / "backend" / "app.db").exists()
    assert (rev / ".git").is_dir()
    assert baseline_commit(rev)
    contract_meta = json.loads((rev / "contract" / "meta.json").read_text(encoding="utf-8"))
    for side in ("frontend", "backend"):
        manifest = load_manifest(rev, f"manifests/{side}.json")
        assert manifest.run_id == rev.name
        assert manifest.attempt == 0
        assert manifest.contract_version == contract_meta["version"]

    # 隔离：修改修订工作区不影响原项目
    (rev / "frontend" / "src" / "api" / "students.js").write_text("// changed\n", encoding="utf-8")
    assert (
        canonical / "frontend" / "src" / "api" / "students.js"
    ).read_text(encoding="utf-8") != "// changed\n"
    with pytest.raises(FileExistsError):
        create_revision_workspace(root, canonical, "rev1", base_revision="initial")


def test_accept_revision_merges_and_tracks_versions(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    plan = RevisionPlan(
        scope="frontend", user_request="调整页面", reason="页面变化", change_summary="调整页面"
    )

    rev1 = create_revision_workspace(root, canonical, "rev1", base_revision="initial")
    base1 = baseline_commit(rev1)
    (rev1 / "frontend" / "src" / "views").mkdir(parents=True)
    (rev1 / "frontend" / "src" / "views" / "Students.vue").write_text(
        "<template>v1</template>\n", encoding="utf-8"
    )
    record1 = RevisionRecord(
        revision_id="rev1",
        run_id=canonical.name,
        thread_id=f"{canonical.name}:rev1",
        base_revision="initial",
        scope="frontend",
        user_request="调整页面",
        workspace=str(rev1),
    )
    diff_stat, patch = compute_revision_diff(rev1, base1)
    (rev1 / "diff.patch").write_text(patch, encoding="utf-8")
    record1 = accept_revision(
        canonical, rev1, "rev1", record1, plan, {"passed": True, "status": "done"}, diff_stat=diff_stat
    )

    assert record1.status == "accepted"
    assert record1.git_commit
    data = read_revisions(canonical)
    assert data["current_revision"] == "rev1"
    assert [item["revision_id"] for item in data["revisions"]] == ["rev1"]
    assert data["revisions"][0]["status"] == "accepted"
    assert (
        canonical / "frontend" / "src" / "views" / "Students.vue"
    ).read_text(encoding="utf-8") == "<template>v1</template>\n"
    assert (canonical / "frontend" / "node_modules" / "pkg" / "index.js").is_file()
    rev_dir = canonical / "revisions" / "rev1"
    for name in (
        "revision_plan.json",
        "gate_result.json",
        "diff.patch",
        "revision_record.json",
    ):
        assert (rev_dir / name).is_file()
    assert json.loads((canonical / "gate_result.json").read_text(encoding="utf-8"))["passed"] is True
    assert next_revision_id(canonical, root) == "rev2"

    rev2 = create_revision_workspace(root, canonical, "rev2", base_revision="rev1")
    meta2 = json.loads((rev2 / "revision_meta.json").read_text(encoding="utf-8"))
    assert meta2["base_revision"] == "rev1"
    (rev2 / "backend" / "app" / "main.py").write_text("app = 'v2'\n", encoding="utf-8")
    record2 = RevisionRecord(
        revision_id="rev2",
        run_id=canonical.name,
        thread_id=f"{canonical.name}:rev2",
        base_revision="rev1",
        scope="backend",
        user_request="调整后端",
        workspace=str(rev2),
    )
    record2 = accept_revision(
        canonical, rev2, "rev2", record2, plan, {"passed": True, "status": "done"}
    )
    assert record2.status == "accepted"
    data = read_revisions(canonical)
    assert data["current_revision"] == "rev2"
    assert [item["revision_id"] for item in data["revisions"]] == ["rev1", "rev2"]
    assert data["revisions"][1]["base_revision"] == "rev1"
    assert (canonical / "backend" / "app" / "main.py").read_text(encoding="utf-8") == "app = 'v2'\n"

    # base_revision 冲突：基于 initial 的 rev3 不能合并到 rev2
    rev3 = create_revision_workspace(root, canonical, "rev3", base_revision="initial")
    before = (canonical / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    (rev3 / "backend" / "app" / "main.py").write_text("app = 'conflict'\n", encoding="utf-8")
    record3 = RevisionRecord(
        revision_id="rev3",
        run_id=canonical.name,
        thread_id=f"{canonical.name}:rev3",
        base_revision="initial",
        scope="backend",
        user_request="冲突",
        workspace=str(rev3),
    )
    with pytest.raises(ValueError, match="base_revision 冲突"):
        accept_revision(
            canonical, rev3, "rev3", record3, plan, {"passed": True, "status": "done"}
        )
    assert (canonical / "backend" / "app" / "main.py").read_text(encoding="utf-8") == before
    assert read_revisions(canonical)["current_revision"] == "rev2"
    assert next_revision_id(canonical, root) == "rev4"


def test_next_revision_id_skips_existing_directories(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    assert next_revision_id(canonical, root) == "rev1"
    (root / f"{canonical.name}--rev1").mkdir()
    assert next_revision_id(canonical, root) == "rev2"


def test_normalize_revision_plan_rules():
    context = {
        "files": ["frontend/src/App.vue", "backend/app/main.py", "contract/openapi.json"]
    }

    plan = RevisionPlan(
        scope="frontend",
        user_request="调整页面",
        reason="页面变化",
        affected_files=["frontend/src/App.vue", "frontend/src/missing.vue"],
        required_agents=["frontend"],
    )
    normalized, notes = normalize_revision_plan(plan, context)
    assert normalized.scope == "frontend"
    assert normalized.affected_files == ["frontend/src/App.vue"]
    assert normalized.required_agents == ["frontend"]
    assert any("不存在" in note for note in notes)

    plan = RevisionPlan(scope="frontend", user_request="x", reason="r", contract_change=True)
    normalized, notes = normalize_revision_plan(plan, context)
    assert normalized.scope == "architect"
    assert set(normalized.required_agents) == {"architect", "frontend", "backend"}
    assert any("contract_change" in note for note in notes)

    plan = RevisionPlan(scope="frontend", user_request="x", reason="r", database_change=True)
    assert normalize_revision_plan(plan, context)[0].scope == "architect"

    plan = RevisionPlan(
        scope="backend",
        user_request="x",
        reason="r",
        affected_files=["contract/openapi.json"],
    )
    assert normalize_revision_plan(plan, context)[0].scope == "architect"

    plan = RevisionPlan(scope="frontend", user_request="x", reason="r", risk_level="high")
    assert normalize_revision_plan(plan, context)[0].scope == "architect"

    plan = RevisionPlan(scope="backend", user_request="x", reason="r", confidence=0.5)
    normalized, _ = normalize_revision_plan(plan, context)
    assert normalized.scope == "architect"
    assert set(normalized.required_agents) == {"architect", "frontend", "backend"}

    plan = RevisionPlan(scope="both", user_request="x", reason="r", required_agents=[])
    normalized, _ = normalize_revision_plan(plan, context)
    assert normalized.scope == "both"
    assert normalized.required_agents == ["frontend", "backend"]
    assert normalized.change_summary == "x"


def test_validate_revision_project_requires_done_gate(tmp_path):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    assert validate_revision_project(canonical) == []
    gate = json.loads((canonical / "gate_result.json").read_text(encoding="utf-8"))
    gate["status"] = "failed"
    gate["passed"] = False
    (canonical / "gate_result.json").write_text(json.dumps(gate), encoding="utf-8")
    problems = validate_revision_project(canonical)
    assert any("不能发起修订" in problem for problem in problems)
    missing = root / "missing"
    assert validate_revision_project(missing) == [f"工作区不存在: {missing}"]


def test_next_contract_version():
    assert next_contract_version("v1-abcdef12", "0123456789abcdef") == "v2-01234567"
    assert next_contract_version("v9-abcdef12", "0123456789abcdef") == "v10-01234567"
    assert next_contract_version(None, "0123456789abcdef") == "v2-01234567"


def _settings(tmp_path: Path, root: Path) -> Settings:
    return Settings(
        _env_file=None,
        workspace_root=root,
        db_url=f"sqlite:///{tmp_path / 'cp.db'}",
        token_budget=100000,
    )


class _FakeRevisionGraph:
    def __init__(self, root: Path, result: dict, *, mutate: bool = True):
        self.root = root
        self.result = result
        self.mutate = mutate

    def invoke(self, state, config=None):
        if self.mutate:
            workspace = self.root / state["run_id"]
            target = workspace / "frontend" / "src" / "api" / "students.js"
            target.write_text(
                target.read_text(encoding="utf-8") + "// broken change\n", encoding="utf-8"
            )
        return dict(self.result)


def _revision_result(
    status: str,
    failure_reason: str | None,
    revision_plan: RevisionPlan,
    context: dict,
    *,
    frontend_gate=None,
    backend_gate=None,
    scope: str = "frontend",
    frontend_attempts: int = 1,
    backend_attempts: int = 0,
    attempts: int = 1,
) -> dict:
    return {
        "status": status,
        "failure_reason": failure_reason,
        "attempts": attempts,
        "revision_plan": revision_plan.model_dump(),
        "revision_scope": scope,
        "plan": context["plan"],
        "architecture": context["architecture"],
        "contract": context["contract"],
        "contract_version": context["contract_version"],
        "contract_hash": context["contract_hash"],
        "frontend_gate": frontend_gate or _frontend_pass(),
        "backend_gate": backend_gate or _backend_pass(),
        "frontend_attempts": frontend_attempts,
        "backend_attempts": backend_attempts,
        "contract_approved": None,
        "delivery_approved": None,
    }


def test_run_revision_failure_keeps_canonical_and_records(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    before_contract = sha256_file(canonical / "contract" / "openapi.json")
    before_frontend = (canonical / "frontend" / "src" / "api" / "students.js").read_text(
        encoding="utf-8"
    )
    before_commits = len(list(Repo(canonical).iter_commits()))
    context = load_project_context(canonical)
    plan = RevisionPlan(
        scope="frontend",
        user_request="调整学生页面",
        reason="页面变化",
        change_summary="调整学生页面",
    )
    result = _revision_result(
        "failed",
        "frontend_attempts_exhausted",
        plan,
        context,
        frontend_gate=FrontendGateResult(
            passed=False, build_ok=False, api_ok=True, build_output="boom"
        ),
    )
    graph = _FakeRevisionGraph(root, result)
    tracker = TokenTracker(budget=100000)
    monkeypatch.setattr(
        "repopilot.revision.service.build_revision_runtime", lambda *a, **k: (graph, tracker)
    )
    summary = run_revision(
        _settings(tmp_path, root),
        object(),
        canonical.name,
        "调整学生页面",
        auto_approve=True,
        workspace_root=root,
    )

    assert summary["accepted"] is False
    assert summary["status"] == "failed"
    assert summary["failure_reason"] == "frontend_attempts_exhausted"
    rev_ws = root / f"{canonical.name}--rev1"
    assert summary["revision_workspace"] == rev_ws
    record = json.loads((rev_ws / "revision_record.json").read_text(encoding="utf-8"))
    assert record["status"] == "failed"
    assert record["failure_reason"] == "frontend_attempts_exhausted"
    assert record["base_revision"] == "initial"
    assert record["workspace"] == str(rev_ws)
    assert (rev_ws / "diff.patch").is_file()
    assert "broken change" in (rev_ws / "diff.patch").read_text(encoding="utf-8")
    assert (rev_ws / "revision_plan.json").is_file()
    assert (rev_ws / "events.jsonl").is_file()
    gate = json.loads((rev_ws / "gate_result.json").read_text(encoding="utf-8"))
    assert gate["passed"] is False
    assert gate["revision_id"] == "rev1"
    assert gate["scope"] == "frontend"
    assert not (canonical / "revisions.json").exists()
    assert not (canonical / "revisions").exists()
    assert sha256_file(canonical / "contract" / "openapi.json") == before_contract
    assert (canonical / "frontend" / "src" / "api" / "students.js").read_text(
        encoding="utf-8"
    ) == before_frontend
    assert len(list(Repo(canonical).iter_commits())) == before_commits


def test_run_revision_rejection_keeps_canonical(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    before_contract = sha256_file(canonical / "contract" / "openapi.json")
    context = load_project_context(canonical)
    plan = RevisionPlan(
        scope="architect",
        user_request="修改契约",
        reason="契约变化",
        contract_change=True,
    )
    result = _revision_result(
        "rejected",
        "contract_rejected",
        plan,
        context,
        scope="architect",
        frontend_attempts=0,
        backend_attempts=0,
        attempts=0,
    )
    graph = _FakeRevisionGraph(root, result, mutate=False)
    tracker = TokenTracker(budget=100000)
    monkeypatch.setattr(
        "repopilot.revision.service.build_revision_runtime", lambda *a, **k: (graph, tracker)
    )
    summary = run_revision(
        _settings(tmp_path, root),
        object(),
        canonical.name,
        "修改契约",
        auto_approve=False,
        workspace_root=root,
    )

    assert summary["accepted"] is False
    assert summary["status"] == "rejected"
    rev_ws = root / f"{canonical.name}--rev1"
    record = json.loads((rev_ws / "revision_record.json").read_text(encoding="utf-8"))
    assert record["status"] == "rejected"
    assert record["failure_reason"] == "contract_rejected"
    assert record["scope"] == "architect"
    assert not (canonical / "revisions.json").exists()
    assert sha256_file(canonical / "contract" / "openapi.json") == before_contract


def test_run_revision_accepts_and_merges(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    canonical = _seed_project(root)
    context = load_project_context(canonical)
    plan = RevisionPlan(
        scope="frontend",
        user_request="调整学生页面",
        reason="页面变化",
        change_summary="调整学生页面",
    )
    result = _revision_result("done", None, plan, context)
    graph = _FakeRevisionGraph(root, result)
    tracker = TokenTracker(budget=100000)
    monkeypatch.setattr(
        "repopilot.revision.service.build_revision_runtime", lambda *a, **k: (graph, tracker)
    )
    summary = run_revision(
        _settings(tmp_path, root),
        object(),
        canonical.name,
        "调整学生页面",
        auto_approve=True,
        workspace_root=root,
    )

    assert summary["accepted"] is True
    assert summary["status"] == "done"
    assert summary["revision_id"] == "rev1"
    data = read_revisions(canonical)
    assert data["current_revision"] == "rev1"
    assert data["revisions"][0]["status"] == "accepted"
    assert data["revisions"][0]["git_commit"]
    assert "broken change" in (canonical / "frontend" / "src" / "api" / "students.js").read_text(
        encoding="utf-8"
    )
    assert (canonical / "revisions" / "rev1" / "diff.patch").is_file()
    assert (canonical / "revisions" / "rev1" / "revision_record.json").is_file()
    assert (canonical / "revisions" / "rev1" / "revision_plan.json").is_file()
    assert (canonical / "revisions" / "rev1" / "gate_result.json").is_file()
    assert (canonical / "frontend" / "node_modules" / "pkg" / "index.js").is_file()
