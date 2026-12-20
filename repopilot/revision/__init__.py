"""Revision（增量修订）模式：项目上下文、隔离工作区与版本合并。"""

from repopilot.revision.context import (
    list_project_files,
    load_project_context,
    normalize_revision_plan,
    validate_revision_project,
)
from repopilot.revision.workspace import (
    accept_revision,
    baseline_commit,
    commit_revision_snapshot,
    compute_revision_diff,
    create_revision_workspace,
    next_revision_id,
    read_revisions,
    write_revision_record,
    write_revisions,
)

__all__ = [
    "accept_revision",
    "baseline_commit",
    "commit_revision_snapshot",
    "compute_revision_diff",
    "create_revision_workspace",
    "list_project_files",
    "load_project_context",
    "next_revision_id",
    "normalize_revision_plan",
    "read_revisions",
    "validate_revision_project",
    "write_revision_record",
    "write_revisions",
]
