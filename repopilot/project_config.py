"""目标软件项目配置：统一前后端技术栈、数据库与 API 约定。

ProjectConfig 是工作流中唯一的技术栈事实来源，落盘到工作区 project_config.json，
并随 State / Worker payload / Revision 工作区传递；旧工作区缺省回退到 FastAPI。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

BackendStack = Literal["fastapi", "springboot"]
SUPPORTED_BACKEND_STACKS: tuple[str, ...] = ("fastapi", "springboot")

# 生成 Prompt、Maven 预热镜像与门禁检查共用同一份版本/规格常量
STACK_SPECS: dict[str, dict[str, str]] = {
    "fastapi": {
        "stack": "fastapi",
        "language": "Python",
        "framework": "FastAPI",
        "build_tool": "pip",
        "orm": "SQLAlchemy",
        "test_framework": "pytest",
        "package": "",
        "java_version": "",
        "framework_version": "",
        "orm_version": "",
        "springdoc_version": "",
        "database_runtime": "MySQL",
        "database_test": "SQLite",
    },
    "springboot": {
        "stack": "springboot",
        "language": "Java",
        "framework": "Spring Boot",
        "build_tool": "Maven",
        "orm": "MyBatis-Plus",
        "test_framework": "JUnit 5",
        "package": "com.example",
        "java_version": "17",
        "framework_version": "3.3.5",
        "orm_version": "3.5.7",
        "springdoc_version": "2.6.0",
        "database_runtime": "MySQL",
        "database_test": "H2",
    },
}


class FrontendConfig(BaseModel):
    language: str = "JavaScript"
    framework: str = "Vue3"
    ui_library: str = "Element Plus"


class BackendConfig(BaseModel):
    stack: BackendStack = "fastapi"
    language: str = "Python"
    framework: str = "FastAPI"
    build_tool: str = "pip"
    orm: str = "SQLAlchemy"
    test_framework: str = "pytest"
    package: str = ""
    java_version: str = ""
    framework_version: str = ""
    orm_version: str = ""
    springdoc_version: str = ""


class DatabaseConfig(BaseModel):
    runtime: str = "MySQL"
    test: str = "SQLite"


class ApiConfig(BaseModel):
    style: str = "RESTful"
    specification: str = "OpenAPI"


class ProjectConfig(BaseModel):
    frontend: FrontendConfig = Field(default_factory=FrontendConfig)
    backend: BackendConfig = Field(default_factory=BackendConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)


def normalize_backend_stack(value: str | None) -> str:
    stack = (value or "").strip().lower() or "fastapi"
    if stack not in SUPPORTED_BACKEND_STACKS:
        raise ValueError(
            f"不支持的后端技术栈: {value}（可选: {', '.join(SUPPORTED_BACKEND_STACKS)}）"
        )
    return stack


def build_project_config(backend_stack: str | None = "fastapi") -> ProjectConfig:
    stack = normalize_backend_stack(backend_stack)
    spec = STACK_SPECS[stack]
    return ProjectConfig(
        frontend=FrontendConfig(),
        backend=BackendConfig(
            stack=stack,
            language=spec["language"],
            framework=spec["framework"],
            build_tool=spec["build_tool"],
            orm=spec["orm"],
            test_framework=spec["test_framework"],
            package=spec["package"],
            java_version=spec["java_version"],
            framework_version=spec["framework_version"],
            orm_version=spec["orm_version"],
            springdoc_version=spec["springdoc_version"],
        ),
        database=DatabaseConfig(
            runtime=spec["database_runtime"],
            test=spec["database_test"],
        ),
        api=ApiConfig(),
    )


def coerce_project_config(value: ProjectConfig | dict[str, Any] | None) -> ProjectConfig:
    if isinstance(value, ProjectConfig):
        return value
    if isinstance(value, dict):
        return ProjectConfig.model_validate(value)
    return build_project_config("fastapi")


def backend_stack_of(value: ProjectConfig | dict[str, Any] | None) -> str:
    return coerce_project_config(value).backend.stack


def load_project_config(workspace: Path) -> ProjectConfig:
    """读取工作区 project_config.json；旧工作区缺失时回退 FastAPI。"""
    path = Path(workspace) / "project_config.json"
    if not path.is_file():
        return build_project_config("fastapi")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 project_config.json: {exc}") from exc
    return ProjectConfig.model_validate(data)


def write_project_config(workspace: Path, config: ProjectConfig) -> Path:
    path = Path(workspace) / "project_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(config.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def project_config_summary(value: ProjectConfig | dict[str, Any] | None) -> str:
    """供 Prompt / 日志展示的技术栈摘要。"""
    config = coerce_project_config(value)
    backend = config.backend
    frontend = config.frontend
    if backend.stack == "springboot":
        backend_line = (
            f"{backend.language} {backend.java_version} + {backend.framework} "
            f"{backend.framework_version} + {backend.orm} {backend.orm_version} + "
            f"{backend.build_tool}（基础包名 {backend.package}，OpenAPI 由 springdoc "
            f"{backend.springdoc_version} 导出）"
        )
    else:
        backend_line = (
            f"{backend.language} + {backend.framework} + {backend.orm} + {backend.build_tool}"
        )
    return "\n".join(
        [
            f"前端: {frontend.language} + {frontend.framework} + {frontend.ui_library}",
            f"后端: {backend_line}",
            f"测试: {backend.test_framework}",
            f"数据库: {config.database.runtime}（测试使用 {config.database.test}）",
            f"API: {config.api.style} + {config.api.specification}",
        ]
    )


def backend_stack_label(value: ProjectConfig | dict[str, Any] | None) -> str:
    config = coerce_project_config(value)
    backend = config.backend
    if backend.stack == "springboot":
        return f"Spring Boot（{backend.language} {backend.java_version}）"
    return f"{backend.framework}（{backend.language}）"
