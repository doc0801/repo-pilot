import json

import pytest

from repopilot.project_config import (
    backend_stack_label,
    backend_stack_of,
    build_project_config,
    coerce_project_config,
    load_project_config,
    normalize_backend_stack,
    project_config_summary,
    write_project_config,
)
from repopilot.revision import create_revision_workspace
from repopilot.workspace import create_run_workspace
from repopilot.workspace.manifest import build_manifest


def test_build_project_config_fastapi_defaults():
    config = build_project_config()
    assert config.backend.stack == "fastapi"
    assert config.backend.language == "Python"
    assert config.backend.framework == "FastAPI"
    assert config.backend.orm == "SQLAlchemy"
    assert config.frontend.framework == "Vue3"
    assert config.database.runtime == "MySQL"
    assert config.database.test == "SQLite"


def test_build_project_config_springboot():
    config = build_project_config("springboot")
    assert config.backend.stack == "springboot"
    assert config.backend.language == "Java"
    assert config.backend.framework == "Spring Boot"
    assert config.backend.framework_version == "3.3.5"
    assert config.backend.java_version == "17"
    assert config.backend.orm == "MyBatis-Plus"
    assert config.backend.orm_version == "3.5.7"
    assert config.backend.build_tool == "Maven"
    assert config.backend.test_framework == "JUnit 5"
    assert config.backend.package == "com.example"
    assert config.database.test == "H2"


def test_normalize_backend_stack():
    assert normalize_backend_stack(None) == "fastapi"
    assert normalize_backend_stack("") == "fastapi"
    assert normalize_backend_stack(" SpringBoot ") == "springboot"
    with pytest.raises(ValueError, match="不支持的后端技术栈"):
        normalize_backend_stack("django")


def test_project_config_helpers():
    config = build_project_config("springboot")
    assert backend_stack_of(config) == "springboot"
    assert backend_stack_of(config.model_dump()) == "springboot"
    assert backend_stack_of(None) == "fastapi"
    assert coerce_project_config(None).backend.stack == "fastapi"
    assert "Spring Boot" in backend_stack_label(config)
    assert "Java 17" in backend_stack_label(config)
    summary = project_config_summary(config)
    assert "Java 17" in summary
    assert "Spring Boot" in summary
    assert "MyBatis-Plus" in summary
    assert "H2" in summary


def test_write_and_load_project_config(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = build_project_config("springboot")
    write_project_config(workspace, config)
    loaded = load_project_config(workspace)
    assert loaded.backend.stack == "springboot"
    assert loaded.model_dump() == config.model_dump()


def test_load_project_config_legacy_workspace_defaults_fastapi(tmp_path):
    workspace = tmp_path / "legacy"
    workspace.mkdir()
    assert load_project_config(workspace).backend.stack == "fastapi"


def test_revision_workspace_copies_config_and_ignores_target(tmp_path):
    root = tmp_path / "workspaces"
    canonical = create_run_workspace(root, "学生信息管理系统")
    write_project_config(canonical, build_project_config("springboot"))
    target = canonical / "backend" / "target"
    target.mkdir(parents=True)
    (target / "old.jar").write_bytes(b"jar")

    rev = create_revision_workspace(root, canonical, "rev1")
    assert (rev / "project_config.json").is_file()
    data = json.loads((rev / "project_config.json").read_text(encoding="utf-8"))
    assert data["backend"]["stack"] == "springboot"
    assert not (rev / "backend" / "target").exists()


def test_manifest_ignores_target_directory(tmp_path):
    (tmp_path / "backend" / "src").mkdir(parents=True)
    (tmp_path / "backend" / "src" / "Main.java").write_text("class Main {}", encoding="utf-8")
    target = tmp_path / "backend" / "target"
    target.mkdir()
    (target / "demo.jar").write_bytes(b"jar")
    manifest_ref = build_manifest(tmp_path, "backend", "backend")
    data = json.loads((tmp_path / manifest_ref).read_text(encoding="utf-8"))
    paths = {entry["path"] for entry in data["files"]}
    assert paths == {"backend/src/Main.java"}
