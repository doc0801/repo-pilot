"""前端门禁：npm install/build、接口覆盖静态检查、manifest 与契约冻结校验。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from repopilot.events.logger import EventLogger
from repopilot.sandbox import BaseExecutor, SandboxError, SubprocessExecutor
from repopilot.schemas.protocol import GateFeedback
from repopilot.workspace.manifest import verify_manifest

CALL_RE = re.compile(
    r"\.(get|post|put|delete|patch)\s*\(\s*(?:`([^`]*)`|'([^']*)'|\"([^\"]*)\")",
    re.IGNORECASE,
)
TEMPLATE_PARAM_RE = re.compile(r"\$\{[^}]+\}")
PARAM_RE = re.compile(r"\{[^}]+\}")
SOURCE_SUFFIXES = {".js", ".vue", ".ts"}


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


def _normalize_path(path: str) -> str:
    normalized = TEMPLATE_PARAM_RE.sub("{id}", path.strip())
    normalized = PARAM_RE.sub("{id}", normalized)
    if normalized.endswith("/"):
        normalized += "{id}"
    return normalized


def extract_api_calls(source: str) -> set[tuple[str, str]]:
    """从 JS/Vue 源码中提取 .get/.post/... 调用里的 /api 路径。"""
    calls: set[tuple[str, str]] = set()
    for match in CALL_RE.finditer(source):
        method = match.group(1).upper()
        raw_path = match.group(2) or match.group(3) or match.group(4) or ""
        raw_path = raw_path.strip()
        if not raw_path.startswith("/api"):
            continue
        calls.add((method, _normalize_path(raw_path)))
    return calls


def check_api_coverage(contract: dict, src_dir: Path) -> list[str]:
    """检查前端源码是否覆盖契约中的全部 (method, path)，且没有契约外调用。"""
    expected: set[tuple[str, str]] = set()
    for path, methods in contract.get("paths", {}).items():
        for method in methods:
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                expected.add((method.upper(), _normalize_path(path)))

    found: set[tuple[str, str]] = set()
    if src_dir.is_dir():
        for file in src_dir.rglob("*"):
            if not file.is_file() or file.suffix not in SOURCE_SUFFIXES:
                continue
            try:
                found |= extract_api_calls(file.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, OSError):
                continue

    problems: list[str] = []
    for method, path in sorted(expected - found):
        problems.append(f"缺少接口调用: {method} {path}")
    for method, path in sorted(found - expected):
        problems.append(f"契约外接口调用: {method} {path}")
    return problems


@dataclass
class FrontendGateResult:
    passed: bool
    build_ok: bool
    api_ok: bool
    api_problems: list[str] = field(default_factory=list)
    build_output: str = ""
    install_output: str = ""
    feedback: GateFeedback | None = None


class FrontendGate:
    def __init__(
        self,
        workspace: Path,
        *,
        logger: EventLogger | None = None,
        executor: BaseExecutor | None = None,
        npm_registry: str = "",
        install_timeout: float = 300.0,
        build_timeout: float = 240.0,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.frontend_dir = self.workspace / "frontend"
        self.contract_path = self.workspace / "contract" / "openapi.json"
        self.logger = logger
        self.executor = executor or SubprocessExecutor()
        self.npm_registry = npm_registry
        self.install_timeout = install_timeout
        self.build_timeout = build_timeout

    def run(
        self,
        *,
        attempt: int = 0,
        expected_contract_hash: str | None = None,
        manifest_path: str | None = None,
    ) -> FrontendGateResult:
        workspace = self.workspace
        contract_version = _contract_version(workspace)
        build_ok = False
        api_ok = False
        install_output = ""
        build_output = ""
        api_problems: list[str] = []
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
                api_problems = manifest_problems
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
                api_problems = ["缺少 contract/openapi.json"]
                failure_code = "MISSING_ARTIFACT"
                failed_checks.append("contract")
            elif expected_contract_hash:
                actual_hash = hashlib.sha256(self.contract_path.read_bytes()).hexdigest()
                if actual_hash != expected_contract_hash:
                    api_problems = [
                        f"契约哈希不一致: 期望 {expected_contract_hash[:12]}，实际 {actual_hash[:12]}"
                    ]
                    failure_code = "CONTRACT_VERSION_MISMATCH"
                    failed_checks.append("contract_freeze")

        if failure_code is None:
            contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
            if not (self.frontend_dir / "package.json").is_file():
                build_output = "缺少 frontend/package.json"
                api_problems = [build_output]
                failure_code = "MISSING_ARTIFACT"
                failed_checks.append("manifest")
            else:
                install_cmd = ["npm", "install", "--no-audit", "--no-fund", "--prefer-offline"]
                if self.npm_registry:
                    install_cmd += ["--registry", self.npm_registry]
                install_ok, install_output = self._run_cmd(
                    install_cmd, self.frontend_dir, self.install_timeout, network=True
                )
                if install_output:
                    _write_log(workspace, "logs/frontend-install.log", install_output)
                if not install_ok:
                    build_output = "npm install 失败"
                    failure_code = "INSTALL_FAILED"
                    failed_checks.append("install")
                else:
                    build_ok, build_output = self._run_cmd(
                        ["npm", "run", "build"],
                        self.frontend_dir,
                        self.build_timeout,
                        network=False,
                    )
                    if build_output:
                        _write_log(workspace, "logs/frontend-build.log", build_output)
                    if not build_ok:
                        failure_code = "BUILD_FAILED"
                        failed_checks.append("build")
                    elif not (self.frontend_dir / "dist" / "index.html").is_file():
                        build_ok = False
                        build_output += "\n未生成 frontend/dist/index.html"
                        failure_code = "BUILD_FAILED"
                        failed_checks.append("build")

                if (self.frontend_dir / "src").is_dir():
                    api_problems = check_api_coverage(contract, self.frontend_dir / "src")
                else:
                    api_problems = ["缺少 frontend/src 目录"]
                if api_problems:
                    failed_checks.append("api_coverage")
                    _write_log(
                        workspace,
                        "logs/frontend-api-coverage.json",
                        json.dumps(api_problems, ensure_ascii=False, indent=2),
                    )
                api_ok = not api_problems
                if failure_code is None and api_problems:
                    failure_code = "API_COVERAGE_MISMATCH"

        passed = failure_code is None and build_ok and api_ok
        log_ref = None
        if failure_code == "BUILD_FAILED" and (workspace / "logs" / "frontend-build.log").is_file():
            log_ref = "logs/frontend-build.log"
        elif failure_code == "INSTALL_FAILED" and (
            workspace / "logs" / "frontend-install.log"
        ).is_file():
            log_ref = "logs/frontend-install.log"
        elif failure_code == "API_COVERAGE_MISMATCH" and (
            workspace / "logs" / "frontend-api-coverage.json"
        ).is_file():
            log_ref = "logs/frontend-api-coverage.json"

        details_parts = []
        if api_problems:
            details_parts.append("接口/产物问题:\n" + "\n".join(api_problems[:10]))
        if not build_ok and build_output:
            details_parts.append("构建输出（尾部）:\n" + _tail(build_output, 2000))
        feedback = GateFeedback(
            gate_name="frontend",
            passed=passed,
            failure_code=failure_code,
            summary=self._summary(failure_code, api_problems),
            affected_files=affected_files,
            failed_checks=failed_checks,
            reproduction=[
                "cd frontend && npm install",
                "cd frontend && npm run build",
            ],
            log_ref=log_ref,
            contract_version=contract_version,
            attempt=attempt,
            details="\n\n".join(details_parts)[:3000],
        )
        result = FrontendGateResult(
            passed=passed,
            build_ok=build_ok,
            api_ok=api_ok,
            api_problems=api_problems,
            build_output=_tail(build_output),
            install_output=_tail(install_output),
            feedback=feedback,
        )
        if self.logger is not None:
            self.logger.emit(
                "gate",
                "frontend_gate_done",
                passed=result.passed,
                build_ok=result.build_ok,
                api_ok=result.api_ok,
                problems=len(result.api_problems),
                failure_code=failure_code,
                sandbox=self.executor.mode,
            )
        return result

    @staticmethod
    def _summary(failure_code: str | None, api_problems: list[str]) -> str:
        if failure_code is None:
            return "前端构建与接口调用覆盖均通过"
        if failure_code == "INSTALL_FAILED":
            return "前端 npm install 失败"
        if failure_code == "BUILD_FAILED":
            return "前端 npm run build 失败"
        if failure_code == "API_COVERAGE_MISMATCH":
            return f"前端接口调用覆盖存在 {len(api_problems)} 处问题"
        if failure_code == "CONTRACT_VERSION_MISMATCH":
            return "契约文件哈希与冻结版本不一致"
        if failure_code == "ARTIFACT_HASH_MISMATCH":
            return "前端产物哈希与 manifest 不一致"
        if failure_code == "ARTIFACT_VERSION_MISMATCH":
            return "前端 manifest 的 run/attempt/契约版本不一致"
        if failure_code == "MISSING_ARTIFACT":
            return "缺少前端必需产物"
        return "前端门禁未通过"

    def _run_cmd(
        self, cmd: list[str], cwd: Path, timeout: float, *, network: bool
    ) -> tuple[bool, str]:
        try:
            result = self.executor.run(
                cmd, cwd, timeout=timeout, network=network, kind="node"
            )
        except SandboxError as exc:
            return False, str(exc)
        return result.returncode == 0, result.output
