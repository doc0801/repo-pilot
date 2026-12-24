import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from repopilot.agents.base import BaseAgent
from repopilot.agents.context_builder import ContextBuilder, contract_digest, truncate_text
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


def _write_round(index: int, content: str = "x" * 800) -> list:
    return [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "write_file",
                    "args": {"path": f"backend/app/module_{index}.py", "content": content},
                    "id": f"call_{index}",
                }
            ],
        ),
        ToolMessage(content=f"已写入 backend/app/module_{index}.py", tool_call_id=f"call_{index}"),
    ]


def test_trim_tool_history_compresses_old_write_file_args():
    messages = [SystemMessage(content="sys"), HumanMessage(content="task")]
    for index in range(5):
        messages.extend(_write_round(index, content=f"code-{index}-" + "x" * 800))

    trimmed = ContextBuilder().trim_tool_history(messages)

    assert len(trimmed) == len(messages)
    # 最近 3 个 Assistant 工具轮次保持完整，较早轮次仅保留元数据
    old_ai = trimmed[2]
    old_call = old_ai.tool_calls[0]
    assert old_call["id"] == "call_0"
    assert old_call["name"] == "write_file"
    assert old_call["args"]["path"] == "backend/app/module_0.py"
    assert old_call["args"]["content_length"] == len("code-0-" + "x" * 800)
    assert len(old_call["args"]["content_sha256"]) == 64
    assert old_call["args"]["content"].startswith("[历史文件内容已压缩")
    assert ("code-0-" + "x" * 800) not in str(trimmed)

    # 最近窗口内的工具调用与输出不压缩
    assert trimmed[-2].tool_calls[0]["args"]["content"].startswith("code-4-")
    assert trimmed[-1].content.startswith("已写入")
    # ToolMessage 与 tool_call_id 配对关系保持不变
    assert trimmed[3].tool_call_id == old_call["id"]
    assert trimmed[-1].tool_call_id == trimmed[-2].tool_calls[0]["id"]

    # 幂等：再次裁剪不会重复改写
    trimmed_again = ContextBuilder().trim_tool_history(trimmed)
    assert trimmed_again[2].tool_calls[0]["args"] == old_call["args"]


def test_trim_tool_history_compresses_old_write_files_args():
    content = "file-a-content-" + "a" * 500
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="task"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "write_files",
                    "args": {
                        "files": [
                            {"path": "backend/A.java", "content": content},
                            {"path": "backend/B.java", "content": "b" * 100},
                        ]
                    },
                    "id": "batch_1",
                }
            ],
        ),
        ToolMessage(content="已写入 2 个文件", tool_call_id="batch_1"),
    ]
    for index in range(3):
        messages.extend(_write_round(index + 10))

    trimmed = ContextBuilder().trim_tool_history(messages)
    batch_call = trimmed[2].tool_calls[0]
    assert batch_call["id"] == "batch_1"
    files = batch_call["args"]["files"]
    assert files[0]["path"] == "backend/A.java"
    assert files[0]["content"].startswith("[历史文件内容已压缩")
    assert files[0]["content_length"] == len(content)
    assert files[1]["content_length"] == 100


def test_estimate_messages_tokens_includes_tool_call_args():
    large = "x" * 4000
    head = [SystemMessage(content="sys"), HumanMessage(content="task")]
    uncompressed = head + [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "write_file",
                    "args": {"path": "backend/app/big.py", "content": large},
                    "id": "call_1",
                }
            ],
        ),
        ToolMessage(content="已写入 backend/app/big.py", tool_call_id="call_1"),
    ]
    compact = head + [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "write_file",
                    "args": {
                        "path": "backend/app/big.py",
                        "content": "[历史文件内容已压缩；需要时请用 read_file 重新读取]",
                        "content_length": len(large),
                    },
                    "id": "call_1",
                }
            ],
        ),
        ToolMessage(content="已写入 backend/app/big.py", tool_call_id="call_1"),
    ]
    uncompressed_tokens = BaseAgent._estimate_messages_tokens(uncompressed)
    compact_tokens = BaseAgent._estimate_messages_tokens(compact)
    assert uncompressed_tokens > 900
    assert compact_tokens < uncompressed_tokens - 800


class _WritingFakeModel:
    def __init__(self, rounds: int):
        self.rounds = rounds
        self.calls = 0
        self.messages_seen = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.messages_seen.append(list(messages))
        self.calls += 1
        if self.calls <= self.rounds:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "path": f"backend/app/f{self.calls}.py",
                            "content": f"content-{self.calls}-" + "y" * 1500,
                        },
                        "id": f"call_{self.calls}",
                    }
                ],
            )
        return AIMessage(content="完成")


def test_tool_loop_compresses_older_write_calls_seen_by_model(tmp_path):
    model = _WritingFakeModel(rounds=5)
    agent = ToolLoopAgent(model, build_default_registry(tmp_path), max_steps=10)

    summary = agent._run_tool_loop([SystemMessage(content="sys"), HumanMessage(content="task")])

    assert summary == "完成"
    final_messages = model.messages_seen[-1]
    old_ai = next(m for m in final_messages if m.type == "ai")
    assert old_ai.tool_calls[0]["args"]["content"].startswith("[历史文件内容已压缩")
    # 最近一次写入仍完整保留
    last_ai = [m for m in final_messages if m.type == "ai"][-1]
    assert last_ai.tool_calls[0]["args"]["content"].startswith("content-5-")


def test_contract_digest_keeps_constraints_status_codes_and_all_endpoints():
    contract = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "StudentCreate": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "minLength": 2,
                            "maxLength": 20,
                            "pattern": "^[A-Za-z]+$",
                        },
                        "age": {"type": "integer", "minimum": 1, "maximum": 150},
                        "status": {"type": "string", "enum": ["active", "inactive"]},
                        "note": {"type": "string", "nullable": True, "default": ""},
                    },
                    "required": ["name"],
                },
                "StudentOut": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                    "required": ["id", "name"],
                },
                "ErrorResponse": {
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                    "required": ["detail"],
                },
            }
        },
        "paths": {
            "/api/students": {
                "get": {
                    "security": [{"bearerAuth": []}],
                    "parameters": [
                        {
                            "name": "page",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/StudentOut"}
                                }
                            }
                        },
                        "401": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                                }
                            }
                        },
                    },
                },
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/StudentCreate"}
                            }
                        }
                    },
                    "responses": {
                        "201": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/StudentOut"}
                                }
                            }
                        },
                        "400": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                                }
                            }
                        },
                    },
                },
            },
            "/api/students/{id}": {
                "delete": {
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"204": {}},
                }
            },
        },
    }

    digest = contract_digest(contract)
    assert "StudentCreate" in digest
    assert "name:string(minLength=2;maxLength=20;pattern=\"^[A-Za-z]+$\")" in digest
    assert "age:integer(minimum=1;maximum=150)?" in digest
    assert 'status:string(enum=["active","inactive"])?' in digest
    assert "nullable" in digest
    assert "query/page:integer?" in digest
    assert "path/id:integer" in digest
    assert "responses=[201:StudentOut, 400:ErrorResponse]" in digest
    assert "responses=[204:-]" in digest
    assert "DELETE /api/students/{id}" in digest


def test_large_contract_worker_uses_complete_digest_without_truncation():
    contract = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "ItemOut": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                }
            }
        },
        "paths": {
            f"/api/items{i}": {
                "get": {
                    "parameters": [
                        {"name": "q", "in": "query", "required": False, "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ItemOut"}
                                }
                            }
                        }
                    },
                }
            }
            for i in range(80)
        },
    }
    builder = ContextBuilder()
    messages = builder.build_worker_messages("SYS", "生成后端", _architecture(), contract)
    human = messages[1].content

    assert "OpenAPI 契约摘要" in human
    assert "已截断" not in human
    assert "/api/items0" in human
    assert "/api/items79" in human
    assert "Student (table=students)" in human
    assert len(human) < len(json.dumps(contract, ensure_ascii=False, indent=2)) + 1000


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


class _ContractReadFakeModel:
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
                        "args": {"path": "contract/openapi.json"},
                        "id": "call_1",
                    }
                ],
            )
        return AIMessage(content="完成")


def test_tool_loop_blocks_full_contract_re_read(tmp_path):
    (tmp_path / "contract").mkdir()
    (tmp_path / "contract" / "openapi.json").write_text('{"openapi": "3.1.0"}', encoding="utf-8")
    model = _ContractReadFakeModel()
    agent = ToolLoopAgent(model, build_default_registry(tmp_path), max_steps=5)

    assert agent._run_tool_loop([("human", "生成后端")]) == "完成"
    tool_message = model.messages_seen[1][-1]
    assert "不要整文件读取" in tool_message.content
    assert "start_line/end_line" in tool_message.content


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
