"""上下文构建：统一 messages 组装、Token 估算、优先级裁剪与工具历史压缩。"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.protocol import GateFeedback

MAX_TOOL_OUTPUT_CHARS = 14000
MAX_CONTRACT_JSON_CHARS = 40000
MAX_CONTEXT_TOKENS = 16000
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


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


def contract_digest(contract: dict[str, Any], contract_path: str = "contract/openapi.json") -> str:
    """紧凑契约摘要：保留全部 Schema 字段与接口信息，替代完整 OpenAPI JSON。"""
    lines = [f"OpenAPI {contract.get('openapi', '')} 契约摘要（完整契约见 {contract_path}，可用 read_file 分段读取）"]
    schemas = (contract.get("components") or {}).get("schemas") or {}
    if schemas:
        lines.append("Schemas:")
        for name, schema in schemas.items():
            props = (schema or {}).get("properties") or {}
            required = set((schema or {}).get("required") or [])
            fields = [
                f"{field}:{_schema_type_text(ps)}{'' if field in required else '?'}"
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
                params.append(f"{param.get('name')}:{_schema_type_text(p_schema)}{suffix}")
            body_schema = (
                (op.get("requestBody") or {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            responses = op.get("responses") or {}
            first_code = next(iter(responses), None)
            resp_schema = None
            if first_code is not None:
                resp_schema = (
                    (responses[first_code] or {})
                    .get("content", {})
                    .get("application/json", {})
                    .get("schema")
                )
            lines.append(
                f"- {method.upper()} {path} auth={'yes' if op.get('security') else 'no'} "
                f"params=[{', '.join(params)}] "
                f"req={_schema_type_text(body_schema) if body_schema else '-'} "
                f"resp={_schema_type_text(resp_schema) if resp_schema else '-'}"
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

    def trim_tool_history(self, messages: list, *, keep_recent: int = 8) -> list:
        """把较早的 ToolMessage 内容替换为短占位，避免工具历史线性膨胀。"""
        if len(messages) <= 2 + keep_recent:
            return list(messages)
        cutoff = len(messages) - keep_recent
        result = []
        for index, message in enumerate(messages):
            if 2 <= index < cutoff and getattr(message, "type", None) == "tool":
                content = message.content if isinstance(message.content, str) else str(message.content)
                if not content.startswith("[较早的工具输出已省略"):
                    result.append(
                        ToolMessage(
                            content=f"[较早的工具输出已省略，原长度 {len(content)} 字符]",
                            tool_call_id=message.tool_call_id,
                        )
                    )
                    continue
            result.append(message)
        return result

    def build_manager_messages(self, system_prompt: str, requirement: str) -> list[tuple[str, str]]:
        return [("system", system_prompt), ("human", requirement)]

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
            "提示：下方已提供完整契约与架构，请直接基于其开发，"
            "不要重复读取 contract/openapi.json 或 architecture.json。"
        )
        header_text = "\n\n".join(header_parts)

        remaining = max(
            0,
            self.max_context_tokens - estimate_tokens(system_prompt) - estimate_tokens(header_text),
        )
        full_contract = self._dump_contract(contract, contract_path)
        if estimate_tokens(full_contract) <= remaining:
            contract_text = full_contract
        else:
            digest = contract_digest(contract, contract_path)
            contract_text = _fit_text(
                digest, remaining, hint=f"完整契约见 {contract_path}"
            )
        remaining = max(0, remaining - estimate_tokens(contract_text))

        full_arch = json.dumps(architecture.model_dump(), ensure_ascii=False, indent=2)
        if estimate_tokens(full_arch) <= remaining:
            arch_text = full_arch
        else:
            digest_arch = architecture_digest(architecture)
            arch_text = _fit_text(
                digest_arch,
                remaining,
                hint="完整架构见 contract/architecture.json",
            )

        parts = [
            *header_parts,
            "OpenAPI 契约：\n" + contract_text,
            "架构设计：\n" + arch_text,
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
            lines.append("【pytest 未通过】")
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
