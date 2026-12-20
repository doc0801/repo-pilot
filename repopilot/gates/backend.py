"""后端门禁：按 ProjectConfig 分发到 FastAPI 或 Spring Boot 实现。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from repopilot.events.logger import EventLogger
from repopilot.project_config import coerce_project_config, load_project_config
from repopilot.sandbox import BaseExecutor
from repopilot.schemas.protocol import GateFeedback


@dataclass
class GateResult:
    passed: bool
    pytest_ok: bool
    contract_ok: bool
    contract_problems: list[str] = field(default_factory=list)
    pytest_output: str = ""
    openapi_error: str | None = None
    feedback: GateFeedback | None = None
    stack: str = "fastapi"


class BackendGate:
    """后端门禁 facade：保持原有构造/调用签名，按技术栈选择具体实现。"""

    def __init__(
        self,
        workspace: Path,
        *,
        logger: EventLogger | None = None,
        executor: BaseExecutor | None = None,
        project_config=None,
        export_timeout: float = 60.0,
        pytest_timeout: float = 180.0,
        maven_test_timeout: float = 600.0,
        maven_package_timeout: float = 300.0,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        config = (
            coerce_project_config(project_config)
            if project_config is not None
            else load_project_config(self.workspace)
        )
        self.stack = config.backend.stack
        if self.stack == "springboot":
            from repopilot.gates.backend_springboot import SpringBootBackendGate

            self._impl = SpringBootBackendGate(
                self.workspace,
                logger=logger,
                executor=executor,
                project_config=config,
                test_timeout=maven_test_timeout,
                package_timeout=maven_package_timeout,
            )
        else:
            from repopilot.gates.backend_fastapi import FastApiBackendGate

            self._impl = FastApiBackendGate(
                self.workspace,
                logger=logger,
                executor=executor,
                export_timeout=export_timeout,
                pytest_timeout=pytest_timeout,
            )

    def run(
        self,
        *,
        attempt: int = 0,
        expected_contract_hash: str | None = None,
        manifest_path: str | None = None,
    ) -> GateResult:
        return self._impl.run(
            attempt=attempt,
            expected_contract_hash=expected_contract_hash,
            manifest_path=manifest_path,
        )
