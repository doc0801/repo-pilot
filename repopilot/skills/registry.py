"""Skills Registry：声明式注册、参数校验、权限分级与审批。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError


class SkillLevel(IntEnum):
    READ = 0    # 只读：列目录、读文件、代码搜索
    WRITE = 1   # 写入：写文件、删除文件（限工作区）
    EXEC = 2    # 执行：pytest、npm build、ruff
    DANGER = 3  # 危险：任意 shell、docker、git push


class SkillError(Exception):
    """Skill 调用失败（未知名称、参数非法、权限不足、越界访问等）。"""


@dataclass
class Skill:
    name: str
    description: str
    args_schema: type[BaseModel]
    level: SkillLevel
    handler: Callable[[Any], Any]
    timeout: float | None = None


class SkillRegistry:
    def __init__(
        self,
        workspace: Path,
        *,
        max_level: SkillLevel = SkillLevel.WRITE,
        approver: Callable[[Skill, BaseModel], bool] | None = None,
        write_prefixes: tuple[str, ...] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.max_level = max_level
        self.approver = approver
        self.write_prefixes = tuple(write_prefixes) if write_prefixes else None
        self._skills: dict[str, Skill] = {}

    def ensure_write_allowed(self, target: Path) -> None:
        """写入边界：只允许写入指定的一级目录（如 frontend/ 或 backend/）。"""
        if not self.write_prefixes:
            return
        resolved = Path(target).resolve()
        try:
            relative = resolved.relative_to(self.workspace)
        except ValueError as exc:
            raise SkillError(f"路径越界，拒绝访问工作区外的路径: {target}") from exc
        first = relative.parts[0] if relative.parts else ""
        if first not in self.write_prefixes:
            raise SkillError(
                f"写入路径不在允许目录 {list(self.write_prefixes)} 内: {relative.as_posix()}"
            )

    def register(self, skill: Skill) -> None:
        if skill.name in self._skills:
            raise SkillError(f"Skill 重复注册: {skill.name}")
        self._skills[skill.name] = skill

    def list(self) -> list[Skill]:
        return list(self._skills.values())

    def spec(self) -> list[dict[str, Any]]:
        """供 Agent 查看的 Skill 清单。"""
        return [
            {
                "name": s.name,
                "description": s.description,
                "level": s.level.name,
                "args_schema": s.args_schema.model_json_schema(),
            }
            for s in self._skills.values()
        ]

    def invoke(self, name: str, /, **arguments: Any) -> Any:
        skill = self._skills.get(name)
        if skill is None:
            raise SkillError(f"未知 Skill: {name}")
        try:
            args = skill.args_schema(**arguments)
        except ValidationError as exc:
            raise SkillError(f"Skill {name} 参数校验失败: {exc}") from exc
        if skill.level > self.max_level:
            approved = self.approver is not None and self.approver(skill, args)
            if not approved:
                raise SkillError(
                    f"Skill {name} 需要 {skill.level.name} 权限，当前上限为 "
                    f"{self.max_level.name}，已拒绝"
                )
        return skill.handler(args)
