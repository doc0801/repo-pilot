"""Spring Boot 后端门禁：Maven 测试/打包、探针导出 OpenAPI、契约 diff 与数据库配置检查。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from repopilot.events.logger import EventLogger
from repopilot.gates.backend import GateResult
from repopilot.gates.contract import diff_openapi
from repopilot.project_config import coerce_project_config
from repopilot.sandbox import BaseExecutor, SandboxError, SubprocessExecutor
from repopilot.schemas.protocol import GateFeedback
from repopilot.workspace.manifest import verify_manifest


def _tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[-limit:]


def _write_log(workspace: Path, relative: str, content: str) -> str:
    path = workspace / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return relative


def _contract_version(workspace: Path) -> str | None:
    meta_path = workspace / "contract" / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        return json.loads(meta_path.read_text(encoding="utf-8")).get("version")
    except (OSError, json.JSONDecodeError):
        return None


def _is_compile_error(output: str) -> bool:
    lowered = output.lower()
    return any(
        marker in lowered
        for marker in (
            "compilation error",
            "compilation failure",
            "could not resolve dependencies",
            "in offline mode",
        )
    )


class SpringBootBackendGate:
    def __init__(
        self,
        workspace: Path,
        *,
        logger: EventLogger | None = None,
        executor: BaseExecutor | None = None,
        project_config=None,
        test_timeout: float = 600.0,
        package_timeout: float = 300.0,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.contract_path = self.workspace / "contract" / "openapi.json"
        self.config = coerce_project_config(project_config)
        self.logger = logger
        self.executor = executor or SubprocessExecutor()
        self.test_timeout = test_timeout
        self.package_timeout = package_timeout
        package = self.config.backend.package or "com.example"
        self.package = package
        self.probe_package = f"{package}.repopilot"
        self.probe_relative = (
            f"src/test/java/{package.replace('.', '/')}/repopilot/ContractExportTest.java"
        )

    def run(
        self,
        *,
        attempt: int = 0,
        expected_contract_hash: str | None = None,
        manifest_path: str | None = None,
    ) -> GateResult:
        workspace = self.workspace
        backend_dir = workspace / "backend"
        contract_version = _contract_version(workspace)
        contract_problems: list[str] = []
        openapi_error: str | None = None
        tests_ok = False
        tests_output = ""
        package_output = ""
        failure_code: str | None = None
        failed_checks: list[str] = []
        affected_files: list[str] = []

        if manifest_path:
            manifest_problems = verify_manifest(
                workspace,
                manifest_path,
                expected_run_id=workspace.name,
                expected_attempt=attempt,
                expected_contract_version=contract_version,
            )
            if manifest_problems:
                contract_problems = manifest_problems
                if any("哈希" in problem for problem in manifest_problems):
                    failure_code = "ARTIFACT_HASH_MISMATCH"
                elif any("缺少" in problem for problem in manifest_problems):
                    failure_code = "MISSING_ARTIFACT"
                else:
                    failure_code = "ARTIFACT_VERSION_MISMATCH"
                failed_checks.append("manifest")
                affected_files.extend(
                    problem.split(": ", 1)[1]
                    for problem in manifest_problems
                    if ": " in problem
                )

        if failure_code is None:
            if not self.contract_path.is_file():
                contract_problems = ["缺少 contract/openapi.json"]
                failure_code = "MISSING_ARTIFACT"
                failed_checks.append("contract")
            elif expected_contract_hash:
                actual_hash = hashlib.sha256(self.contract_path.read_bytes()).hexdigest()
                if actual_hash != expected_contract_hash:
                    contract_problems = [
                        f"契约哈希不一致: 期望 {expected_contract_hash[:12]}，实际 {actual_hash[:12]}"
                    ]
                    failure_code = "CONTRACT_VERSION_MISMATCH"
                    failed_checks.append("contract_freeze")

        contract: dict | None = None
        if failure_code is None:
            try:
                contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                contract_problems = [f"contract/openapi.json 无法解析: {exc}"]
                failure_code = "MISSING_ARTIFACT"
                failed_checks.append("contract")

        if failure_code is None and contract is not None:
            structure_problems, db_problems = self._check_structure(backend_dir, contract)
            if structure_problems:
                contract_problems.extend(structure_problems)
                failed_checks.append("structure")
                failure_code = "MISSING_ARTIFACT"
            if db_problems:
                contract_problems.extend(db_problems)
                failed_checks.append("database_config")
                if failure_code is None:
                    failure_code = "DATABASE_CONFIG_INVALID"

        if failure_code is None and contract is not None:
            tests_ok, tests_output = self._run_maven_tests(backend_dir)
            if tests_output:
                _write_log(workspace, "logs/backend-maven-test.log", tests_output)
            if not tests_ok:
                failed_checks.append("test")
                failure_code = "COMPILE_FAILED" if _is_compile_error(tests_output) else "TEST_FAILED"

            out_path = workspace / "contract" / "backend-openapi.json"
            actual = None
            if out_path.is_file():
                try:
                    actual = json.loads(out_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    openapi_error = f"backend-openapi.json 无法解析: {exc}"
            else:
                openapi_error = "未生成 contract/backend-openapi.json（探针测试未成功执行）"

            if actual is None:
                contract_problems = [
                    f"导出 OpenAPI 失败: {openapi_error or '未知原因'}"
                ] + contract_problems
                failed_checks.append("openapi_export")
                if failure_code is None:
                    failure_code = "OPENAPI_EXPORT_FAILED"
            else:
                diff = diff_openapi(contract, actual)
                if diff:
                    contract_problems.extend(diff)
                    failed_checks.append("contract")
                    _write_log(
                        workspace,
                        "logs/contract-diff.json",
                        json.dumps(diff, ensure_ascii=False, indent=2),
                    )
                    if failure_code is None:
                        failure_code = "CONTRACT_MISMATCH"

        if failure_code is None:
            package_ok, package_output = self._run_package(backend_dir)
            if package_output:
                _write_log(workspace, "logs/backend-maven-package.log", package_output)
            if not package_ok:
                failed_checks.append("package")
                failure_code = "PACKAGE_FAILED"

        passed = failure_code is None and not contract_problems and tests_ok
        log_ref = None
        if failure_code == "PACKAGE_FAILED" and (
            workspace / "logs" / "backend-maven-package.log"
        ).is_file():
            log_ref = "logs/backend-maven-package.log"
        elif contract_problems and (workspace / "logs" / "contract-diff.json").is_file():
            log_ref = "logs/contract-diff.json"
        elif (workspace / "logs" / "backend-maven-test.log").is_file():
            log_ref = "logs/backend-maven-test.log"

        summary = self._summary(failure_code, contract_problems)
        details_parts: list[str] = []
        if contract_problems:
            details_parts.append("契约/产物问题:\n" + "\n".join(contract_problems[:10]))
        if tests_output and (not tests_ok or failure_code in {"TEST_FAILED", "COMPILE_FAILED"}):
            details_parts.append("Maven 测试输出（尾部）:\n" + _tail(tests_output, 2000))
        if package_output and failure_code == "PACKAGE_FAILED":
            details_parts.append("Maven 打包输出（尾部）:\n" + _tail(package_output, 2000))

        feedback = GateFeedback(
            gate_name="backend",
            passed=passed,
            failure_code=failure_code,
            summary=summary,
            affected_files=affected_files,
            failed_checks=failed_checks,
            reproduction=[
                "cd backend && mvn -o test",
                "cd backend && mvn -o -DskipTests package",
            ],
            log_ref=log_ref,
            contract_version=contract_version,
            attempt=attempt,
            details="\n\n".join(details_parts)[:3000],
        )
        result = GateResult(
            passed=passed,
            pytest_ok=tests_ok,
            contract_ok=not contract_problems,
            contract_problems=contract_problems,
            pytest_output=_tail(tests_output),
            openapi_error=openapi_error,
            feedback=feedback,
            stack="springboot",
        )
        if self.logger is not None:
            self.logger.emit(
                "gate",
                "backend_gate_done",
                passed=result.passed,
                pytest_ok=result.pytest_ok,
                contract_ok=result.contract_ok,
                problems=len(result.contract_problems),
                failure_code=failure_code,
                sandbox=self.executor.mode,
                backend_stack="springboot",
            )
        return result

    def _check_structure(self, backend_dir: Path, contract: dict) -> tuple[list[str], list[str]]:
        structure: list[str] = []
        db_problems: list[str] = []
        package_path = self.package.replace(".", "/")
        required = {
            "pom.xml": backend_dir / "pom.xml",
            f"src/main/java/{package_path}/Application.java": backend_dir
            / "src/main/java"
            / package_path
            / "Application.java",
            "src/main/resources/application.yml": backend_dir
            / "src/main/resources/application.yml",
            "src/test/resources/application-test.yml": backend_dir
            / "src/test/resources/application-test.yml",
            "src/main/resources/schema.sql": backend_dir
            / "src/main/resources/schema.sql",
        }
        for relative, path in required.items():
            if not path.is_file():
                structure.append(f"缺少 backend/{relative}")

        pom_path = backend_dir / "pom.xml"
        if pom_path.is_file():
            pom_text = pom_path.read_text(encoding="utf-8", errors="replace")
            backend = self.config.backend
            artifacts = [
                ("spring-boot-starter-parent", backend.framework_version),
                ("spring-boot-starter-web", ""),
                ("spring-boot-starter-validation", ""),
                ("mybatis-plus-spring-boot3-starter", backend.orm_version),
                ("mysql-connector-j", ""),
                ("h2", ""),
                ("springdoc-openapi-starter-webmvc-ui", backend.springdoc_version),
                ("spring-boot-starter-test", ""),
            ]
            if self._contract_has_auth(contract):
                artifacts.append(("spring-boot-starter-security", ""))
            for artifact, version in artifacts:
                if artifact not in pom_text:
                    structure.append(f"pom.xml 缺少依赖或配置: {artifact}")
                elif version and version not in pom_text:
                    structure.append(f"pom.xml 中 {artifact} 版本必须为 {version}")
            if backend.java_version and not re.search(
                rf"<java\.version>\s*{re.escape(backend.java_version)}\s*</java\.version>",
                pom_text,
            ):
                structure.append(f"pom.xml 中 java.version 必须为 {backend.java_version}")

        app_yml = backend_dir / "src/main/resources/application.yml"
        if app_yml.is_file():
            lower = app_yml.read_text(encoding="utf-8", errors="replace").lower()
            if "jdbc:mysql" not in lower:
                db_problems.append("application.yml 缺少 MySQL 数据源配置（jdbc:mysql://...）")
            if "com.mysql.cj.jdbc.driver" not in lower:
                db_problems.append(
                    "application.yml 缺少 MySQL 驱动 com.mysql.cj.jdbc.Driver"
                )
        test_yml = backend_dir / "src/test/resources/application-test.yml"
        if test_yml.is_file():
            lower = test_yml.read_text(encoding="utf-8", errors="replace").lower()
            if "jdbc:h2" not in lower:
                db_problems.append("application-test.yml 缺少 H2 测试数据源（jdbc:h2:...）")
            if "mode=mysql" not in lower:
                db_problems.append("application-test.yml 的 H2 连接串缺少 MODE=MySQL")
        return structure, db_problems

    @staticmethod
    def _contract_has_auth(contract: dict) -> bool:
        for methods in (contract.get("paths") or {}).values():
            for operation in methods.values():
                if isinstance(operation, dict) and operation.get("security"):
                    return True
        return False

    def _probe_source(self) -> str:
        return f"""package {self.probe_package};

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc(addFilters = false)
@ActiveProfiles("test")
class ContractExportTest {{

    @Autowired
    private MockMvc mockMvc;

    @Test
    void exportOpenApi() throws Exception {{
        MvcResult result = mockMvc.perform(get("/v3/api-docs"))
                .andExpect(status().isOk())
                .andReturn();
        String body = result.getResponse().getContentAsString(StandardCharsets.UTF_8);
        Path target = Path.of("..", "contract", "backend-openapi.json");
        Files.createDirectories(target.toAbsolutePath().getParent());
        Files.writeString(target, body);
    }}
}}
"""

    def _run_maven_tests(self, backend_dir: Path) -> tuple[bool, str]:
        probe_path = backend_dir / self.probe_relative
        out_path = self.workspace / "contract" / "backend-openapi.json"
        if out_path.exists():
            out_path.unlink()
        probe_path.parent.mkdir(parents=True, exist_ok=True)
        probe_path.write_text(self._probe_source(), encoding="utf-8")
        try:
            # Maven 依赖通过 -o 离线解析；但 MyBatis-Plus 3.5.7 初始化时会枚举非回环网卡，
            # Docker --network none 下会抛 "Unable to retrieve localhost"，因此测试容器保留默认网络接口。
            result = self.executor.run(
                ["mvn", "-o", "-B", "test"],
                backend_dir,
                timeout=self.test_timeout,
                network=True,
                kind="java",
            )
        except SandboxError as exc:
            return False, str(exc)
        finally:
            try:
                probe_path.unlink()
            except OSError:
                pass
        return result.returncode == 0, result.output

    def _run_package(self, backend_dir: Path) -> tuple[bool, str]:
        target_dir = backend_dir / "target"
        if target_dir.is_dir():
            for jar in target_dir.glob("*.jar"):
                try:
                    jar.unlink()
                except OSError:
                    pass
        try:
            result = self.executor.run(
                ["mvn", "-o", "-B", "-DskipTests", "package"],
                backend_dir,
                timeout=self.package_timeout,
                network=False,
                kind="java",
            )
        except SandboxError as exc:
            return False, str(exc)
        jars = (
            [p for p in target_dir.glob("*.jar") if not p.name.endswith(".original")]
            if target_dir.is_dir()
            else []
        )
        output = result.output
        if result.returncode == 0 and not jars:
            output = (output + "\n未生成可执行 jar 文件（backend/target/*.jar）").strip()
            return False, output
        return result.returncode == 0, output

    @staticmethod
    def _summary(failure_code: str | None, contract_problems: list[str]) -> str:
        if failure_code is None:
            return "后端 Maven 测试、打包与契约一致性均通过"
        if failure_code == "CONTRACT_MISMATCH":
            return f"后端实现与契约存在 {len(contract_problems)} 处差异"
        if failure_code == "TEST_FAILED":
            return "后端 Maven 测试未通过"
        if failure_code == "COMPILE_FAILED":
            return "后端 Maven 编译或依赖解析失败"
        if failure_code == "PACKAGE_FAILED":
            return "后端 Maven 打包失败或未生成 jar"
        if failure_code == "OPENAPI_EXPORT_FAILED":
            return "后端 OpenAPI 导出失败"
        if failure_code == "DATABASE_CONFIG_INVALID":
            return "后端数据库配置不符合要求（运行时 MySQL / 测试 H2）"
        if failure_code == "CONTRACT_VERSION_MISMATCH":
            return "契约文件哈希与冻结版本不一致"
        if failure_code == "ARTIFACT_HASH_MISMATCH":
            return "后端产物哈希与 manifest 不一致"
        if failure_code == "ARTIFACT_VERSION_MISMATCH":
            return "后端 manifest 的 run/attempt/契约版本不一致"
        if failure_code == "MISSING_ARTIFACT":
            return "缺少后端必需产物"
        return "后端门禁未通过"
