"""沙箱执行器：在宿主机 subprocess 或 Docker 容器中执行生成代码与检查命令。"""

from repopilot.sandbox.executor import (
    BaseExecutor,
    DockerExecutor,
    ExecResult,
    SandboxError,
    SubprocessExecutor,
    build_executor,
)

__all__ = [
    "BaseExecutor",
    "DockerExecutor",
    "ExecResult",
    "SandboxError",
    "SubprocessExecutor",
    "build_executor",
]
