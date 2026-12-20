"""Revision 隔离工作区、版本记录与合并回写。"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from git import Actor, Repo

from repopilot.schemas.revision import RevisionPlan, RevisionRecord
from repopilot.workspace.git import commit_all
from repopilot.workspace.manager import WORKSPACE_GITIGNORE
from repopilot.workspace.manifest import build_manifest

AUTHOR = Actor("RepoPilot", "repopilot@local")
COPY_DIRS = ("contract", "manifests", "frontend", "backend")
COPY_FILES = ("run_meta.json", "plan.json", "project_config.json")
IGNORE_NAMES = {
    ".git",
    "node_modules",
    "dist",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".venv",
}
IGNORE_SUFFIXES = (".pyc", ".pyo", ".db", ".sqlite3")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json_atomic(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_revisions(workspace: Path) -> dict:
    """读取原项目的 revisions.json；不存在时返回 initial 版本。"""
    workspace = Path(workspace)
    data = read_json(workspace / "revisions.json")
    if isinstance(data, dict) and isinstance(data.get("revisions"), list):
        data.setdefault("run_id", workspace.name)
        data.setdefault("current_revision", "initial")
        return data
    return {"run_id": workspace.name, "current_revision": "initial", "revisions": []}


def write_revisions(workspace: Path, data: dict) -> None:
    write_json_atomic(Path(workspace) / "revisions.json", data)


def next_revision_id(workspace: Path, workspace_root: Path | None = None) -> str:
    """分配下一个 revision_id（同时避开已存在但未合并的修订目录）。"""
    workspace = Path(workspace)
    root = Path(workspace_root) if workspace_root is not None else workspace.parent
    data = read_revisions(workspace)
    max_index = 0
    for record in data.get("revisions", []):
        match = re.fullmatch(r"rev(\d+)", str(record.get("revision_id", "")))
        if match:
            max_index = max(max_index, int(match.group(1)))
    prefix = f"{workspace.name}--rev"
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and child.name.startswith(prefix):
                suffix = child.name[len(prefix) :]
                if suffix.isdigit():
                    max_index = max(max_index, int(suffix))
    return f"rev{max_index + 1}"


def _ignore(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in IGNORE_NAMES or name.endswith(IGNORE_SUFFIXES):
            ignored.add(name)
    return ignored


def _copy_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, ignore=_ignore, dirs_exist_ok=True)


def _contract_version(workspace: Path) -> str:
    meta = read_json(workspace / "contract" / "meta.json", {}) or {}
    return str(meta.get("version") or "")


def create_revision_workspace(
    workspace_root: Path,
    canonical_workspace: Path,
    revision_id: str,
    *,
    base_revision: str = "initial",
) -> Path:
    """复制原项目到独立修订工作区，初始化 git baseline 并重建 baseline manifest。"""
    workspace_root = Path(workspace_root)
    canonical_workspace = Path(canonical_workspace)
    revision_workspace = workspace_root / f"{canonical_workspace.name}--{revision_id}"
    if revision_workspace.exists():
        raise FileExistsError(f"修订工作区已存在: {revision_workspace}")
    revision_workspace.mkdir(parents=True)

    for filename in COPY_FILES:
        source = canonical_workspace / filename
        if source.is_file():
            shutil.copy2(source, revision_workspace / filename)
    for dirname in COPY_DIRS:
        source = canonical_workspace / dirname
        if source.is_dir():
            _copy_tree(source, revision_workspace / dirname)

    (revision_workspace / ".gitignore").write_text(WORKSPACE_GITIGNORE, encoding="utf-8")
    meta = {
        "project_run_id": canonical_workspace.name,
        "revision_id": revision_id,
        "base_revision": base_revision,
        "created_at": _now_iso(),
    }
    write_json_atomic(revision_workspace / "revision_meta.json", meta)

    # 未修改的一侧使用 attempt=0 的 baseline manifest，使双门禁回归可以正常校验
    contract_version = _contract_version(revision_workspace)
    for side in ("frontend", "backend"):
        if (revision_workspace / side).is_dir():
            build_manifest(
                revision_workspace,
                side,
                side,
                run_id=revision_workspace.name,
                attempt=0,
                contract_version=contract_version,
            )

    repo = Repo.init(revision_workspace)
    repo.git.add(A=True)
    if repo.is_dirty(untracked_files=True):
        repo.index.commit(
            f"baseline from {canonical_workspace.name} ({base_revision})",
            author=AUTHOR,
            committer=AUTHOR,
        )
    return revision_workspace


def baseline_commit(workspace: Path) -> str:
    repo = Repo(Path(workspace))
    commits = list(repo.iter_commits())
    return commits[-1].hexsha if commits else ""


def commit_revision_snapshot(workspace: Path, message: str) -> str | None:
    return commit_all(workspace, message)


def compute_revision_diff(workspace: Path, base_sha: str) -> tuple[str, str]:
    """返回相对 baseline 的 (diff --stat, 完整 patch)。"""
    repo = Repo(Path(workspace))
    if not base_sha:
        return "", ""
    try:
        stat = repo.git.diff(base_sha, "--stat")
        patch = repo.git.diff(base_sha)
    except Exception:  # noqa: BLE001
        return "", ""
    return stat, patch


def _sync_dir(src: Path, dst: Path, *, preserve: set[str] | None = None) -> None:
    if not src.is_dir():
        return
    preserve = preserve or set()
    dst.mkdir(parents=True, exist_ok=True)
    for child in list(dst.iterdir()):
        if child.name in preserve:
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in src.iterdir():
        if child.name in IGNORE_NAMES or child.name.endswith(IGNORE_SUFFIXES):
            continue
        target = dst / child.name
        if child.is_dir():
            shutil.copytree(child, target, ignore=_ignore, dirs_exist_ok=True)
        else:
            shutil.copy2(child, target)


def accept_revision(
    canonical_workspace: Path,
    revision_workspace: Path,
    revision_id: str,
    record: RevisionRecord,
    plan: RevisionPlan,
    gate_payload: dict,
    *,
    diff_stat: str = "",
) -> RevisionRecord:
    """把修订工作区合并回原项目并写入修订记录；失败/版本冲突时抛错。"""
    canonical_workspace = Path(canonical_workspace)
    revision_workspace = Path(revision_workspace)
    data = read_revisions(canonical_workspace)
    if record.base_revision != data.get("current_revision", "initial"):
        raise ValueError(
            f"base_revision 冲突: 修订基于 {record.base_revision}，"
            f"当前版本为 {data.get('current_revision')}"
        )

    # 只同步生成产物，保留原工作区 node_modules / dist 等本地产物
    _sync_dir(
        revision_workspace / "contract",
        canonical_workspace / "contract",
    )
    _sync_dir(
        revision_workspace / "manifests",
        canonical_workspace / "manifests",
    )
    _sync_dir(
        revision_workspace / "frontend",
        canonical_workspace / "frontend",
        preserve={"node_modules", "dist"},
    )
    _sync_dir(
        revision_workspace / "backend",
        canonical_workspace / "backend",
        preserve={"__pycache__", "target"},
    )

    revisions_dir = canonical_workspace / "revisions" / revision_id
    revisions_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(revisions_dir / "revision_plan.json", plan.model_dump())
    write_json_atomic(revisions_dir / "gate_result.json", gate_payload)
    for filename in ("diff.patch", "revision_record.json"):
        source = revision_workspace / filename
        if source.is_file():
            shutil.copy2(source, revisions_dir / filename)
    write_json_atomic(revisions_dir / "revision_record.json", record.model_dump())

    record.status = "accepted"
    record.finished_at = _now_iso()
    record.diff_stat = diff_stat
    updated = [r for r in data.get("revisions", []) if r.get("revision_id") != revision_id]
    updated.append(record.model_dump())
    data["revisions"] = updated
    data["current_revision"] = revision_id
    write_revisions(canonical_workspace, data)
    write_json_atomic(canonical_workspace / "gate_result.json", gate_payload)

    message = f"revision {revision_id}: {plan.change_summary or plan.user_request}"
    sha = commit_all(canonical_workspace, message)
    record.git_commit = sha
    write_json_atomic(revisions_dir / "revision_record.json", record.model_dump())
    data["revisions"] = [
        record.model_dump() if r.get("revision_id") == revision_id else r
        for r in data.get("revisions", [])
    ]
    write_revisions(canonical_workspace, data)
    commit_all(canonical_workspace, f"chore: record revision {revision_id}")
    return record


def write_revision_record(workspace: Path, record: RevisionRecord) -> None:
    write_json_atomic(Path(workspace) / "revision_record.json", record.model_dump())
