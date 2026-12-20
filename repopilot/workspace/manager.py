"""工作区管理：每次 run 独立目录并初始化为 git 仓库。"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from git import Repo

WORKSPACE_GITIGNORE = """\
# 运行产物与依赖，不纳入工作区 git
frontend/node_modules/
frontend/dist/
backend/target/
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
    while True:
        run_id = (
            f"{time.strftime('%Y%m%d-%H%M%S')}-{_slugify(requirement)}-{uuid.uuid4().hex[:6]}"
        )
        workspace = root / run_id
        if not workspace.exists():
            break
    workspace.mkdir(parents=True)
    meta = {
        "run_id": run_id,
        "requirement": requirement,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    (workspace / "run_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (workspace / ".gitignore").write_text(WORKSPACE_GITIGNORE, encoding="utf-8")
    Repo.init(workspace)
    return workspace


def read_run_meta(workspace: Path) -> dict:
    """读取工作区的 run_meta.json；不存在时返回空 dict。"""
    path = Path(workspace) / "run_meta.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}
