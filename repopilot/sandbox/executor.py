"""沙箱执行器：subprocess 与 docker 两种模式，统一返回码与输出。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

PY_IMAGE = "repopilot-sandbox-py:latest"
NODE_IMAGE = "node:20-alpine"
PY_DOCKERFILE_TEMPLATE = (
    "FROM {base}\n"
    "RUN pip install --no-cache-dir fastapi pydantic sqlalchemy pytest httpx uvicorn\n"
)


class SandboxError(RuntimeError):
    """沙箱基础设施不可用或镜像准备失败。"""


@dataclass
class ExecResult:
    returncode: int
    output: str
    timed_out: bool = False


class BaseExecutor:
    mode: str = "base"

    def run(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        timeout: float,
        network: bool = True,
        kind: str = "python",
    ) -> ExecResult:
        raise NotImplementedError


class SubprocessExecutor(BaseExecutor):
    """直接在当前进程环境执行（开发与无 Docker 时使用）。"""

    mode = "subprocess"

    @staticmethod
    def _build_env(cwd: Path) -> dict[str, str]:
        """构造子进程环境：移除所有 REPOPILOT_* 变量，避免模型密钥等泄露给生成代码。"""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("REPOPILOT_")
        }
        env["PYTHONPATH"] = str(cwd) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUTF8"] = "1"
        return env

    def run(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        timeout: float,
        network: bool = True,
        kind: str = "python",
    ) -> ExecResult:
        argv = list(cmd)
        if argv and argv[0] == "python":
            argv[0] = sys.executable
        elif argv and argv[0] == "npm":
            npm = shutil.which("npm")
            if npm is None:
                return ExecResult(127, "未找到 npm，请先安装 Node.js")
            argv[0] = npm

        env = self._build_env(cwd)
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ExecResult(124, f"命令超时（>{timeout:.0f}s）: {' '.join(cmd[:2])}", True)
        except OSError as exc:
            return ExecResult(127, f"命令执行失败: {exc}")
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return ExecResult(proc.returncode, output)


class DockerExecutor(BaseExecutor):
    """在受限 Docker 容器中执行命令，工作区挂载到 /workspace。"""

    mode = "docker"

    def __init__(
        self,
        workspace: Path,
        *,
        docker_bin: str | None = None,
        registry: str = "",
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.docker_bin = docker_bin or shutil.which("docker") or "docker"
        self.registry = registry.strip().rstrip("/")
        self._ready: set[str] = set()
        self._errors: dict[str, str] = {}

    def _base_image(self, name: str) -> str:
        if self.registry:
            return f"{self.registry}/library/{name}"
        return name

    def _node_image(self) -> str:
        return self._base_image(NODE_IMAGE)

    def _dockerfile(self) -> str:
        return PY_DOCKERFILE_TEMPLATE.format(base=self._base_image("python:3.12-slim"))

    def _docker(
        self,
        args: list[str],
        *,
        timeout: float = 120.0,
        input_text: str | None = None,
    ) -> ExecResult:
        try:
            proc = subprocess.run(
                [self.docker_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                input=input_text,
                check=False,
            )
        except FileNotFoundError:
            return ExecResult(
                127,
                "未找到 docker 命令，请安装 Docker Desktop 或将 REPOPILOT_SANDBOX_MODE 设为 subprocess",
            )
        except subprocess.TimeoutExpired:
            return ExecResult(124, f"docker 命令超时（>{timeout:.0f}s）", True)
        except OSError as exc:
            return ExecResult(127, f"docker 命令执行失败: {exc}")
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return ExecResult(proc.returncode, output)

    def _ensure_image(self, kind: str) -> str:
        if kind in self._errors:
            raise SandboxError(self._errors[kind])
        image = PY_IMAGE if kind == "python" else self._node_image()
        if kind in self._ready:
            return image
        inspect = self._docker(["image", "inspect", image], timeout=30)
        if inspect.returncode != 0:
            if kind == "python":
                build = self._docker(
                    ["build", "-t", PY_IMAGE, "-"], timeout=600, input_text=self._dockerfile()
                )
                if build.returncode != 0:
                    error = f"构建沙箱镜像失败: {build.output[-1000:]}"
                    self._errors[kind] = error
                    raise SandboxError(error)
            else:
                pull = self._docker(["pull", image], timeout=600)
                if pull.returncode != 0:
                    error = f"拉取镜像 {image} 失败: {pull.output[-1000:]}"
                    self._errors[kind] = error
                    raise SandboxError(error)
        self._ready.add(kind)
        return image

    def _build_command(
        self, cmd: list[str], cwd: Path, *, network: bool, kind: str
    ) -> list[str]:
        image = PY_IMAGE if kind == "python" else self._node_image()
        cwd = Path(cwd).resolve()
        try:
            rel = cwd.relative_to(self.workspace).as_posix()
        except ValueError as exc:
            raise SandboxError(f"工作目录不在工作区内: {cwd}") from exc
        workdir = "/workspace" if rel == "." else f"/workspace/{rel}"
        args = [
            "run",
            "--rm",
            "--cpus",
            "2",
            "--memory",
            "1g" if kind == "python" else "2g",
            "--pids-limit",
            "256",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "-v",
            f"{self.workspace}:/workspace",
            "-w",
            workdir,
        ]
        if kind == "node":
            args += [
                "-v",
                "repopilot_node_modules:/workspace/frontend/node_modules",
                "-v",
                "repopilot_npm_cache:/root/.npm",
                "-e",
                "CI=true",
            ]
        else:
            args += ["-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"PYTHONPATH={workdir}"]
        if not network:
            args += ["--network", "none"]
        args += [image, *cmd]
        return args

    def run(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        timeout: float,
        network: bool = True,
        kind: str = "python",
    ) -> ExecResult:
        self._ensure_image(kind)
        args = self._build_command(cmd, cwd, network=network, kind=kind)
        name = f"repopilot-{uuid.uuid4().hex[:12]}"
        full_args = [args[0], "--name", name, *args[1:]]
        result = self._docker(full_args, timeout=timeout)
        if result.timed_out:
            self._docker(["rm", "-f", name], timeout=30)
        return result


def build_executor(mode: str, workspace: Path, *, registry: str = "") -> BaseExecutor:
    normalized = (mode or "subprocess").strip().lower()
    if normalized == "docker":
        return DockerExecutor(workspace, registry=registry)
    if normalized == "subprocess":
        return SubprocessExecutor()
    raise ValueError(f"未知的沙箱模式: {mode}（可选 docker | subprocess）")
