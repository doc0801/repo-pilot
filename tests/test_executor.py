import pytest

from repopilot.sandbox import (
    DockerExecutor,
    SandboxError,
    SubprocessExecutor,
    build_executor,
)
from repopilot.sandbox.executor import JAVA_IMAGE, NODE_IMAGE, PY_IMAGE


def test_build_executor_modes(tmp_path):
    assert isinstance(build_executor("subprocess", tmp_path), SubprocessExecutor)
    assert isinstance(build_executor("docker", tmp_path), DockerExecutor)
    with pytest.raises(ValueError):
        build_executor("unknown", tmp_path)


def test_subprocess_executor_runs_python(tmp_path):
    result = SubprocessExecutor().run(
        ["python", "-c", "print('hello sandbox')"], tmp_path, timeout=30
    )
    assert result.returncode == 0
    assert "hello sandbox" in result.output


def test_subprocess_executor_sanitizes_repopilot_env(monkeypatch, tmp_path):
    monkeypatch.setenv("REPOPILOT_MODEL_API_KEY", "secret-key")
    monkeypatch.setenv("REPOPILOT_SANDBOX_MODE", "docker")
    monkeypatch.setenv("NORMAL_VAR", "keep-me")

    env = SubprocessExecutor._build_env(tmp_path)

    assert all(not key.upper().startswith("REPOPILOT_") for key in env)
    assert env["NORMAL_VAR"] == "keep-me"
    assert env["PYTHONPATH"].startswith(str(tmp_path))


def test_subprocess_executor_timeout(tmp_path):
    result = SubprocessExecutor().run(
        ["python", "-c", "import time; time.sleep(5)"], tmp_path, timeout=1
    )
    assert result.timed_out
    assert result.returncode == 124


def test_docker_executor_command_construction(tmp_path):
    workspace = tmp_path.resolve()
    backend = workspace / "backend"
    backend.mkdir()
    executor = DockerExecutor(workspace, docker_bin="docker")

    cmd = executor._build_command(
        ["python", "-m", "pytest", "tests"], backend, network=False, kind="python"
    )
    assert cmd[0] == "run"
    assert "--rm" in cmd
    assert cmd[cmd.index("-v") + 1] == f"{workspace}:/workspace"
    assert cmd[cmd.index("-w") + 1] == "/workspace/backend"
    assert cmd[cmd.index("--network") + 1] == "none"
    assert cmd[-1] == "tests"
    assert PY_IMAGE in cmd

    node_cmd = executor._build_command(
        ["npm", "run", "build"], workspace / "frontend", network=False, kind="node"
    )
    assert NODE_IMAGE in node_cmd
    assert "repopilot_node_modules:/workspace/frontend/node_modules" in node_cmd
    assert "repopilot_npm_cache:/root/.npm" in node_cmd
    assert node_cmd[node_cmd.index("--network") + 1] == "none"


def test_docker_executor_with_registry(tmp_path):
    workspace = tmp_path.resolve()
    (workspace / "frontend").mkdir(parents=True)
    executor = DockerExecutor(workspace, registry="docker.m.daocloud.io/")

    assert executor._dockerfile().startswith("FROM docker.m.daocloud.io/library/python:3.12-slim")
    node_cmd = executor._build_command(
        ["npm", "install"], workspace / "frontend", network=True, kind="node"
    )
    assert "docker.m.daocloud.io/library/node:20-alpine" in node_cmd


def test_docker_executor_rejects_outside_workspace(tmp_path):
    executor = DockerExecutor(tmp_path / "ws")

    with pytest.raises(SandboxError):
        executor._build_command(
            ["python", "-c", "print(1)"], tmp_path, network=False, kind="python"
        )


def test_docker_executor_java_command_and_dockerfile(tmp_path):
    workspace = tmp_path.resolve()
    backend = workspace / "backend"
    backend.mkdir()
    executor = DockerExecutor(workspace, docker_bin="docker")

    cmd = executor._build_command(
        ["mvn", "-o", "test"], backend, network=False, kind="java"
    )
    assert JAVA_IMAGE in cmd
    assert cmd[cmd.index("--memory") + 1] == "2g"
    assert cmd[cmd.index("--network") + 1] == "none"
    assert cmd[cmd.index("-w") + 1] == "/workspace/backend"
    assert "MAVEN_OPTS=-Dmaven.repo.local=/root/.m2/repository" in cmd

    dockerfile = executor._dockerfile("java")
    assert dockerfile.startswith("FROM maven:3.9-eclipse-temurin-17")
    assert "spring-boot-starter-parent" in dockerfile
    assert "mybatis-plus-spring-boot3-starter" in dockerfile
    assert "springdoc-openapi-starter-webmvc-ui" in dockerfile
    assert "mvn -B -q package" in dockerfile

    registry_executor = DockerExecutor(workspace, registry="docker.m.daocloud.io/")
    assert registry_executor._dockerfile("java").startswith(
        "FROM docker.m.daocloud.io/library/maven:3.9-eclipse-temurin-17"
    )


def test_subprocess_executor_reports_missing_mvn(tmp_path, monkeypatch):
    monkeypatch.setattr("repopilot.sandbox.executor.shutil.which", lambda name: None)
    result = SubprocessExecutor().run(
        ["mvn", "-o", "test"], tmp_path, timeout=10, kind="java"
    )
    assert result.returncode == 127
    assert "未找到 mvn" in result.output
