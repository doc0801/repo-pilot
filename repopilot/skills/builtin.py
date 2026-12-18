"""内置基础 Skills：文件读写、目录列举与代码搜索，全部限定在工作区内。"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from pydantic import BaseModel, Field

from repopilot.skills.registry import Skill, SkillError, SkillLevel, SkillRegistry

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "dist", ".pytest_cache"}


class ReadFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")


class ListDirArgs(BaseModel):
    path: str = Field(default=".", description="相对工作区根目录的目录路径")


class SearchCodeArgs(BaseModel):
    query: str = Field(description="正则表达式")
    glob: str = Field(default="*", description="文件名通配符，如 *.py")
    max_results: int = Field(default=50, ge=1, le=500)


class WriteFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    content: str = Field(description="完整文件内容")


def _resolve(workspace: Path, raw: str) -> Path:
    target = (workspace / raw).resolve()
    if not target.is_relative_to(workspace):
        raise SkillError(f"路径越界，拒绝访问工作区外的路径: {raw}")
    return target


def _read_file(workspace: Path):
    def handler(args: ReadFileArgs) -> str:
        target = _resolve(workspace, args.path)
        if not target.is_file():
            raise SkillError(f"文件不存在: {args.path}")
        return target.read_text(encoding="utf-8")

    return handler


def _list_dir(workspace: Path):
    def handler(args: ListDirArgs) -> list[str]:
        target = _resolve(workspace, args.path)
        if not target.is_dir():
            raise SkillError(f"目录不存在: {args.path}")
        entries = sorted(
            f"{p.name}/" if p.is_dir() else p.name
            for p in target.iterdir()
            if p.name not in IGNORED_DIRS
        )
        return entries

    return handler


def _search_code(workspace: Path):
    def handler(args: SearchCodeArgs) -> list[dict[str, object]]:
        try:
            pattern = re.compile(args.query)
        except re.error as exc:
            raise SkillError(f"非法正则表达式: {exc}") from exc
        hits: list[dict[str, object]] = []
        for path in workspace.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(workspace)
            if any(part in IGNORED_DIRS for part in rel.parts):
                continue
            if not fnmatch.fnmatch(path.name, args.glob):
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, line in enumerate(lines, start=1):
                if pattern.search(line):
                    hits.append({"path": rel.as_posix(), "line": lineno, "text": line.strip()})
                    if len(hits) >= args.max_results:
                        return hits
        return hits

    return handler


def _write_file(workspace: Path):
    def handler(args: WriteFileArgs) -> str:
        target = _resolve(workspace, args.path)
        if target.is_dir():
            raise SkillError(f"目标是目录，无法写入: {args.path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.content, encoding="utf-8")
        return f"已写入 {args.path}（{len(args.content)} 字符）"

    return handler


def build_default_registry(
    workspace: Path,
    *,
    max_level: SkillLevel = SkillLevel.WRITE,
    approver=None,
) -> SkillRegistry:
    workspace = Path(workspace).resolve()
    registry = SkillRegistry(workspace, max_level=max_level, approver=approver)
    registry.register(
        Skill(
            name="read_file",
            description="读取工作区内的文本文件",
            args_schema=ReadFileArgs,
            level=SkillLevel.READ,
            handler=_read_file(workspace),
        )
    )
    registry.register(
        Skill(
            name="list_dir",
            description="列出工作区内某个目录的直接子项",
            args_schema=ListDirArgs,
            level=SkillLevel.READ,
            handler=_list_dir(workspace),
        )
    )
    registry.register(
        Skill(
            name="search_code",
            description="按正则在工作区内搜索代码，可按文件名通配符过滤",
            args_schema=SearchCodeArgs,
            level=SkillLevel.READ,
            handler=_search_code(workspace),
        )
    )
    registry.register(
        Skill(
            name="write_file",
            description="向工作区内写入文本文件（自动创建父目录）",
            args_schema=WriteFileArgs,
            level=SkillLevel.WRITE,
            handler=_write_file(workspace),
        )
    )
    return registry
