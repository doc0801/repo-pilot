"""Checkpointer：把每次 run 的 State 持久化到 SQLite，支持中断、恢复与一致性校验。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from repopilot.workspace.manager import read_run_meta
from repopilot.workspace.manifest import sha256_file, verify_manifest

# 显式允许 State 中的门禁结果 dataclass 参与反序列化
SERDE = JsonPlusSerializer(
    allowed_msgpack_modules=[
        ("repopilot.gates.frontend", "FrontendGateResult"),
        ("repopilot.gates.backend", "GateResult"),
    ]
)


def resolve_sqlite_path(db_url: str) -> Path:
    """把 sqlite:/// 形式的 URL 解析为本地文件路径。"""
    if db_url.startswith("sqlite:///"):
        return Path(db_url[len("sqlite:///") :])
    return Path(db_url)


def create_checkpointer(db_url: str) -> SqliteSaver:
    path = resolve_sqlite_path(db_url)
    if path.parent and str(path.parent) not in {"", "."}:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    saver = SqliteSaver(conn, serde=SERDE)
    saver.setup()
    return saver


def validate_resume(workspace: Path, state: dict) -> list[str]:
    """恢复前校验 checkpoint 中的 State 与工作区产物是否一致。"""
    workspace = Path(workspace)
    problems: list[str] = []

    meta = read_run_meta(workspace)
    expected_run_id = state.get("run_id")
    if not meta:
        problems.append("缺少 run_meta.json")
    else:
        if expected_run_id and meta.get("run_id") != expected_run_id:
            problems.append(
                f"run_id 不一致: checkpoint={expected_run_id}, run_meta={meta.get('run_id')}"
            )
        if meta.get("run_id") != workspace.name:
            problems.append(
                f"run_id 与工作区目录不一致: {meta.get('run_id')} vs {workspace.name}"
            )

    contract_hash = state.get("contract_hash")
    if contract_hash:
        contract_path = workspace / "contract" / "openapi.json"
        if not contract_path.is_file():
            problems.append("缺少 contract/openapi.json")
        else:
            actual = sha256_file(contract_path)
            if actual != contract_hash:
                problems.append("contract/openapi.json 哈希与 checkpoint 记录不一致")

    for key, label in (("frontend_manifest", "frontend"), ("backend_manifest", "backend")):
        manifest_ref = state.get(key)
        if manifest_ref:
            for problem in verify_manifest(workspace, manifest_ref):
                problems.append(f"{label}: {problem}")

    return problems
