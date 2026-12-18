"""工作区 git 操作：阶段提交，供 Diff、回溯与审计。"""

from __future__ import annotations

from pathlib import Path

from git import Actor, Repo

AUTHOR = Actor("RepoPilot", "repopilot@local")


def commit_all(workspace: Path, message: str) -> str | None:
    """把工作区全部变更提交为一个 commit，返回短 hash；无变更时返回 None。"""
    repo = Repo(Path(workspace))
    repo.git.add(A=True)
    if not repo.is_dirty(untracked_files=True):
        return None
    commit = repo.index.commit(message, author=AUTHOR, committer=AUTHOR)
    return commit.hexsha[:7]
