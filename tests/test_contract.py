from fastapi import FastAPI
from pydantic import BaseModel

from repopilot.gates.contract import (
    compile_openapi,
    diff_openapi,
    validate_architecture,
)
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
    PageSpec,
    QueryParamSpec,
    SchemaSpec,
)


def _sample_arch() -> ArchitectOutput:
    return ArchitectOutput(
        summary="学生管理",
        auth_required=False,
        entities=[
            EntitySpec(
                name="Student",
                table_name="students",
                fields=[
                    FieldSpec(name="id", type="integer"),
                    FieldSpec(name="name", type="string"),
                    FieldSpec(name="email", type="string", required=False),
                ],
            )
        ],
        schemas=[
            SchemaSpec(
                name="StudentCreate",
                fields=[
                    FieldSpec(name="name", type="string"),
                    FieldSpec(name="email", type="string", required=False),
                ],
            ),
            SchemaSpec(
                name="StudentOut",
                fields=[
                    FieldSpec(name="id", type="integer"),
                    FieldSpec(name="name", type="string"),
                    FieldSpec(name="email", type="string", required=False),
                ],
            ),
            SchemaSpec(
                name="StudentListResponse",
                fields=[
                    FieldSpec(name="items", type="array", items_type="StudentOut"),
                    FieldSpec(name="total", type="integer"),
                    FieldSpec(name="page", type="integer"),
                    FieldSpec(name="page_size", type="integer"),
                ],
            ),
        ],
        endpoints=[
            EndpointSpec(
                method="GET",
                path="/api/students",
                summary="学生列表",
                auth_required=False,
                query_params=[
                    QueryParamSpec(name="page", type="integer"),
                    QueryParamSpec(name="page_size", type="integer"),
                ],
                response_schema="StudentListResponse",
            ),
            EndpointSpec(
                method="POST",
                path="/api/students",
                summary="创建学生",
                auth_required=False,
                status_code=201,
                request_schema="StudentCreate",
                response_schema="StudentOut",
            ),
            EndpointSpec(
                method="GET",
                path="/api/students/{id}",
                summary="学生详情",
                auth_required=False,
                response_schema="StudentOut",
            ),
        ],
        frontend_pages=[PageSpec(name="学生列表", route="/students")],
    )


def _matching_app() -> FastAPI:
    class StudentCreate(BaseModel):
        name: str
        email: str | None = None

    class StudentOut(BaseModel):
        id: int
        name: str
        email: str | None = None

    class StudentListResponse(BaseModel):
        items: list[StudentOut]
        total: int
        page: int
        page_size: int

    app = FastAPI()

    @app.get("/api/students", response_model=StudentListResponse)
    def list_students(page: int = 1, page_size: int = 10):
        return StudentListResponse(items=[], total=0, page=page, page_size=page_size)

    @app.post("/api/students", response_model=StudentOut, status_code=201)
    def create_student(payload: StudentCreate):
        return StudentOut(id=1, name=payload.name, email=payload.email)

    @app.get("/api/students/{id}", response_model=StudentOut)
    def get_student(id: int):
        return StudentOut(id=id, name="demo")

    return app


def test_compile_openapi_structure():
    contract = compile_openapi(_sample_arch())

    assert contract["openapi"] == "3.1.0"
    assert "/api/students" in contract["paths"]
    assert "/api/students/{id}" in contract["paths"]
    assert "StudentOut" in contract["components"]["schemas"]

    create_op = contract["paths"]["/api/students"]["post"]
    assert create_op["requestBody"]["required"] is True
    assert "201" in create_op["responses"]

    list_op = contract["paths"]["/api/students"]["get"]
    param_names = [p["name"] for p in list_op["parameters"]]
    assert param_names == ["page", "page_size"]


def test_validate_architecture_reports_problems():
    arch = _sample_arch()
    arch.endpoints[0].response_schema = "MissingSchema"
    arch.schemas[0].fields.append(FieldSpec(name="tags", type="array"))
    arch.endpoints.append(arch.endpoints[0])

    problems = validate_architecture(arch)

    assert any("MissingSchema" in p for p in problems)
    assert any("items_type" in p for p in problems)
    assert any("重复接口" in p for p in problems)


def test_diff_empty_when_implementation_matches_contract():
    contract = compile_openapi(_sample_arch())
    actual = _matching_app().openapi()

    assert diff_openapi(contract, actual) == []


def test_diff_reports_mismatch():
    contract = compile_openapi(_sample_arch())
    actual = _matching_app().openapi()

    actual["paths"]["/api/students"]["get"]["parameters"][0]["schema"]["type"] = "string"
    del actual["paths"]["/api/students/{id}"]

    problems = diff_openapi(contract, actual)

    assert any("类型不一致" in p for p in problems)
    assert any("缺少路径" in p for p in problems)
