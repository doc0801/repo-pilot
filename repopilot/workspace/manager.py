"""工作区管理：每次 run 独立目录并初始化为 git 仓库。"""

from __future__ import annotations

import re
import time
from pathlib import Path

from git import Repo

WORKSPACE_GITIGNORE = """\
# 运行产物与依赖，不纳入工作区 git
frontend/node_modules/
frontend/dist/
**/__pycache__/
*.pyc
.pytest_cache/
*.db
*.sqlite3
"""


def _slugify(text: str, limit: int = 24) -> str:
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text).strip("-")
    return slug[:limit] or "run"


def create_run_workspace(root: Path, requirement: str) -> Path:
    """创建 workspaces/<run-id>/ 并初始化为 git 仓库，返回工作区路径。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slugify(requirement)}"
    workspace = root / run_id
    suffix = 1
    while workspace.exists():
        workspace = root / f"{run_id}-{suffix}"
        suffix += 1
    workspace.mkdir(parents=True)
    (workspace / ".gitignore").write_text(WORKSPACE_GITIGNORE, encoding="utf-8")
    Repo.init(workspace)
    return workspace
