from langchain_core.messages import AIMessage

from repopilot.agents.context_builder import ContextBuilder, truncate_text
from repopilot.agents.tool_agent import ToolLoopAgent
from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
)
from repopilot.schemas.plan import DevPlan, ModuleSpec, RequirementSpec
from repopilot.skills import build_default_registry


def _architecture() -> ArchitectOutput:
    return ArchitectOutput(
        summary="学生管理架构",
        auth_required=False,
        entities=[
            EntitySpec(
                name="Student",
                table_name="students",
                fields=[FieldSpec(name="id", type="integer")],
            )
        ],
        endpoints=[
            EndpointSpec(
                method="GET",
                path="/api/students",
                summary="列表",
                auth_required=False,
            )
        ],
    )


def _plan() -> DevPlan:
    return DevPlan(
        requirement=RequirementSpec(summary="学生管理"),
        modules=[ModuleSpec(name="学生管理", description="说明")],
        auth_required=False,
    )


def test_truncate_text_adds_notice():
    text = "x" * 100
    truncated = truncate_text(text, 20, hint="分段读取")
    assert truncated.startswith("x" * 20)
    assert "已截断" in truncated
    assert "分段读取" in truncated
    assert truncate_text("short", 20) == "short"


def test_manager_and_architect_messages():
    builder = ContextBuilder()
    manager_messages = builder.build_manager_messages("SYSTEM", "做一个系统")
    assert manager_messages == [("system", "SYSTEM"), ("human", "做一个系统")]

    messages = builder.build_architect_messages("SYS", _plan(), feedback="缺少接口")
    assert len(messages) == 3
    assert "缺少接口" in messages[2].content

    problems = builder.build_validation_feedback(["entities 为空", "endpoints 为空"])
    assert "entities 为空" in problems.content


def test_worker_messages_include_contract_and_feedback():
    builder = ContextBuilder()
    contract = {"openapi": "3.1.0", "paths": {"/api/students": {"get": {}}}}

    messages = builder.build_worker_messages(
        "SYS",
        "生成前端",
        _architecture(),
        contract,
        feedback_text="【构建失败】\n错误详情",
    )

    assert messages[0].content == "SYS"
    human = messages[1].content
    assert "生成前端" in human
    assert "/api/students" in human
    assert "构建失败" in human


def test_worker_messages_include_full_contract_and_respect_budget():
    builder = ContextBuilder(max_context_tokens=16000)
    contract = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "StudentOut": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                    },
                    "required": ["id", "name"],
                }
            }
        },
        "paths": {
            "/api/students": {
                "get": {
                    "security": [{"bearerAuth": []}],
                    "parameters": [
                        {"name": "page", "in": "query", "required": False, "schema": {"type": "integer"}}
                    ],
                    "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/StudentOut"}}}}},
                }
            }
        },
    }

    messages = builder.build_worker_messages("SYS", "生成后端", _architecture(), contract)

    human = messages[1].content
    assert "OpenAPI 契约" in human
    assert "/api/students" in human
    assert "StudentOut" in human
    assert "不要重复读取" in human

    # 预算极小时退化为摘要/裁剪，但任务目标与提示始终保留
    tight = ContextBuilder(max_context_tokens=120).build_worker_messages(
        "SYS", "生成后端", _architecture(), contract
    )
    tight_human = tight[1].content
    assert "生成后端" in tight_human
    assert "已截断" in tight_human or "内容已省略" in tight_human


def test_trim_tool_history_replaces_old_outputs():
    from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

    builder = ContextBuilder()
    messages = [SystemMessage(content="sys"), HumanMessage(content="task")]
    for index in range(12):
        messages.append(ToolMessage(content="x" * 1000, tool_call_id=f"call_{index}"))

    trimmed = builder.trim_tool_history(messages, keep_recent=4)

    assert len(trimmed) == len(messages)
    assert trimmed[2].content.startswith("[较早的工具输出已省略")
    assert trimmed[-1].content == "x" * 1000


def test_structured_gate_feedback_formatting():
    from repopilot.schemas.protocol import GateFeedback

    builder = ContextBuilder()
    feedback = GateFeedback(
        gate_name="backend",
        passed=False,
        failure_code="CONTRACT_MISMATCH",
        summary="后端实现与契约存在 1 处差异",
        affected_files=["backend/app/schemas.py"],
        failed_checks=["contract"],
        reproduction=["cd backend && python -m pytest -q"],
        log_ref="logs/contract-diff.json",
        details="缺少字段: token_type",
        attempt=2,
    )

    text = builder.format_backend_feedback(feedback)
    assert "CONTRACT_MISMATCH" in text
    assert "backend/app/schemas.py" in text
    assert "logs/contract-diff.json" in text
    assert "缺少字段: token_type" in text

    frontend_text = builder.format_frontend_feedback(feedback)
    assert "CONTRACT_MISMATCH" in frontend_text


def test_contract_json_is_bounded():
    builder = ContextBuilder(max_contract_json_chars=200)
    contract = {"paths": {f"/api/items{i}": {"get": {}} for i in range(100)}}

    text = builder._dump_contract(contract, "contract/openapi.json")

    assert "已截断" in text
    assert "contract/openapi.json" in text


def test_feedback_formatters():
    builder = ContextBuilder()
    backend_feedback = builder.format_backend_feedback(
        GateResult(
            passed=False,
            pytest_ok=False,
            contract_ok=False,
            contract_problems=["缺少接口: GET /api/students"],
            pytest_output="1 failed",
        )
    )
    assert "pytest 未通过" in backend_feedback
    assert "契约一致性未通过" in backend_feedback
    assert "缺少接口" in backend_feedback

    frontend_feedback = builder.format_frontend_feedback(
        FrontendGateResult(
            passed=False,
            build_ok=False,
            api_ok=False,
            api_problems=["缺少接口调用: GET /api/students"],
            build_output="build error",
        )
    )
    assert "npm run build 未通过" in frontend_feedback
    assert "接口调用覆盖未通过" in frontend_feedback


class _ReadingFakeModel:
    def __init__(self):
        self.messages_seen = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.messages_seen.append(list(messages))
        if len(self.messages_seen) == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "big.txt"},
                        "id": "call_1",
                    }
                ],
            )
        return AIMessage(content="完成")


def test_tool_loop_truncates_large_tool_output(tmp_path):
    (tmp_path / "big.txt").write_text("a" * 25000, encoding="utf-8")
    registry = build_default_registry(tmp_path)
    model = _ReadingFakeModel()
    agent = ToolLoopAgent(model, registry, max_steps=5)

    summary = agent._run_tool_loop([("human", "读取文件")])

    assert summary == "完成"
    second_messages = model.messages_seen[1]
    tool_message = second_messages[-1]
    assert tool_message.type == "tool"
    assert "已截断" in tool_message.content
    assert len(tool_message.content) < 13000
