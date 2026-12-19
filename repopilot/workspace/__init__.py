"""工作区管理：每次 run 独立目录并初始化为 git 仓库。"""

from repopilot.workspace.git import commit_all
from repopilot.workspace.manager import create_run_workspace, read_run_meta
from repopilot.workspace.manifest import (
    build_manifest,
    load_manifest,
    sha256_file,
    verify_manifest,
)

__all__ = [
    "build_manifest",
    "commit_all",
    "create_run_workspace",
    "load_manifest",
    "read_run_meta",
    "sha256_file",
    "verify_manifest",
]
