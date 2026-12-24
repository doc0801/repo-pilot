"""上下文构建：统一 messages 组装、Token 估算、优先级裁剪与工具历史压缩。"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.project_config import project_config_summary
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.protocol import GateFeedback
from repopilot.schemas.revision import RevisionPlan

MAX_TOOL_OUTPUT_CHARS = 14000
MAX_CONTRACT_JSON_CHARS = 40000
MAX_CONTEXT_TOKENS = 16000
KEEP_RECENT_TOOL_STEPS = 3
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

OLD_TOOL_OUTPUT_MARKER = "[较早的工具输出已省略"
OLD_WRITE_MARKER = "[历史文件内容已压缩"


def _compact_write_args(args: dict[str, Any], *, label: str = "") -> dict[str, Any]:
    """把历史 write_file 参数压缩为元数据，避免源码全文重复进入上下文。"""
    content = args.get("content")
    if not isinstance(content, str) or content.startswith(OLD_WRITE_MARKER):
        return args
    compact: dict[str, Any] = {
        "path": args.get("path"),
        "content_length": len(content),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content": (
            f"{OLD_WRITE_MARKER}；{label or args.get('path')}，{len(content)} 字符；"
            "需要时请用 read_file 重新读取]"
        ),
    }
    return compact


def _compact_write_files_args(args: dict[str, Any]) -> dict[str, Any]:
    """把历史 write_files 批量参数压缩为每文件元数据。"""
    files = args.get("files")
    if not isinstance(files, list):
        return args
    compact_files = []
    for item in files:
        if not isinstance(item, dict):
            compact_files.append(item)
            continue
        compact_files.append(_compact_write_args(item))
    return {**args, "files": compact_files}


def _compact_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    name = call.get("name")
    args = call.get("args")
    if not isinstance(args, dict):
        return call
    if name == "write_file":
        new_args = _compact_write_args(args)
    elif name == "write_files":
        new_args = _compact_write_files_args(args)
    else:
        return call
    if new_args is args:
        return call
    return {**call, "args": new_args}


def estimate_tokens(text: str) -> int:
    """轻量 token 估算：CJK 约 1 字符/token，其余约 4 字符/token。"""
    if not text:
        return 0
    cjk = len(CJK_RE.findall(text))
    other = len(text) - cjk
    return max(1, cjk + (other + 3) // 4)


def truncate_text(text: str, limit: int, *, hint: str = "") -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    suffix = f"\n...[已截断，原文共 {len(text)} 字符"
    if hint:
        suffix += f"；{hint}"
    suffix += "]"
    return text[:limit] + suffix


def _fit_text(text: str, max_tokens: int, *, hint: str = "") -> str:
    """把文本裁剪到不超过估算 token 上限（保留尾部说明）。"""
    if max_tokens <= 0:
        return f"[内容已省略；{hint}]" if hint else "[内容已省略]"
    if estimate_tokens(text) <= max_tokens:
        return text
    suffix = f"\n...[已截断，原文共 {len(text)} 字符"
    if hint:
        suffix += f"；{hint}"
    suffix += "]"
    prefix_budget = max(0, max_tokens - estimate_tokens(suffix))
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid]) <= prefix_budget:
            low = mid
        else:
            high = mid - 1
    return text[:low] + suffix


def _schema_type_text(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "any"
    if "$ref" in schema:
        return str(schema["$ref"]).split("/")[-1]
    for combiner in ("anyOf", "oneOf"):
        if combiner in schema:
            variants = schema[combiner]
            non_null = [
                v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")
            ]
            text = "|".join(_schema_type_text(v) for v in non_null)
            return text + ("?" if len(non_null) < len(variants) else "")
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        types = [str(t) for t in raw_type if t != "null"]
        return "|".join(types) + ("?" if "null" in raw_type else "")
    if raw_type == "array":
        return f"{_schema_type_text(schema.get('items', {}))}[]"
    fmt = schema.get("format")
    return f"{raw_type}({fmt})" if fmt else str(raw_type)


def _schema_constraints_text(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    parts: list[str] = []
    for key in (
        "enum",
        "default",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
    ):
        if key in schema and schema[key] is not None:
            value = json.dumps(schema[key], ensure_ascii=False, separators=(",", ":"))
            parts.append(f"{key}={value}")
    if schema.get("nullable"):
        parts.append("nullable")
    return f"({';'.join(parts)})" if parts else ""


def _content_schema(content: Any) -> Any:
    if not isinstance(content, dict):
        return None
    for media_type in ("application/json", "*/*"):
        entry = content.get(media_type)
        if isinstance(entry, dict) and entry.get("schema"):
            return entry["schema"]
    for entry in content.values():
        if isinstance(entry, dict) and entry.get("schema"):
            return entry["schema"]
    return None


def contract_digest(contract: dict[str, Any], contract_path: str = "contract/openapi.json") -> str:
    """紧凑契约摘要：完整保留全部 Schema 字段、约束、状态码与接口信息。"""
    lines = [f"OpenAPI {contract.get('openapi', '')} 契约摘要（摘要已含生成所需全部字段与接口；仅门禁明确指出缺失时才分段读取 {contract_path}）"]
    schemas = (contract.get("components") or {}).get("schemas") or {}
    if schemas:
        lines.append("Schemas:")
        for name, schema in schemas.items():
            props = (schema or {}).get("properties") or {}
            required = set((schema or {}).get("required") or [])
            fields = [
                f"{field}:{_schema_type_text(ps)}{_schema_constraints_text(ps)}"
                f"{'' if field in required else '?'}"
                for field, ps in props.items()
            ]
            lines.append(f"- {name}: {', '.join(fields)}")
    lines.append("Endpoints:")
    for path, methods in (contract.get("paths") or {}).items():
        for method, op in methods.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            params = []
            for param in op.get("parameters") or []:
                p_schema = param.get("schema") or {}
                suffix = "" if param.get("required") else "?"
                location = param.get("in")
                prefix = f"{location}/" if location else ""
                params.append(
                    f"{prefix}{param.get('name')}:{_schema_type_text(p_schema)}"
                    f"{_schema_constraints_text(p_schema)}{suffix}"
                )
            body_schema = _content_schema((op.get("requestBody") or {}).get("content"))
            responses = op.get("responses") or {}
            response_parts = []
            for code, response in responses.items():
                resp_schema = _content_schema((response or {}).get("content"))
                response_parts.append(
                    f"{code}:{_schema_type_text(resp_schema) if resp_schema else '-'}"
                )
            lines.append(
                f"- {method.upper()} {path} auth={'yes' if op.get('security') else 'no'} "
                f"params=[{', '.join(params)}] "
                f"req={_schema_type_text(body_schema) if body_schema else '-'}"
                f"{_schema_constraints_text(body_schema) if body_schema else ''} "
                f"responses=[{', '.join(response_parts)}]"
            )
    return "\n".join(lines)


def architecture_digest(architecture: ArchitectOutput) -> str:
    lines = [f"架构摘要（完整见 contract/architecture.json）：{architecture.summary}"]
    if architecture.entities:
        lines.append("数据库实体:")
        for entity in architecture.entities:
            fields = [
                f"{f.name}:{f.type}{'' if f.required else '?'}{' unique' if f.unique else ''}"
                for f in entity.fields
            ]
            lines.append(f"- {entity.name} (table={entity.table_name}): {', '.join(fields)}")
    if architecture.frontend_pages:
        lines.append(
            "前端页面: "
            + "；".join(f"{p.name}({p.route})" for p in architecture.frontend_pages)
        )
    return "\n".join(lines)


class ContextBuilder:
    """集中负责上下文筛选、裁剪与 messages 构造，Agent 不再各自拼 prompt。"""

    def __init__(
        self,
        max_tool_output_chars: int = MAX_TOOL_OUTPUT_CHARS,
        max_contract_json_chars: int = MAX_CONTRACT_JSON_CHARS,
        max_context_tokens: int = MAX_CONTEXT_TOKENS,
    ) -> None:
        self.max_tool_output_chars = max_tool_output_chars
        self.max_contract_json_chars = max_contract_json_chars
        self.max_context_tokens = max_context_tokens

    def truncate_tool_output(self, text: str) -> str:
        return truncate_text(
            text,
            self.max_tool_output_chars,
            hint="完整内容可在 workspace 中分段读取",
        )

    def trim_tool_history(
        self,
        messages: list,
        *,
        keep_recent: int = 8,
        keep_recent_steps: int = KEEP_RECENT_TOOL_STEPS,
    ) -> list:
        """压缩较早的工具输出与写入参数，避免完整源码在历史中重复进入上下文。

        - 优先按最近 keep_recent_steps 个 Assistant 工具调用轮次保留完整交互；
        - 没有 Assistant tool_calls 时保持旧行为，按 keep_recent 条消息裁剪；
        - 保留 tool_call_id 与消息顺序，确保 OpenAI/LangChain 工具调用配对合法；
        - 历史 write_file / write_files 的 content 只保留路径、长度和 sha256。
        """
        if len(messages) <= 2:
            return list(messages)
        ai_indices = [
            index
            for index, message in enumerate(messages)
            if index >= 2
            and getattr(message, "type", None) == "ai"
            and (getattr(message, "tool_calls", None) or [])
        ]
        if ai_indices:
            if len(ai_indices) <= keep_recent_steps:
                cutoff = 2
            else:
                cutoff = ai_indices[-keep_recent_steps]
        else:
            cutoff = max(2, len(messages) - keep_recent)

        result = []
        for index, message in enumerate(messages):
            if index < 2 or index >= cutoff:
                result.append(message)
                continue
            message_type = getattr(message, "type", None)
            if message_type == "tool":
                content = message.content if isinstance(message.content, str) else str(message.content)
                if not content.startswith(OLD_TOOL_OUTPUT_MARKER):
                    result.append(
                        ToolMessage(
                            content=f"{OLD_TOOL_OUTPUT_MARKER}，原长度 {len(content)} 字符]",
                            tool_call_id=message.tool_call_id,
                        )
                    )
                    continue
                result.append(message)
                continue
            if message_type == "ai" and (getattr(message, "tool_calls", None) or []):
                new_calls = [_compact_tool_call(call) for call in message.tool_calls]
                if any(new is not old for new, old in zip(new_calls, message.tool_calls)):
                    result.append(message.model_copy(update={"tool_calls": new_calls}))
                    continue
            result.append(message)
        return result

    def build_manager_messages(
        self,
        system_prompt: str,
        requirement: str,
        project_config: dict[str, Any] | None = None,
    ) -> list[tuple[str, str]]:
        if project_config is None:
            return [("system", system_prompt), ("human", requirement)]
        human = (
            f"{requirement}\n\n技术栈约束（Project Config，规划时不得更改）：\n"
            f"{project_config_summary(project_config)}"
        )
        return [("system", system_prompt), ("human", human)]

    def build_revision_manager_messages(
        self,
        system_prompt: str,
        project_context: dict[str, Any],
        user_request: str,
    ) -> list[tuple[str, str]]:
        """修订模式 Manager 上下文：项目摘要 + 契约摘要 + 文件清单 + 历史修订。"""
        parts: list[str] = [
            f"原项目 run_id: {project_context.get('run_id', '')}",
            f"当前版本: {project_context.get('current_revision', 'initial')}",
            f"原需求: {project_context.get('requirement', '')}",
        ]
        if project_context.get("project_config"):
            parts.append(
                "当前项目技术栈（修订中不可更换）：\n"
                + project_config_summary(project_context["project_config"])
            )
        revisions = project_context.get("revisions") or []
        if revisions:
            lines = ["历史修订:"]
            for item in revisions[-10:]:
                lines.append(
                    f"- {item.get('revision_id')}: scope={item.get('scope')} "
                    f"status={item.get('status')} request={item.get('user_request', '')[:120]}"
                )
            parts.append("\n".join(lines))

        plan = project_context.get("plan") or {}
        modules = plan.get("modules") or []
        if modules:
            parts.append(
                "当前模块: "
                + "；".join(
                    f"{m.get('name', '')}: {m.get('description', '')}" for m in modules
                )
            )

        architecture_data = project_context.get("architecture") or {}
        if architecture_data:
            try:
                arch = ArchitectOutput.model_validate(architecture_data)
                parts.append(architecture_digest(arch))
            except Exception:  # noqa: BLE001
                parts.append("当前架构: (architecture.json 无法解析)")

        contract = project_context.get("contract") or {}
        if contract:
            digest = contract_digest(contract, "contract/openapi.json")
            parts.append("当前契约摘要:\n" + _fit_text(digest, 3500, hint="完整契约见 contract/openapi.json"))

        gate = project_context.get("gate_result") or {}
        if gate:
            parts.append(
                "最近门禁: "
                f"status={gate.get('status')} attempts={gate.get('attempts', 0)} "
                f"contract_version={project_context.get('contract_version', '')}"
            )

        files = project_context.get("files") or []
        if files:
            file_text = "\n".join(files)
            parts.append(
                "项目文件清单（affected_files 只能从这些真实路径中选择）:\n"
                + _fit_text(file_text, 2500, hint="文件较多，仅展示部分")
            )
        parts.append(f"用户修改需求:\n{user_request}")
        return [("system", system_prompt), ("human", "\n\n".join(parts))]

    def build_revision_architect_messages(
        self,
        system_prompt: str,
        plan: DevPlan,
        current_architecture: ArchitectOutput,
        current_contract: dict[str, Any],
        revision_plan: RevisionPlan,
        feedback: str | None = None,
    ) -> list:
        contract_digest_text = contract_digest(current_contract, "contract/openapi.json")
        revision_text = json.dumps(revision_plan.model_dump(), ensure_ascii=False, indent=2)
        human = "\n\n".join(
            [
                "开发计划：\n" + json.dumps(plan.model_dump(), ensure_ascii=False, indent=2),
                "当前架构设计（需在其基础上增量修改）：\n"
                + json.dumps(current_architecture.model_dump(), ensure_ascii=False, indent=2),
                "当前契约摘要：\n" + contract_digest_text,
                "修订需求（RevisionPlan）：\n" + revision_text,
                (
                    "要求：只修改与本次修订相关的实体/字段/接口/页面，保持未受影响部分不变；"
                    "输出完整更新后的架构设计（不能只输出 diff）。"
                ),
            ]
        )
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=human)]
        if feedback:
            messages.append(
                HumanMessage(content=f"上次设计未通过校验，请修正以下问题：\n{feedback}")
            )
        return messages

    def format_revision_intro(self, revision_plan: RevisionPlan, side: str) -> str:
        """修订模式下 Worker 的任务说明。"""
        lines = [
            "【增量修订模式】当前工作区已有可运行项目，本次不是从零生成，而是在现有代码上做最小修改。",
            f"修订范围 scope: {revision_plan.scope}",
            f"用户修改需求: {revision_plan.user_request}",
            f"修改摘要: {revision_plan.change_summary}",
        ]
        if revision_plan.affected_files:
            lines.append("建议关注的文件: " + "、".join(revision_plan.affected_files))
        if revision_plan.acceptance_criteria:
            lines.append("验收条件: " + "；".join(revision_plan.acceptance_criteria))
        lines.extend(
            [
                (
                    f"你只能修改 {side}/ 目录下的文件；先使用 list_dir / read_file 查看现有代码，"
                    "再做必要修改，不要重写与本次需求无关的文件。"
                ),
                "完成后用简短文字总结修改了哪些文件。",
            ]
        )
        return "\n".join(lines)

    def build_architect_messages(
        self,
        system_prompt: str,
        plan: DevPlan,
        feedback: str | None = None,
    ) -> list:
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=json.dumps(plan.model_dump(), ensure_ascii=False, indent=2)),
        ]
        if feedback:
            messages.append(
                HumanMessage(content=f"上次设计未通过校验，请修正以下问题：\n{feedback}")
            )
        return messages

    def build_validation_feedback(self, problems: list[str]) -> HumanMessage:
        return HumanMessage(
            content="上次设计存在以下问题，请修正后重新输出完整设计：\n- "
            + "\n- ".join(problems)
        )

    def build_worker_messages(
        self,
        system_prompt: str,
        task_intro: str,
        architecture: ArchitectOutput,
        contract: dict[str, Any],
        feedback_text: str | None = None,
        contract_path: str = "contract/openapi.json",
    ) -> list:
        header_parts = [task_intro]
        if feedback_text:
            header_parts.append(feedback_text)
        header_parts.append(
            "提示：下方契约摘要已完整列出全部 Schema 字段、必填项、约束、接口路径、HTTP 方法、"
            "状态码与鉴权要求，架构摘要包含实体与页面；请直接基于摘要开发，"
            "不要整文件读取，也不要重复读取 contract/openapi.json 与 contract/architecture.json。"
            "仅当门禁反馈明确指出摘要缺少某项信息时，才用 read_file 指定 start_line/end_line 分段读取。"
        )
        header_text = "\n\n".join(header_parts)

        remaining = max(
            0,
            self.max_context_tokens - estimate_tokens(system_prompt) - estimate_tokens(header_text),
        )
        contract_text = _fit_text(
            contract_digest(contract, contract_path),
            remaining,
            hint=f"完整契约见 {contract_path}",
        )
        remaining = max(0, remaining - estimate_tokens(contract_text))
        arch_text = _fit_text(
            architecture_digest(architecture),
            remaining,
            hint="完整架构见 contract/architecture.json",
        )

        parts = [
            *header_parts,
            "OpenAPI 契约摘要：\n" + contract_text,
            "架构摘要：\n" + arch_text,
        ]
        return [
            SystemMessage(content=system_prompt),
            HumanMessage(content="\n\n".join(parts)),
        ]

    def _dump_contract(self, contract: dict[str, Any], contract_path: str) -> str:
        text = json.dumps(contract, ensure_ascii=False, indent=2)
        if len(text) > self.max_contract_json_chars:
            return truncate_text(
                text,
                self.max_contract_json_chars,
                hint=f"完整契约见 {contract_path}",
            )
        return text

    @staticmethod
    def _structured_header(feedback: GateFeedback) -> list[str]:
        lines = [f"失败类别: {feedback.failure_code or 'UNKNOWN'}；摘要: {feedback.summary}"]
        if feedback.affected_files:
            lines.append("影响文件: " + "、".join(feedback.affected_files))
        if feedback.failed_checks:
            lines.append("失败检查项: " + "、".join(feedback.failed_checks))
        if feedback.reproduction:
            lines.append("复现命令: " + "；".join(feedback.reproduction))
        if feedback.log_ref:
            lines.append(f"完整日志: {feedback.log_ref}（工作区内）")
        if feedback.details:
            lines.append("详情:\n" + feedback.details)
        return lines

    def format_backend_feedback(self, feedback: GateFeedback | GateResult) -> str:
        lines = ["上次生成的代码未通过门禁，请修复以下问题（可读取现有文件，用 write_file 覆盖修复）："]
        if isinstance(feedback, GateFeedback) or (
            hasattr(feedback, "gate_name") and hasattr(feedback, "failure_code")
        ):
            lines.extend(self._structured_header(feedback))
            return "\n".join(lines)
        if getattr(feedback, "feedback", None) is not None:
            lines.extend(self._structured_header(feedback.feedback))
        if not feedback.pytest_ok:
            label = "Maven 测试未通过" if getattr(feedback, "stack", "fastapi") == "springboot" else "pytest 未通过"
            lines.append(f"【{label}】")
            lines.append(feedback.pytest_output or "（无输出）")
        if not feedback.contract_ok:
            lines.append("【契约一致性未通过】")
            lines.extend(f"- {problem}" for problem in feedback.contract_problems)
        return "\n".join(lines)

    def format_frontend_feedback(self, feedback: GateFeedback | FrontendGateResult) -> str:
        lines = ["上次生成的前端未通过门禁，请修复以下问题（可读取现有文件，用 write_file 覆盖修复）："]
        if isinstance(feedback, GateFeedback) or (
            hasattr(feedback, "gate_name") and hasattr(feedback, "failure_code")
        ):
            lines.extend(self._structured_header(feedback))
            return "\n".join(lines)
        if getattr(feedback, "feedback", None) is not None:
            lines.extend(self._structured_header(feedback.feedback))
        if not feedback.build_ok:
            lines.append("【npm run build 未通过】")
            lines.append(feedback.build_output or "（无输出）")
        if not feedback.api_ok:
            lines.append("【接口调用覆盖未通过】")
            lines.extend(f"- {problem}" for problem in feedback.api_problems)
        return "\n".join(lines)
