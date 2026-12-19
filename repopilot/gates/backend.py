"""后端门禁：导出实现 OpenAPI 做契约 diff，并运行 pytest。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from repopilot.events.logger import EventLogger
from repopilot.gates.contract import diff_openapi
from repopilot.sandbox import BaseExecutor, SandboxError, SubprocessExecutor


def _tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[-limit:]


@dataclass
class GateResult:
    passed: bool
    pytest_ok: bool
    contract_ok: bool
    contract_problems: list[str] = field(default_factory=list)
    pytest_output: str = ""
    openapi_error: str | None = None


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

    def run(self) -> GateResult:
        backend_dir = self.workspace / "backend"
        contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
        contract_problems: list[str] = []
        openapi_error: str | None = None

        if not (backend_dir / "app" / "main.py").is_file():
            openapi_error = "缺少 backend/app/main.py"
            contract_problems = [openapi_error]
        else:
            try:
                actual = self._export_openapi(backend_dir)
            except Exception as exc:  # noqa: BLE001
                openapi_error = str(exc)
                contract_problems = [f"导出 OpenAPI 失败: {exc}"]
            else:
                contract_problems = diff_openapi(contract, actual)

        if backend_dir.is_dir():
            pytest_ok, pytest_output = self._run_pytest(backend_dir)
        else:
            pytest_ok, pytest_output = False, "缺少 backend 目录"

        result = GateResult(
            passed=not contract_problems and pytest_ok,
            pytest_ok=pytest_ok,
            contract_ok=not contract_problems,
            contract_problems=contract_problems,
            pytest_output=_tail(pytest_output),
            openapi_error=openapi_error,
        )
        if self.logger is not None:
            self.logger.emit(
                "gate",
                "backend_gate_done",
                passed=result.passed,
                pytest_ok=result.pytest_ok,
                contract_ok=result.contract_ok,
                problems=len(result.contract_problems),
                sandbox=self.executor.mode,
            )
        return result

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
