"""确定性门禁：契约编译与 diff、前后端门禁。"""

from repopilot.gates.backend import BackendGate, GateResult
from repopilot.gates.contract import (
    compile_openapi,
    diff_openapi,
    normalize_openapi,
    validate_architecture,
)
from repopilot.gates.frontend import FrontendGate, FrontendGateResult, check_api_coverage

__all__ = [
    "BackendGate",
    "FrontendGate",
    "FrontendGateResult",
    "GateResult",
    "check_api_coverage",
    "compile_openapi",
    "diff_openapi",
    "normalize_openapi",
    "validate_architecture",
]
