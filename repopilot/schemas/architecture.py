"""Architect 节点输出：数据模型、API 契约描述与前端页面清单。"""

from typing import Literal

from pydantic import BaseModel, Field

FieldType = Literal["string", "integer", "number", "boolean", "datetime", "date", "text", "array"]


class FieldSpec(BaseModel):
    name: str = Field(description="字段名，snake_case")
    type: FieldType = Field(description="字段类型")
    required: bool = Field(default=True, description="是否必填；响应字段应全部为必填")
    unique: bool = Field(default=False, description="是否唯一（数据库字段）")
    description: str = Field(default="", description="字段说明")
    items_type: str | None = Field(
        default=None,
        description="type=array 时的元素类型：基本类型名或 Schema/实体名",
    )


class EntitySpec(BaseModel):
    name: str = Field(description="实体类名，PascalCase，如 Student")
    table_name: str = Field(description="数据库表名，snake_case，如 students")
    description: str = Field(default="", description="实体说明")
    fields: list[FieldSpec] = Field(default_factory=list)


class SchemaSpec(BaseModel):
    name: str = Field(description="API schema 名，如 StudentCreate / StudentOut / StudentListResponse")
    fields: list[FieldSpec] = Field(default_factory=list)


class QueryParamSpec(BaseModel):
    name: str = Field(description="查询参数名")
    type: Literal["string", "integer", "boolean"] = Field(description="查询参数类型")
    required: bool = Field(default=False, description="是否必填")
    description: str = Field(default="", description="参数说明")


class EndpointSpec(BaseModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(description="接口路径，以 /api 开头，路径参数用 {id}")
    summary: str = Field(description="接口说明")
    auth_required: bool = Field(default=True, description="是否需要 Bearer JWT 鉴权")
    status_code: int = Field(default=200, description="成功时的 HTTP 状态码")
    request_schema: str | None = Field(default=None, description="请求体 schema 名；无请求体为 null")
    response_schema: str | None = Field(default=None, description="响应体 schema 名；无响应体为 null")
    query_params: list[QueryParamSpec] = Field(default_factory=list)


class PageSpec(BaseModel):
    name: str = Field(description="页面名称")
    route: str = Field(description="前端路由，如 /students")
    description: str = Field(default="", description="页面说明")
    endpoints: list[str] = Field(default_factory=list, description="页面使用的接口，如 GET /api/students")


class ArchitectOutput(BaseModel):
    summary: str = Field(description="架构设计概述")
    auth_required: bool = Field(default=True)
    entities: list[EntitySpec] = Field(default_factory=list)
    schemas: list[SchemaSpec] = Field(default_factory=list)
    endpoints: list[EndpointSpec] = Field(default_factory=list)
    frontend_pages: list[PageSpec] = Field(default_factory=list)
