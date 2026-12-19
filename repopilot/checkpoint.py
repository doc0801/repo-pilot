"""Checkpointer：把每次 run 的 State 持久化到 SQLite，支持中断与恢复。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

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
