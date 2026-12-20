import hashlib
import json
from pathlib import Path

import pytest

from repopilot.gates.backend import BackendGate
from repopilot.gates.backend_springboot import SpringBootBackendGate
from repopilot.gates.contract import compile_openapi
from repopilot.project_config import build_project_config, write_project_config
from repopilot.sandbox import BaseExecutor, ExecResult
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
    SchemaSpec,
)
from repopilot.workspace.manifest import build_manifest


def _student_fields() -> list[FieldSpec]:
    return [
        FieldSpec(name="id", type="integer"),
        FieldSpec(name="name", type="string"),
        FieldSpec(name="email", type="string", required=False),
    ]


def _architecture(auth_required: bool = False) -> ArchitectOutput:
    return ArchitectOutput(
        summary="学生管理",
        auth_required=auth_required,
        entities=[
            EntitySpec(name="Student", table_name="students", fields=_student_fields())
        ],
        schemas=[SchemaSpec(name="StudentOut", fields=_student_fields())],
        endpoints=[
            EndpointSpec(
                method="GET",
                path="/api/students",
                summary="学生列表",
                auth_required=auth_required,
                response_schema="StudentOut",
            )
        ],
    )


def _write_contract(workspace: Path, *, auth_required: bool = False) -> dict:
    contract = compile_openapi(_architecture(auth_required))
    contract_dir = workspace / "contract"
    contract_dir.mkdir(parents=True, exist_ok=True)
    (contract_dir / "openapi.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    contract_hash = hashlib.sha256((contract_dir / "openapi.json").read_bytes()).hexdigest()
    (contract_dir / "meta.json").write_text(
        json.dumps({"version": f"v1-{contract_hash[:8]}", "sha256": contract_hash}),
        encoding="utf-8",
    )
    return contract


def _springdoc_style(contract: dict) -> dict:
    """把契约改写成 springdoc/OpenAPI 3.0 风格：数值 format + nullable。"""
    actual = json.loads(json.dumps(contract))

    def walk(node):
        if isinstance(node, dict):
            if "anyOf" in node:
                non_null = [
                    item
                    for item in node["anyOf"]
                    if not (isinstance(item, dict) and item.get("type") == "null")
                ]
                if len(non_null) == 1 and isinstance(non_null[0], dict):
                    inner = dict(non_null[0])
                    inner["nullable"] = True
                    node.clear()
                    node.update(inner)
            if node.get("type") == "integer":
                node["format"] = "int64"
            for value in list(node.values()):
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(actual)
    return actual


def _write_backend(
    workspace: Path,
    *,
    include_security: bool = False,
    mysql_config: bool = True,
    h2_config: bool = True,
) -> None:
    backend = build_project_config("springboot").backend
    backend_dir = workspace / "backend"
    src = backend_dir / "src" / "main" / "java" / "com" / "example"
    src.mkdir(parents=True, exist_ok=True)
    resources = backend_dir / "src" / "main" / "resources"
    resources.mkdir(parents=True, exist_ok=True)
    test_resources = backend_dir / "src" / "test" / "resources"
    test_resources.mkdir(parents=True, exist_ok=True)

    security_dep = (
        "<dependency><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-security</artifactId></dependency>"
        if include_security
        else ""
    )
    pom = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<project xmlns="http://maven.apache.org/POM/4.0.0">'
        "<modelVersion>4.0.0</modelVersion>"
        "<parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId>"
        f"<version>{backend.framework_version}</version><relativePath/></parent>"
        "<groupId>com.example</groupId><artifactId>demo</artifactId><version>1.0.0</version>"
        f"<properties><java.version>{backend.java_version}</java.version></properties>"
        "<dependencies>"
        "<dependency><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-web</artifactId></dependency>"
        "<dependency><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-validation</artifactId></dependency>"
        "<dependency><groupId>com.baomidou</groupId>"
        f"<artifactId>mybatis-plus-spring-boot3-starter</artifactId><version>{backend.orm_version}</version>"
        "</dependency>"
        "<dependency><groupId>com.mysql</groupId>"
        "<artifactId>mysql-connector-j</artifactId><scope>runtime</scope></dependency>"
        "<dependency><groupId>com.h2database</groupId>"
        "<artifactId>h2</artifactId><scope>test</scope></dependency>"
        "<dependency><groupId>org.springdoc</groupId>"
        "<artifactId>springdoc-openapi-starter-webmvc-ui</artifactId>"
        f"<version>{backend.springdoc_version}</version></dependency>"
        "<dependency><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-test</artifactId><scope>test</scope></dependency>"
        f"{security_dep}"
        "</dependencies>"
        "</project>"
    )
    (backend_dir / "pom.xml").write_text(pom, encoding="utf-8")
    (src / "Application.java").write_text(
        "package com.example; public class Application {}", encoding="utf-8"
    )
    if mysql_config:
        app_yml = (
            "spring:\n"
            "  datasource:\n"
            "    url: jdbc:mysql://localhost:3306/demo\n"
            "    driver-class-name: com.mysql.cj.jdbc.Driver\n"
        )
    else:
        app_yml = "spring:\n  datasource:\n    url: jdbc:postgresql://localhost/demo\n"
    (resources / "application.yml").write_text(app_yml, encoding="utf-8")
    if h2_config:
        test_yml = (
            "spring:\n"
            "  datasource:\n"
            "    url: jdbc:h2:mem:repopilot;MODE=MySQL;DB_CLOSE_DELAY=-1\n"
            "    driver-class-name: org.h2.Driver\n"
        )
    else:
        test_yml = "spring:\n  datasource:\n    url: jdbc:h2:mem:repopilot\n"
    (test_resources / "application-test.yml").write_text(test_yml, encoding="utf-8")
    (resources / "schema.sql").write_text(
        "CREATE TABLE IF NOT EXISTS students (id BIGINT PRIMARY KEY, name VARCHAR(255));\n",
        encoding="utf-8",
    )


class _FakeMavenExecutor(BaseExecutor):
    mode = "fake"

    def __init__(
        self,
        *,
        contract: dict | None = None,
        test_code: int = 0,
        test_output: str = "Tests run: 1, Failures: 0",
        package_code: int = 0,
        package_output: str = "BUILD SUCCESS",
        write_openapi: bool = True,
        openapi_transform=None,
        create_jar: bool = True,
    ) -> None:
        self.contract = contract
        self.test_code = test_code
        self.test_output = test_output
        self.package_code = package_code
        self.package_output = package_output
        self.write_openapi = write_openapi
        self.openapi_transform = openapi_transform
        self.create_jar = create_jar
        self.calls: list[dict] = []
        self.probe_present = False

    def run(self, cmd, cwd, *, timeout, network=True, kind="python"):
        cwd = Path(cwd)
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "timeout": timeout,
                "network": network,
                "kind": kind,
            }
        )
        if "test" in cmd:
            probe = cwd / "src/test/java/com/example/repopilot/ContractExportTest.java"
            self.probe_present = probe.is_file()
            if self.write_openapi:
                contract = self.contract or json.loads(
                    (cwd.parent / "contract" / "openapi.json").read_text(encoding="utf-8")
                )
                actual = (
                    self.openapi_transform(contract)
                    if self.openapi_transform is not None
                    else contract
                )
                (cwd.parent / "contract" / "backend-openapi.json").write_text(
                    json.dumps(actual, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            return ExecResult(self.test_code, self.test_output)
        if "package" in cmd:
            if self.package_code == 0 and self.create_jar:
                target = cwd / "target"
                target.mkdir(exist_ok=True)
                (target / "demo-1.0.0.jar").write_bytes(b"jar")
            return ExecResult(self.package_code, self.package_output)
        return ExecResult(0, "")


def _gate(workspace: Path, executor: _FakeMavenExecutor) -> SpringBootBackendGate:
    return SpringBootBackendGate(
        workspace, executor=executor, project_config=build_project_config("springboot")
    )


def test_springboot_gate_passes_and_cleans_probe(tmp_path):
    contract = _write_contract(tmp_path)
    _write_backend(tmp_path)
    executor = _FakeMavenExecutor(contract=contract, openapi_transform=_springdoc_style)

    result = _gate(tmp_path, executor).run(attempt=1)

    assert result.passed, result.contract_problems
    assert result.stack == "springboot"
    assert result.pytest_ok
    assert result.contract_ok
    assert result.contract_problems == []
    assert [call["cmd"][-1] for call in executor.calls] == ["test", "package"]
    assert all(call["kind"] == "java" for call in executor.calls)
    assert executor.calls[0]["network"] is True
    assert executor.calls[1]["network"] is False
    assert executor.probe_present is True
    probe = (
        tmp_path
        / "backend"
        / "src"
        / "test"
        / "java"
        / "com"
        / "example"
        / "repopilot"
        / "ContractExportTest.java"
    )
    assert not probe.exists()
    assert (tmp_path / "logs" / "backend-maven-test.log").is_file()
    assert (tmp_path / "logs" / "backend-maven-package.log").is_file()
    feedback = result.feedback
    assert feedback is not None
    assert feedback.gate_name == "backend"
    assert feedback.passed is True
    assert feedback.attempt == 1
    assert any("mvn" in command for command in feedback.reproduction)


def test_springboot_gate_missing_pom(tmp_path):
    _write_contract(tmp_path)
    executor = _FakeMavenExecutor()

    result = _gate(tmp_path, executor).run()

    assert not result.passed
    assert result.feedback is not None
    assert result.feedback.failure_code == "MISSING_ARTIFACT"
    assert any("pom.xml" in problem for problem in result.contract_problems)
    assert executor.calls == []


def test_springboot_gate_requires_security_dependency_for_auth(tmp_path):
    _write_contract(tmp_path, auth_required=True)
    _write_backend(tmp_path, include_security=False)
    executor = _FakeMavenExecutor()

    result = _gate(tmp_path, executor).run()

    assert not result.passed
    assert result.feedback.failure_code == "MISSING_ARTIFACT"
    assert any("spring-boot-starter-security" in p for p in result.contract_problems)
    assert executor.calls == []


def test_springboot_gate_database_config_invalid(tmp_path):
    _write_contract(tmp_path)
    _write_backend(tmp_path, mysql_config=False)
    executor = _FakeMavenExecutor()

    result = _gate(tmp_path, executor).run()

    assert not result.passed
    assert result.feedback.failure_code == "DATABASE_CONFIG_INVALID"
    assert any("MySQL" in problem for problem in result.contract_problems)
    assert executor.calls == []


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("COMPILATION ERROR: cannot find symbol", "COMPILE_FAILED"),
        ("Tests run: 1, Failures: 1, Errors: 0", "TEST_FAILED"),
    ],
)
def test_springboot_gate_test_failures(tmp_path, output, expected):
    _write_contract(tmp_path)
    _write_backend(tmp_path)
    executor = _FakeMavenExecutor(test_code=1, test_output=output, write_openapi=False)

    result = _gate(tmp_path, executor).run(attempt=2)

    assert not result.passed
    assert not result.pytest_ok
    assert result.feedback.failure_code == expected
    assert result.feedback.log_ref == "logs/backend-maven-test.log"
    assert "Maven" in result.feedback.summary
    assert (
        not (
            tmp_path
            / "backend"
            / "src"
            / "test"
            / "java"
            / "com"
            / "example"
            / "repopilot"
            / "ContractExportTest.java"
        ).exists()
    )


def test_springboot_gate_contract_mismatch(tmp_path):
    contract = _write_contract(tmp_path)
    _write_backend(tmp_path)

    def drop_path(contract_data):
        actual = _springdoc_style(contract_data)
        del actual["paths"]["/api/students"]
        return actual

    executor = _FakeMavenExecutor(contract=contract, openapi_transform=drop_path)
    result = _gate(tmp_path, executor).run()

    assert not result.passed
    assert result.pytest_ok
    assert not result.contract_ok
    assert result.feedback.failure_code == "CONTRACT_MISMATCH"
    assert any("缺少路径" in problem for problem in result.contract_problems)
    assert (tmp_path / "logs" / "contract-diff.json").is_file()


def test_springboot_gate_openapi_export_failed(tmp_path):
    _write_contract(tmp_path)
    _write_backend(tmp_path)
    executor = _FakeMavenExecutor(write_openapi=False)

    result = _gate(tmp_path, executor).run()

    assert result.pytest_ok
    assert not result.passed
    assert not result.contract_ok
    assert result.feedback.failure_code == "OPENAPI_EXPORT_FAILED"
    assert result.openapi_error
    assert any("导出 OpenAPI 失败" in problem for problem in result.contract_problems)


def test_springboot_gate_package_failed(tmp_path):
    contract = _write_contract(tmp_path)
    _write_backend(tmp_path)
    executor = _FakeMavenExecutor(
        contract=contract,
        openapi_transform=_springdoc_style,
        package_code=1,
        package_output="BUILD FAILURE",
    )

    result = _gate(tmp_path, executor).run()

    assert result.pytest_ok
    assert result.contract_ok
    assert not result.passed
    assert result.feedback.failure_code == "PACKAGE_FAILED"
    assert result.feedback.log_ref == "logs/backend-maven-package.log"


def test_springboot_gate_package_missing_jar(tmp_path):
    contract = _write_contract(tmp_path)
    _write_backend(tmp_path)
    executor = _FakeMavenExecutor(
        contract=contract, openapi_transform=_springdoc_style, create_jar=False
    )

    result = _gate(tmp_path, executor).run()

    assert not result.passed
    assert result.feedback.failure_code == "PACKAGE_FAILED"
    assert "未生成可执行 jar" in result.feedback.details


def test_springboot_gate_manifest_tamper(tmp_path):
    _write_contract(tmp_path)
    _write_backend(tmp_path)
    manifest_ref = build_manifest(tmp_path, "backend", "backend")
    (tmp_path / "backend" / "pom.xml").write_text("tampered", encoding="utf-8")
    executor = _FakeMavenExecutor()

    result = _gate(tmp_path, executor).run(manifest_path=manifest_ref)

    assert not result.passed
    assert result.feedback.failure_code == "ARTIFACT_HASH_MISMATCH"
    assert any("pom.xml" in path for path in result.feedback.affected_files)
    assert executor.calls == []


def test_backend_gate_facade_dispatches_by_workspace_config(tmp_path):
    _write_contract(tmp_path)
    _write_backend(tmp_path)
    write_project_config(tmp_path, build_project_config("springboot"))
    executor = _FakeMavenExecutor(openapi_transform=_springdoc_style)

    gate = BackendGate(tmp_path, executor=executor)
    assert gate.stack == "springboot"
    result = gate.run()

    assert result.passed, result.contract_problems
    assert result.stack == "springboot"
    assert len(executor.calls) == 2
