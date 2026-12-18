"""前端门禁：npm install/build 与接口调用覆盖的静态检查。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from repopilot.events.logger import EventLogger

CALL_RE = re.compile(
    r"\.(get|post|put|delete|patch)\s*\(\s*(?:`([^`]*)`|'([^']*)'|\"([^\"]*)\")",
    re.IGNORECASE,
)
TEMPLATE_PARAM_RE = re.compile(r"\$\{[^}]+\}")
PARAM_RE = re.compile(r"\{[^}]+\}")
SOURCE_SUFFIXES = {".js", ".vue", ".ts"}


def _tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[-limit:]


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


class FrontendGate:
    def __init__(
        self,
        workspace: Path,
        *,
        logger: EventLogger | None = None,
        npm_registry: str = "",
        install_timeout: float = 300.0,
        build_timeout: float = 240.0,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.frontend_dir = self.workspace / "frontend"
        self.contract_path = self.workspace / "contract" / "openapi.json"
        self.logger = logger
        self.npm_registry = npm_registry
        self.install_timeout = install_timeout
        self.build_timeout = build_timeout

    def run(self) -> FrontendGateResult:
        contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
        build_ok = False
        install_output = ""
        build_output = ""
        api_problems: list[str] = []

        if not (self.frontend_dir / "package.json").is_file():
            build_output = "缺少 frontend/package.json"
            api_problems = [build_output]
        else:
            npm = shutil.which("npm")
            if npm is None:
                build_output = "未找到 npm，请先安装 Node.js"
                api_problems = [build_output]
            else:
                install_cmd = [npm, "install", "--no-audit", "--no-fund", "--prefer-offline"]
                if self.npm_registry:
                    install_cmd += ["--registry", self.npm_registry]
                install_ok, install_output = self._run_cmd(
                    install_cmd, self.frontend_dir, self.install_timeout
                )
                if not install_ok:
                    build_output = "npm install 失败"
                else:
                    build_ok, build_output = self._run_cmd(
                        [npm, "run", "build"], self.frontend_dir, self.build_timeout
                    )
                    if build_ok and not (self.frontend_dir / "dist" / "index.html").is_file():
                        build_ok = False
                        build_output += "\n未生成 frontend/dist/index.html"
                if (self.frontend_dir / "src").is_dir():
                    api_problems = check_api_coverage(contract, self.frontend_dir / "src")
                else:
                    api_problems = ["缺少 frontend/src 目录"]

        result = FrontendGateResult(
            passed=build_ok and not api_problems,
            build_ok=build_ok,
            api_ok=not api_problems,
            api_problems=api_problems,
            build_output=_tail(build_output),
            install_output=_tail(install_output),
        )
        if self.logger is not None:
            self.logger.emit(
                "gate",
                "frontend_gate_done",
                passed=result.passed,
                build_ok=result.build_ok,
                api_ok=result.api_ok,
                problems=len(result.api_problems),
            )
        return result

    @staticmethod
    def _run_cmd(cmd: list[str], cwd: Path, timeout: float) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, f"命令超时（>{timeout:.0f}s）: {' '.join(cmd[:2])}"
        except OSError as exc:
            return False, f"命令执行失败: {exc}"
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, output
