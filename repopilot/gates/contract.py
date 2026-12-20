"""API 契约：从架构设计编译 OpenAPI 3.1，并与实现导出的 OpenAPI 做结构化 diff。"""

from __future__ import annotations

import re
from typing import Any

from repopilot.schemas.architecture import ArchitectOutput, FieldSpec

PRIMITIVE_TYPES = {"string", "integer", "number", "boolean"}


def _type_schema(type_name: str) -> dict[str, Any]:
    if type_name in PRIMITIVE_TYPES:
        return {"type": type_name}
    if type_name == "text":
        return {"type": "string"}
    if type_name == "datetime":
        return {"type": "string", "format": "date-time"}
    if type_name == "date":
        return {"type": "string", "format": "date"}
    return {"$ref": f"#/components/schemas/{type_name}"}


def _field_schema(field: FieldSpec) -> dict[str, Any]:
    if field.type == "array":
        return {"type": "array", "items": _type_schema(field.items_type or "string")}
    return _type_schema(field.type)


def _object_schema(fields: list[FieldSpec]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in fields:
        schema = _field_schema(field)
        if field.required:
            required.append(field.name)
        else:
            schema = {"anyOf": [schema, {"type": "null"}]}
        properties[field.name] = schema
    result: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        result["required"] = required
    return result


def compile_openapi(arch: ArchitectOutput) -> dict[str, Any]:
    """把 Architect 的结构化设计编译为 OpenAPI 3.1 JSON。"""
    schemas: dict[str, Any] = {}
    for entity in arch.entities:
        schemas[entity.name] = _object_schema(entity.fields)
    for schema in arch.schemas:
        schemas[schema.name] = _object_schema(schema.fields)

    paths: dict[str, Any] = {}
    for endpoint in arch.endpoints:
        operation: dict[str, Any] = {"summary": endpoint.summary}
        if endpoint.auth_required:
            operation["security"] = [{"bearerAuth": []}]

        parameters: list[dict[str, Any]] = []
        for placeholder in re.findall(r"\{([^}]+)\}", endpoint.path):
            parameters.append(
                {
                    "name": placeholder,
                    "in": "path",
                    "required": True,
                    "schema": {"type": "integer"},
                }
            )
        for query in endpoint.query_params:
            param: dict[str, Any] = {
                "name": query.name,
                "in": "query",
                "required": query.required,
                "schema": {"type": query.type},
            }
            if query.description:
                param["description"] = query.description
            parameters.append(param)
        if parameters:
            operation["parameters"] = parameters

        if endpoint.request_schema:
            operation["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{endpoint.request_schema}"}
                    }
                },
            }

        response: dict[str, Any] = {"description": "成功"}
        if endpoint.response_schema:
            response["content"] = {
                "application/json": {
                    "schema": {"$ref": f"#/components/schemas/{endpoint.response_schema}"}
                }
            }
        operation["responses"] = {str(endpoint.status_code): response}
        paths.setdefault(endpoint.path, {})[endpoint.method.lower()] = operation

    return {
        "openapi": "3.1.0",
        "info": {"title": "RepoPilot Generated API", "version": "1.0.0"},
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
            },
        },
    }


def validate_architecture(arch: ArchitectOutput) -> list[str]:
    """校验架构设计自洽性，返回问题列表。"""
    problems: list[str] = []
    names = {entity.name for entity in arch.entities} | {schema.name for schema in arch.schemas}
    if not arch.entities:
        problems.append("entities 为空")
    if not arch.endpoints:
        problems.append("endpoints 为空")

    for schema in [*arch.entities, *arch.schemas]:
        field_names = [field.name for field in schema.fields]
        if not field_names:
            problems.append(f"{schema.name}: 字段为空")
        if len(field_names) != len(set(field_names)):
            problems.append(f"{schema.name}: 字段名重复")
        for field in schema.fields:
            if field.type == "array":
                item_type = field.items_type
                if not item_type:
                    problems.append(f"{schema.name}.{field.name}: array 缺少 items_type")
                elif item_type not in names and item_type not in PRIMITIVE_TYPES:
                    problems.append(
                        f"{schema.name}.{field.name}: items_type 引用了不存在的 {item_type}"
                    )

    seen: set[tuple[str, str]] = set()
    for endpoint in arch.endpoints:
        key = (endpoint.method, endpoint.path)
        if key in seen:
            problems.append(f"重复接口: {endpoint.method} {endpoint.path}")
        seen.add(key)
        if not endpoint.path.startswith("/"):
            problems.append(f"路径必须以 / 开头: {endpoint.path}")
        for attr in ("request_schema", "response_schema"):
            ref = getattr(endpoint, attr)
            if ref and ref not in names:
                problems.append(f"{endpoint.method} {endpoint.path}: {attr} 引用了不存在的 {ref}")
    return problems


def _resolve_ref(spec: dict[str, Any], node: Any) -> Any:
    depth = 0
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return node
        current: Any = spec
        for part in ref[2:].split("/"):
            current = current.get(part, {}) if isinstance(current, dict) else {}
        node = current
        depth += 1
    return node


def normalize_schema(spec: dict[str, Any], schema: Any, depth: int = 0) -> Any:
    """把 JSON Schema 归一化为只保留结构信息的可比较形式。"""
    if depth > 12:
        return {"$recursive": True}
    node = _resolve_ref(spec, schema)
    if not isinstance(node, dict):
        return {"type": None}

    for combiner in ("anyOf", "oneOf"):
        if combiner in node:
            variants = node[combiner]
            non_null = [
                v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")
            ]
            nullable = len(non_null) < len(variants)
            if len(non_null) == 1:
                inner = normalize_schema(spec, non_null[0], depth + 1)
                if isinstance(inner, dict) and nullable:
                    inner = {**inner, "nullable": True}
                return inner
            return {
                "type": sorted(str(v.get("type")) for v in non_null if isinstance(v, dict)),
                "nullable": nullable,
            }

    if "allOf" in node:
        merged: dict[str, Any] = {}
        for sub in node["allOf"]:
            normalized = normalize_schema(spec, sub, depth + 1)
            if isinstance(normalized, dict):
                merged.update(normalized)
        return merged

    raw_type = node.get("type")
    nullable = bool(node.get("nullable", False))
    if isinstance(raw_type, list):
        nullable = nullable or "null" in raw_type
        types = [t for t in raw_type if t != "null"]
        raw_type = types[0] if len(types) == 1 else types

    result: dict[str, Any] = {"type": raw_type}
    if nullable:
        result["nullable"] = True
    numeric_formats = {"int32", "int64", "float", "double"}
    if "format" in node and not (
        raw_type in {"integer", "number"} and node["format"] in numeric_formats
    ):
        result["format"] = node["format"]
    if "enum" in node:
        result["enum"] = sorted(map(str, node["enum"]))
    if raw_type == "array":
        result["items"] = normalize_schema(spec, node.get("items", {}), depth + 1)
    if raw_type == "object" or "properties" in node:
        result["properties"] = {
            name: normalize_schema(spec, prop, depth + 1)
            for name, prop in node.get("properties", {}).items()
        }
        result["required"] = sorted(node.get("required", []))
    return result


def _content_schema(content: Any) -> Any:
    """取 JSON 请求/响应体 schema；兼容 springdoc 默认生成的 */* 媒体类型。"""
    if not isinstance(content, dict) or not content:
        return None
    if "application/json" in content:
        entry = content["application/json"]
    elif "*/*" in content:
        entry = content["*/*"]
    else:
        entry = next(iter(content.values()))
    return entry.get("schema") if isinstance(entry, dict) else None


def normalize_openapi(spec: dict[str, Any]) -> dict[str, Any]:
    """提取 OpenAPI 中需要比对的结构：路径、方法、参数、请求体、响应与鉴权。"""
    paths: dict[str, Any] = {}
    for path, methods in spec.get("paths", {}).items():
        operations: dict[str, Any] = {}
        for method, op in methods.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            parameters = []
            for param in op.get("parameters", []):
                parameters.append(
                    {
                        "name": param.get("name"),
                        "in": param.get("in"),
                        "required": bool(param.get("required", False)),
                        "schema": normalize_schema(spec, param.get("schema", {})),
                    }
                )
            parameters.sort(key=lambda item: (str(item["in"]), str(item["name"])))

            request_body = None
            raw_body = op.get("requestBody")
            if raw_body is not None:
                body = _resolve_ref(spec, raw_body)
                schema = _content_schema(body.get("content", {}))
                request_body = {
                    "required": bool(body.get("required", False)),
                    "schema": normalize_schema(spec, schema if schema is not None else {}),
                }

            responses: dict[str, Any] = {}
            for code, raw_resp in op.get("responses", {}).items():
                resp = _resolve_ref(spec, raw_resp)
                schema = _content_schema(resp.get("content", {}))
                if schema is not None:
                    schema = normalize_schema(spec, schema)
                responses[str(code)] = schema

            operations[method.lower()] = {
                "parameters": parameters,
                "request_body": request_body,
                "responses": responses,
                "security": bool(op.get("security")),
            }
        paths[path] = operations
    return {"paths": paths}


def _diff_schema(where: str, expected: Any, actual: Any, problems: list[str]) -> None:
    if expected is None and actual is None:
        return
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        if expected != actual:
            problems.append(f"{where}: schema 不一致（契约={expected}，实现={actual}）")
        return
    if expected.get("type") != actual.get("type"):
        problems.append(
            f"{where}: 类型不一致（契约={expected.get('type')}，实现={actual.get('type')}）"
        )
    if expected.get("format") != actual.get("format"):
        problems.append(
            f"{where}: 格式不一致（契约={expected.get('format')}，实现={actual.get('format')}）"
        )
    if expected.get("nullable", False) != actual.get("nullable", False):
        problems.append(
            f"{where}: 可空性不一致（契约={expected.get('nullable', False)}，"
            f"实现={actual.get('nullable', False)}）"
        )
    if expected.get("enum") != actual.get("enum"):
        problems.append(f"{where}: 枚举不一致（契约={expected.get('enum')}，实现={actual.get('enum')}）")

    expected_props = expected.get("properties")
    actual_props = actual.get("properties")
    if expected_props is not None or actual_props is not None:
        expected_props = expected_props or {}
        actual_props = actual_props or {}
        missing = sorted(set(expected_props) - set(actual_props))
        extra = sorted(set(actual_props) - set(expected_props))
        if missing:
            problems.append(f"{where}: 缺少字段 {missing}")
        if extra:
            problems.append(f"{where}: 多出契约外字段 {extra}")
        for name in sorted(set(expected_props) & set(actual_props)):
            _diff_schema(f"{where}.{name}", expected_props[name], actual_props[name], problems)
        if expected.get("required", []) != actual.get("required", []):
            problems.append(
                f"{where}: required 不一致（契约={expected.get('required', [])}，"
                f"实现={actual.get('required', [])}）"
            )

    if expected.get("type") == "array":
        _diff_schema(f"{where}[]", expected.get("items"), actual.get("items"), problems)


def _diff_operation(where: str, expected: dict[str, Any], actual: dict[str, Any], problems: list[str]) -> None:
    if expected["security"] != actual["security"]:
        problems.append(
            f"{where}: 鉴权要求不一致（契约={'需要' if expected['security'] else '不需要'}，"
            f"实现={'需要' if actual['security'] else '不需要'}）"
        )

    expected_params = {(p["in"], p["name"]): p for p in expected["parameters"]}
    actual_params = {(p["in"], p["name"]): p for p in actual["parameters"]}
    for key in sorted(set(expected_params) - set(actual_params)):
        problems.append(f"{where}: 缺少参数 {key[0]} {key[1]}")
    for key in sorted(set(actual_params) - set(expected_params)):
        problems.append(f"{where}: 多出契约外参数 {key[0]} {key[1]}")
    for key in sorted(set(expected_params) & set(actual_params)):
        exp, act = expected_params[key], actual_params[key]
        if exp["required"] != act["required"]:
            problems.append(
                f"{where}: 参数 {key[1]} required 不一致（契约={exp['required']}，实现={act['required']}）"
            )
        _diff_schema(f"{where} 参数 {key[1]}", exp["schema"], act["schema"], problems)

    exp_body, act_body = expected["request_body"], actual["request_body"]
    if (exp_body is None) != (act_body is None):
        problems.append(f"{where}: 请求体不一致（契约={'有' if exp_body else '无'}，实现={'有' if act_body else '无'}）")
    elif exp_body is not None and act_body is not None:
        if exp_body["required"] != act_body["required"]:
            problems.append(f"{where}: 请求体 required 不一致")
        _diff_schema(f"{where} 请求体", exp_body["schema"], act_body["schema"], problems)

    for code, exp_schema in expected["responses"].items():
        if code not in actual["responses"]:
            problems.append(f"{where}: 缺少响应状态码 {code}")
            continue
        _diff_schema(f"{where} 响应 {code}", exp_schema, actual["responses"][code], problems)


def diff_openapi(contract: dict[str, Any], actual: dict[str, Any], max_problems: int = 40) -> list[str]:
    """比较契约与实现导出的 OpenAPI，返回差异列表（空列表表示一致）。"""
    problems: list[str] = []
    expected_paths = normalize_openapi(contract)["paths"]
    actual_paths = normalize_openapi(actual)["paths"]

    for path in sorted(set(expected_paths) | set(actual_paths)):
        if path not in expected_paths:
            for method in sorted(actual_paths[path]):
                problems.append(f"契约外接口: {method.upper()} {path}")
            continue
        if path not in actual_paths:
            problems.append(f"缺少路径: {path}")
            continue
        expected_ops = expected_paths[path]
        actual_ops = actual_paths[path]
        for method in sorted(set(expected_ops) | set(actual_ops)):
            if method not in expected_ops:
                problems.append(f"契约外接口: {method.upper()} {path}")
                continue
            if method not in actual_ops:
                problems.append(f"缺少接口: {method.upper()} {path}")
                continue
            _diff_operation(f"{method.upper()} {path}", expected_ops[method], actual_ops[method], problems)
            if len(problems) >= max_problems:
                return problems[:max_problems]
    return problems[:max_problems]
