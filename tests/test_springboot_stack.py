from git import Repo
from langchain_core.messages import AIMessage

from repopilot.agents.architect import ArchitectAgent, build_architect_system_prompt
from repopilot.agents.backend import BackendAgent
from repopilot.agents.context_builder import ContextBuilder
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import GateResult
from repopilot.gates.contract import compile_openapi
from repopilot.gates.frontend import FrontendGateResult
from repopilot.graph import build_graph
from repopilot.project_config import build_project_config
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


class _CapturingStructuredModel:
    def __init__(self, result):
        self.result = result
        self.messages: list = []

    def with_structured_output(self, schema, **kwargs):
        parent = self

        class _Runner:
            def invoke(self, messages):
                parent.messages.append(list(messages))
                return parent.result

        return _Runner()


class _CapturingToolModel:
    def __init__(self, path: str):
        self.path = path
        self.messages: list = []
        self.invocations = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.messages.append(list(messages))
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


class _RecordingGate:
    def __init__(self, result):
        self.result = result
        self.calls: list[dict] = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def test_architect_and_manager_prompts_follow_project_config():
    springboot = build_project_config("springboot").model_dump()
    fastapi = build_project_config("fastapi").model_dump()

    springboot_prompt = build_architect_system_prompt(springboot)
    assert "Java 17" in springboot_prompt
    assert "Spring Boot" in springboot_prompt
    assert "MyBatis-Plus" in springboot_prompt
    assert "FastAPI" in build_architect_system_prompt(fastapi)

    builder = ContextBuilder()
    messages = builder.build_manager_messages("SYS", "做一个系统", project_config=springboot)
    assert "Java 17" in messages[1][1]
    assert "Spring Boot" in messages[1][1]
    assert builder.build_manager_messages("SYS", "做一个系统") == [
        ("system", "SYS"),
        ("human", "做一个系统"),
    ]


def test_backend_agent_selects_prompt_by_stack(tmp_path):
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    registry = build_default_registry(tmp_path)
    architecture = _architecture()
    contract = compile_openapi(architecture)

    springboot_model = _CapturingToolModel("backend/pom.xml")
    springboot_agent = BackendAgent(springboot_model, registry, logger)
    springboot_agent.generate(
        architecture,
        contract,
        project_config=build_project_config("springboot").model_dump(),
    )
    springboot_prompt = springboot_model.messages[0][0].content
    assert "Spring Boot" in springboot_prompt
    assert "MyBatis-Plus" in springboot_prompt
    assert "springdoc" in springboot_prompt
    assert "FastAPI" not in springboot_prompt

    fastapi_model = _CapturingToolModel("backend/app/main.py")
    fastapi_agent = BackendAgent(fastapi_model, registry, logger)
    fastapi_agent.generate(
        architecture,
        contract,
        project_config=build_project_config("fastapi").model_dump(),
    )
    assert "FastAPI" in fastapi_model.messages[0][0].content


def test_workflow_propagates_project_config_to_agents(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    Repo.init(workspace)
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    manager_model = _CapturingStructuredModel(_plan())
    architect_model = _CapturingStructuredModel(_architecture())
    frontend_model = _CapturingToolModel("frontend/src/api/students.js")
    backend_model = _CapturingToolModel("backend/pom.xml")
    manager = ManagerAgent(manager_model, logger)
    architect = ArchitectAgent(architect_model, workspace, logger)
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
    fg = _RecordingGate(FrontendGateResult(passed=True, build_ok=True, api_ok=True))
    bg = _RecordingGate(GateResult(passed=True, pytest_ok=True, contract_ok=True, stack="springboot"))
    graph = build_graph(manager, architect, frontend, backend, fg, bg, max_attempts=3)

    result = graph.invoke(
        {
            "requirement": "做一个学生信息管理系统",
            "run_id": workspace.name,
            "project_config": build_project_config("springboot").model_dump(),
            "frontend_attempts": 0,
            "backend_attempts": 0,
            "attempts": 0,
            "auto_approve": True,
        }
    )

    assert result["status"] == "done"
    assert "Java 17" in manager_model.messages[0][1][1]
    assert "Spring Boot" in architect_model.messages[0][0].content
    assert "Spring Boot" in backend_model.messages[0][0].content
    assert "FastAPI" not in backend_model.messages[0][0].content
