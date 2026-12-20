"""Architect Agent：根据开发计划产出数据模型、API 契约与前端页面清单。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from repopilot.agents.base import BaseAgent
from repopilot.gates.contract import compile_openapi, validate_architecture
from repopilot.project_config import backend_stack_of, coerce_project_config
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.revision import RevisionPlan

_STACK_LINE = "目标软件固定技术栈：FastAPI + SQLAlchemy + SQLite（开发）/ MySQL（交付）+ JWT；前端 Vue3 + Element Plus。"

_ARCHITECT_RULES = """设计要求：
1. entities 定义数据库实体：name 用 PascalCase 类名，table_name 用 snake_case 表名；字段类型只能用 string/integer/number/boolean/datetime/date/text（数据库字段不要用 array）。
2. schemas 定义所有 API 请求/响应结构（如 XxxCreate、XxxUpdate、XxxOut、XxxListResponse、LoginRequest、LoginResponse）。列表响应用包含 items（type=array，items_type 填对应 Out schema 名）、total、page、page_size 的 schema。响应 schema 的字段全部 required=true，且不要输出 password_hash 等敏感字段。
3. endpoints 定义所有接口：路径以 /api 开头；路径参数用 {id} 形式；分页/筛选参数放 query_params；请求体/响应体通过 request_schema/response_schema 引用 schemas 或 entities 中的名字，没有则填 null；状态码按实际填写（默认 200）。
4. 每个业务资源提供标准 CRUD：GET 列表（分页）、GET /{id} 详情、POST 创建、PUT /{id} 更新、DELETE /{id} 删除。
5. auth_required=true 时：定义 User 实体（含 username、password_hash 等）；提供 POST /api/auth/login（请求 LoginRequest，响应 LoginResponse 含 access_token、token_type）和 GET /api/auth/me（需鉴权，返回当前用户 Out schema）；业务接口 auth_required=true，登录接口 false。
6. 所有被引用的 schema/entity 名称都必须存在于 schemas 或 entities 中。
7. frontend_pages 列出前端页面（名称、路由、说明、用到的接口）。
"""

SYSTEM_PROMPT = (
    "你是 RepoPilot 的 Architect Agent，负责根据 Manager 的开发计划输出完整的架构设计："
    "数据模型、API 契约（schemas + endpoints）和前端页面清单。\n\n"
    + _STACK_LINE
    + "\n\n"
    + _ARCHITECT_RULES
)


def build_architect_system_prompt(project_config=None) -> str:
    if backend_stack_of(project_config) != "springboot":
        return SYSTEM_PROMPT
    config = coerce_project_config(project_config)
    backend = config.backend
    frontend = config.frontend
    stack_line = (
        f"目标软件固定技术栈：{backend.language} {backend.java_version} + "
        f"{backend.framework} {backend.framework_version} + {backend.orm} {backend.orm_version} + "
        f"{backend.build_tool} + {config.database.runtime}（测试 {config.database.test}）+ JWT；"
        f"前端 {frontend.language} + {frontend.framework} + {frontend.ui_library}。"
        "后端类型映射：integer→Long、number→BigDecimal、boolean→Boolean、datetime→LocalDateTime、"
        "date→LocalDate、text→String；API 契约保持语言无关。"
    )
    return (
        "你是 RepoPilot 的 Architect Agent，负责根据 Manager 的开发计划输出完整的架构设计："
        "数据模型、API 契约（schemas + endpoints）和前端页面清单。\n\n"
        + stack_line
        + "\n\n"
        + _ARCHITECT_RULES
    )


class ArchitectAgent(BaseAgent):
    name = "architect"

    def __init__(self, model, workspace: Path, logger=None, tracker=None) -> None:
        super().__init__(model, logger, tracker)
        self.workspace = Path(workspace)

    def design(
        self,
        plan: DevPlan,
        feedback: str | None = None,
        project_config=None,
    ) -> tuple[ArchitectOutput, dict]:
        self._emit("design_start", backend_stack=backend_stack_of(project_config))
        structured = self.model.with_structured_output(ArchitectOutput, include_raw=True)
        base_messages = self.context_builder.build_architect_messages(
            build_architect_system_prompt(project_config), plan, feedback=feedback
        )

        problems: list[str] = []
        architecture: ArchitectOutput | None = None
        for attempt in range(2):
            messages = list(base_messages)
            if problems:
                messages.append(self.context_builder.build_validation_feedback(problems))
            self._check_budget()
            reserved = self._reserve_budget(messages)
            started = time.perf_counter()
            try:
                result = structured.invoke(messages)
            except Exception:
                self._release_budget(reserved)
                raise
            duration_ms = (time.perf_counter() - started) * 1000

            if isinstance(result, dict):
                self._record_usage(result.get("raw"), duration_ms=duration_ms, reserved=reserved)
                if result.get("parsing_error"):
                    problems = [f"结构化输出解析失败: {result['parsing_error']}"]
                    self._emit("design_invalid", attempt=attempt + 1, problems=problems)
                    continue
                candidate = result.get("parsed")
            else:
                self._release_budget(reserved)
                candidate = result

            if candidate is None:
                problems = ["结构化输出为空"]
                self._emit("design_invalid", attempt=attempt + 1, problems=problems)
                continue
            if not isinstance(candidate, ArchitectOutput):
                candidate = ArchitectOutput.model_validate(candidate)

            problems = validate_architecture(candidate)
            if not problems:
                architecture = candidate
                break
            self._emit("design_invalid", attempt=attempt + 1, problems=problems[:10])

        if architecture is None:
            raise ValueError("Architect 输出未通过校验: " + "; ".join(problems))

        contract = compile_openapi(architecture)
        self._write_contract(architecture, contract)
        self._emit(
            "design_done",
            entities=[entity.name for entity in architecture.entities],
            endpoints=len(architecture.endpoints),
            pages=len(architecture.frontend_pages),
        )
        return architecture, contract

    def revise(
        self,
        plan: DevPlan,
        current_architecture: ArchitectOutput,
        current_contract: dict,
        revision_plan: RevisionPlan,
        feedback: str | None = None,
        project_config=None,
    ) -> tuple[ArchitectOutput, dict]:
        """修订模式：在现有架构基础上增量更新，输出完整的新架构与契约。"""
        self._emit(
            "revision_design_start",
            scope=revision_plan.scope,
            user_request=revision_plan.user_request,
            backend_stack=backend_stack_of(project_config),
        )
        structured = self.model.with_structured_output(ArchitectOutput, include_raw=True)
        base_messages = self.context_builder.build_revision_architect_messages(
            build_architect_system_prompt(project_config),
            plan,
            current_architecture,
            current_contract,
            revision_plan,
            feedback=feedback,
        )
        problems: list[str] = []
        architecture: ArchitectOutput | None = None
        for attempt in range(2):
            messages = list(base_messages)
            if problems:
                messages.append(self.context_builder.build_validation_feedback(problems))
            self._check_budget()
            reserved = self._reserve_budget(messages)
            started = time.perf_counter()
            try:
                result = structured.invoke(messages)
            except Exception:
                self._release_budget(reserved)
                raise
            duration_ms = (time.perf_counter() - started) * 1000
            if isinstance(result, dict) and ("raw" in result or "parsed" in result):
                self._record_usage(result.get("raw"), duration_ms=duration_ms, reserved=reserved)
                if result.get("parsing_error"):
                    problems = [f"结构化输出解析失败: {result['parsing_error']}"]
                    self._emit("revision_design_invalid", attempt=attempt + 1, problems=problems)
                    continue
                candidate = result.get("parsed")
            else:
                self._release_budget(reserved)
                candidate = result
            if candidate is None:
                problems = ["结构化输出为空"]
                self._emit("revision_design_invalid", attempt=attempt + 1, problems=problems)
                continue
            if not isinstance(candidate, ArchitectOutput):
                candidate = ArchitectOutput.model_validate(candidate)
            problems = validate_architecture(candidate)
            if not problems:
                architecture = candidate
                break
            self._emit("revision_design_invalid", attempt=attempt + 1, problems=problems[:10])

        if architecture is None:
            raise ValueError("Architect 修订输出未通过校验: " + "; ".join(problems))

        contract = compile_openapi(architecture)
        self._write_contract(architecture, contract)
        self._emit(
            "revision_design_done",
            entities=[entity.name for entity in architecture.entities],
            endpoints=len(architecture.endpoints),
            pages=len(architecture.frontend_pages),
        )
        return architecture, contract

    def _write_contract(self, architecture: ArchitectOutput, contract: dict) -> None:
        contract_dir = self.workspace / "contract"
        contract_dir.mkdir(parents=True, exist_ok=True)
        (contract_dir / "openapi.json").write_text(
            json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (contract_dir / "architecture.json").write_text(
            architecture.model_dump_json(indent=2), encoding="utf-8"
        )
