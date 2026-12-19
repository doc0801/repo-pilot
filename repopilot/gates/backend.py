"""后端门禁：导出实现 OpenAPI 做契约 diff、校验 manifest/契约冻结并运行 pytest。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from repopilot.events.logger import EventLogger
from repopilot.gates.contract import diff_openapi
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


@dataclass
class GateResult:
    passed: bool
    pytest_ok: bool
    contract_ok: bool
    contract_problems: list[str] = field(default_factory=list)
    pytest_output: str = ""
    openapi_error: str | None = None
    feedback: GateFeedback | None = None


class BackendGate:
    def __init__(
        self,
        workspace: Path,
        *,
        logger: EventLogger | None = None,
        executor: BaseExecutor | None = None,
        export_timeout: float = 60.0,
        pytest_timeout: float = 180.0,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.contract_path = self.workspace / "contract" / "openapi.json"
        self.logger = logger
        self.executor = executor or SubprocessExecutor()
        self.export_timeout = export_timeout
        self.pytest_timeout = pytest_timeout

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
        pytest_ok = False
        pytest_output = ""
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

        if failure_code is None:
            contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
            if not (backend_dir / "app" / "main.py").is_file():
                openapi_error = "缺少 backend/app/main.py"
                contract_problems = [openapi_error]
                failure_code = "MISSING_ARTIFACT"
                failed_checks.append("manifest")
            else:
                try:
                    actual = self._export_openapi(backend_dir)
                except Exception as exc:  # noqa: BLE001
                    openapi_error = str(exc)
                    contract_problems = [f"导出 OpenAPI 失败: {exc}"]
                    failure_code = "OPENAPI_EXPORT_FAILED"
                    failed_checks.append("openapi_export")
                else:
                    contract_problems = diff_openapi(contract, actual)
                    if contract_problems:
                        failed_checks.append("contract")
                        _write_log(
                            workspace,
                            "logs/contract-diff.json",
                            json.dumps(contract_problems, ensure_ascii=False, indent=2),
                        )

            if backend_dir.is_dir():
                pytest_ok, pytest_output = self._run_pytest(backend_dir)
            else:
                pytest_ok, pytest_output = False, "缺少 backend 目录"
            if pytest_output:
                _write_log(workspace, "logs/backend-pytest.log", pytest_output)
            if not pytest_ok:
                failed_checks.append("pytest")

            if failure_code is None:
                if contract_problems:
                    failure_code = "CONTRACT_MISMATCH"
                elif not pytest_ok:
                    failure_code = "TEST_FAILED"

        passed = failure_code is None and not contract_problems and pytest_ok
        log_ref = None
        if not pytest_ok and (workspace / "logs" / "backend-pytest.log").is_file():
            log_ref = "logs/backend-pytest.log"
        elif contract_problems and (workspace / "logs" / "contract-diff.json").is_file():
            log_ref = "logs/contract-diff.json"

        summary = self._summary(failure_code, contract_problems)
        details_parts = []
        if contract_problems:
            details_parts.append("契约/产物问题:\n" + "\n".join(contract_problems[:10]))
        if not pytest_ok and pytest_output:
            details_parts.append("pytest 输出（尾部）:\n" + _tail(pytest_output, 2000))
        feedback = GateFeedback(
            gate_name="backend",
            passed=passed,
            failure_code=failure_code,
            summary=summary,
            affected_files=affected_files,
            failed_checks=failed_checks,
            reproduction=[
                "cd backend && python -m pytest -q",
                'cd backend && python -c "import json; from app.main import app; print(json.dumps(app.openapi()))"',
            ],
            log_ref=log_ref,
            contract_version=contract_version,
            attempt=attempt,
            details="\n\n".join(details_parts)[:3000],
        )
        result = GateResult(
            passed=passed,
            pytest_ok=pytest_ok,
            contract_ok=not contract_problems,
            contract_problems=contract_problems,
            pytest_output=_tail(pytest_output),
            openapi_error=openapi_error,
            feedback=feedback,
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
            )
        return result

    @staticmethod
    def _summary(failure_code: str | None, contract_problems: list[str]) -> str:
        if failure_code is None:
            return "后端契约一致性与 pytest 均通过"
        if failure_code == "CONTRACT_MISMATCH":
            return f"后端实现与契约存在 {len(contract_problems)} 处差异"
        if failure_code == "TEST_FAILED":
            return "后端 pytest 未通过"
        if failure_code == "OPENAPI_EXPORT_FAILED":
            return "后端 OpenAPI 导出失败"
        if failure_code == "CONTRACT_VERSION_MISMATCH":
            return "契约文件哈希与冻结版本不一致"
        if failure_code == "ARTIFACT_HASH_MISMATCH":
            return "后端产物哈希与 manifest 不一致"
        if failure_code == "ARTIFACT_VERSION_MISMATCH":
            return "后端 manifest 的 run/attempt/契约版本不一致"
        if failure_code == "MISSING_ARTIFACT":
            return "缺少后端必需产物"
        return "后端门禁未通过"

    def _export_openapi(self, backend_dir: Path) -> dict:
        out_path = self.workspace / "contract" / "backend-openapi.json"
        code = (
            "import json, sys\n"
            "from app.main import app\n"
            "with open(sys.argv[1], 'w', encoding='utf-8') as fh:\n"
            "    json.dump(app.openapi(), fh, ensure_ascii=False, indent=2)\n"
        )
        result = self.executor.run(
            ["python", "-c", code, "../contract/backend-openapi.json"],
            backend_dir,
            timeout=self.export_timeout,
            network=False,
            kind="python",
        )
        if result.returncode != 0:
            raise RuntimeError(f"导入 app.main 失败: {_tail(result.output.strip(), 2000)}")
        return json.loads(out_path.read_text(encoding="utf-8"))

    def _run_pytest(self, backend_dir: Path) -> tuple[bool, str]:
        if not (backend_dir / "tests").is_dir():
            return False, "缺少 backend/tests 目录"
        try:
            result = self.executor.run(
                ["python", "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "tests"],
                backend_dir,
                timeout=self.pytest_timeout,
                network=False,
                kind="python",
            )
        except SandboxError as exc:
            return False, str(exc)
        return result.returncode == 0, result.output
