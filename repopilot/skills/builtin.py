"""内置基础 Skills：文件读写、目录列举与代码搜索，全部限定在工作区内。"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from repopilot.skills.registry import Skill, SkillError, SkillLevel, SkillRegistry

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "dist", "target", ".pytest_cache"}
MAX_READ_CHARS = 12000
MAX_WRITE_CHARS = 200000
MAX_WRITE_BATCH_FILES = 8
MAX_WRITE_BATCH_CHARS = 120000


class ReadFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    start_line: int | None = Field(default=None, ge=1, description="起始行号（从 1 开始，含）")
    end_line: int | None = Field(default=None, ge=1, description="结束行号（含）")


class ListDirArgs(BaseModel):
    path: str = Field(default=".", description="相对工作区根目录的目录路径")


class SearchCodeArgs(BaseModel):
    query: str = Field(description="正则表达式")
    glob: str = Field(default="*", description="文件名通配符，如 *.py")
    max_results: int = Field(default=50, ge=1, le=500)


class WriteFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    content: str = Field(description="完整文件内容")


class WriteFileItem(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    content: str = Field(description="完整文件内容")


class WriteFilesArgs(BaseModel):
    files: list[WriteFileItem] = Field(
        description=f"要批量写入的文件列表（1-{MAX_WRITE_BATCH_FILES} 个，单批总字符不超过 {MAX_WRITE_BATCH_CHARS}）",
        min_length=1,
        max_length=MAX_WRITE_BATCH_FILES,
    )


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
        text = target.read_text(encoding="utf-8")
        if args.start_line is None and args.end_line is None and len(text) <= MAX_READ_CHARS:
            return text

        lines = text.splitlines(keepends=True)
        start = args.start_line or 1
        end = args.end_line or len(lines)
        if end < start:
            raise SkillError(f"非法行范围: start_line={start}, end_line={end}")
        selected = "".join(lines[start - 1 : end])
        if len(selected) > MAX_READ_CHARS:
            selected = (
                selected[:MAX_READ_CHARS]
                + f"\n...[内容已截断，共 {len(selected)} 字符；请用 start_line/end_line 分段读取]"
            )
        return selected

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


def _write_file(workspace: Path, registry: SkillRegistry):
    def handler(args: WriteFileArgs) -> str:
        if len(args.content) > MAX_WRITE_CHARS:
            raise SkillError(
                f"写入内容超过上限 {MAX_WRITE_CHARS} 字符（实际 {len(args.content)} 字符）"
            )
        target = _resolve(workspace, args.path)
        if target.is_dir():
            raise SkillError(f"目标是目录，无法写入: {args.path}")
        registry.ensure_write_allowed(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.content, encoding="utf-8")
        return f"已写入 {args.path}（{len(args.content)} 字符）"

    return handler


def _write_files(workspace: Path, registry: SkillRegistry):
    def handler(args: WriteFilesArgs) -> str:
        if not args.files:
            raise SkillError("批量写入至少需要 1 个文件")
        if len(args.files) > MAX_WRITE_BATCH_FILES:
            raise SkillError(f"单批最多写入 {MAX_WRITE_BATCH_FILES} 个文件")
        total_chars = sum(len(item.content) for item in args.files)
        if total_chars > MAX_WRITE_BATCH_CHARS:
            raise SkillError(
                f"单批写入总字符超过上限 {MAX_WRITE_BATCH_CHARS}（实际 {total_chars} 字符）"
            )

        # 先完成全部校验，任一文件非法则整批不写入
        prepared: list[tuple[WriteFileItem, Path]] = []
        seen: set[str] = set()
        for item in args.files:
            if len(item.content) > MAX_WRITE_CHARS:
                raise SkillError(
                    f"写入内容超过上限 {MAX_WRITE_CHARS} 字符（{item.path} 实际 {len(item.content)} 字符）"
                )
            target = _resolve(workspace, item.path)
            if target.is_dir():
                raise SkillError(f"目标是目录，无法写入: {item.path}")
            registry.ensure_write_allowed(target)
            key = os.path.normcase(str(target))
            if key in seen:
                raise SkillError(f"同一批次中存在重复路径: {item.path}")
            seen.add(key)
            prepared.append((item, target))

        written: list[str] = []
        for item, target in prepared:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(item.content, encoding="utf-8")
            except OSError as exc:
                done = "、".join(written) if written else "无"
                raise SkillError(
                    f"批量写入中断：已写入 {done}；失败 {item.path}: {exc}"
                ) from exc
            written.append(f"{item.path}（{len(item.content)} 字符）")
        return f"已批量写入 {len(written)} 个文件：" + "、".join(written)

    return handler


def build_default_registry(
    workspace: Path,
    *,
    max_level: SkillLevel = SkillLevel.WRITE,
    approver=None,
    write_prefixes: tuple[str, ...] | None = None,
) -> SkillRegistry:
    workspace = Path(workspace).resolve()
    registry = SkillRegistry(
        workspace,
        max_level=max_level,
        approver=approver,
        write_prefixes=write_prefixes,
    )
    registry.register(
        Skill(
            name="read_file",
            description="读取工作区内的文本文件，支持 start_line/end_line 分段读取",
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
            description="向工作区内写入单个文本文件（自动创建父目录）",
            args_schema=WriteFileArgs,
            level=SkillLevel.WRITE,
            handler=_write_file(workspace, registry),
        )
    )
    registry.register(
        Skill(
            name="write_files",
            description="批量向工作区写入多个文本文件（先校验全部路径与权限，适合成组创建新文件）",
            args_schema=WriteFilesArgs,
            level=SkillLevel.WRITE,
            handler=_write_files(workspace, registry),
        )
    )
    return registry
