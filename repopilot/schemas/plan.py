"""Manager 节点输出：结构化开发计划。"""

from pydantic import BaseModel, Field


class ModuleSpec(BaseModel):
    name: str = Field(description="模块名称，如“学生管理”")
    description: str = Field(description="模块职责，一句话说明")
    entities: list[str] = Field(default_factory=list, description="涉及的数据实体")
    operations: list[str] = Field(
        default_factory=list, description="支持的操作，如增删改查、分页筛选"
    )


class RequirementSpec(BaseModel):
    summary: str = Field(description="需求一句话概述")
    target_users: list[str] = Field(default_factory=list, description="目标用户")
    core_modules: list[str] = Field(default_factory=list, description="核心模块名称")
    acceptance_criteria: list[str] = Field(default_factory=list, description="可验证的验收条件")
    non_goals: list[str] = Field(default_factory=list, description="明确不做的内容")


class DevPlan(BaseModel):
    requirement: RequirementSpec
    modules: list[ModuleSpec]
    auth_required: bool = Field(default=True, description="是否需要登录与鉴权")
