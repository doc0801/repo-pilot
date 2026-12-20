"""Project Context Loader：加载已有项目的记忆与产物摘要，供 Revision 使用。"""

from __future__ import annotations

from pathlib import Path

from repopilot.project_config import load_project_config
from repopilot.revision.workspace import read_json, read_revisions
from repopilot.schemas.revision import RevisionPlan
from repopilot.workspace.manager import read_run_meta
from repopilot.workspace.manifest import sha256_file

SOURCE_ROOTS = ("frontend", "backend", "contract")
IGNORED_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".venv",
}
IGNORED_SUFFIXES = (".pyc", ".pyo", ".db", ".sqlite3")
MAX_FILES = 400


def list_project_files(workspace: Path) -> list[str]:
    """列出项目内可修改/可阅读的源码与契约文件（相对路径 posix）。"""
    workspace = Path(workspace)
    files: list[str] = []
    for root_name in SOURCE_ROOTS:
        base = workspace / root_name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(workspace)
            if any(part in IGNORED_DIRS for part in rel.parts):
                continue
            if path.suffix in IGNORED_SUFFIXES:
                continue
            files.append(rel.as_posix())
            if len(files) >= MAX_FILES:
                return files
    return files


def load_project_context(workspace: Path) -> dict:
    """加载原项目的运行记忆、项目记忆、契约记忆、产物记忆与修订记忆。"""
    workspace = Path(workspace)
    meta = read_run_meta(workspace)
    plan = read_json(workspace / "plan.json", {}) or {}
    architecture = read_json(workspace / "contract" / "architecture.json", {}) or {}
    contract = read_json(workspace / "contract" / "openapi.json", {}) or {}
    contract_meta = read_json(workspace / "contract" / "meta.json", {}) or {}
    gate_result = read_json(workspace / "gate_result.json", {}) or {}
    revisions = read_revisions(workspace)
    contract_path = workspace / "contract" / "openapi.json"
    contract_hash = sha256_file(contract_path) if contract_path.is_file() else ""
    project_config = load_project_config(workspace)
    return {
        "run_id": workspace.name,
        "requirement": meta.get("requirement", ""),
        "workspace": str(workspace),
        "project_config": project_config.model_dump(),
        "plan": plan,
        "architecture": architecture,
        "contract": contract,
        "contract_version": contract_meta.get("version", ""),
        "contract_hash": contract_hash,
        "gate_result": gate_result,
        "current_revision": revisions.get("current_revision", "initial"),
        "revisions": revisions.get("revisions", []),
        "files": list_project_files(workspace),
    }


def validate_revision_project(workspace: Path) -> list[str]:
    """检查项目是否满足发起修订的前提（已完成且门禁全绿）。"""
    workspace = Path(workspace)
    problems: list[str] = []
    if not workspace.is_dir():
        return [f"工作区不存在: {workspace}"]
    meta = read_run_meta(workspace)
    if not meta:
        problems.append("缺少 run_meta.json")
    for relative in ("plan.json", "contract/openapi.json", "contract/architecture.json"):
        if not (workspace / relative).is_file():
            problems.append(f"缺少 {relative}")
    gate_result = read_json(workspace / "gate_result.json")
    if not isinstance(gate_result, dict):
        problems.append("缺少 gate_result.json")
    else:
        if gate_result.get("status") != "done" or not gate_result.get("passed"):
            problems.append(
                f"项目尚未成功交付（status={gate_result.get('status')}），不能发起修订"
            )
    return problems


def normalize_revision_plan(plan: RevisionPlan, project_context: dict) -> tuple[RevisionPlan, list[str]]:
    """用项目事实校正 Manager 的 RevisionPlan，避免纯文本关键词误判。"""
    notes: list[str] = []
    files = set(project_context.get("files", []))
    existing = [path for path in plan.affected_files if path in files]
    dropped = [path for path in plan.affected_files if path not in files]
    if dropped:
        notes.append("忽略不存在的 affected_files: " + ", ".join(dropped[:10]))
    plan.affected_files = existing

    scope = plan.scope
    if plan.contract_change or plan.database_change:
        if scope != "architect":
            notes.append(
                f"contract_change/database_change 为真，scope 由 {scope} 升级为 architect"
            )
        scope = "architect"
    elif any(path.startswith("contract/") for path in plan.affected_files):
        if scope != "architect":
            notes.append("affected_files 包含 contract/，scope 升级为 architect")
        scope = "architect"
    elif (plan.risk_level == "high" or plan.confidence < 0.6) and scope != "architect":
        notes.append(f"高风险或低置信度（confidence={plan.confidence}），scope 升级为 architect")
        scope = "architect"

    plan.scope = scope
    derived_agents = {
        "frontend": ["frontend"],
        "backend": ["backend"],
        "both": ["frontend", "backend"],
        "architect": ["architect", "frontend", "backend"],
    }[scope]
    if not plan.required_agents or set(plan.required_agents) != set(derived_agents):
        plan.required_agents = derived_agents
    if not plan.change_summary:
        plan.change_summary = plan.user_request[:80]
    return plan, notes
