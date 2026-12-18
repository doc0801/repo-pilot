import json

from repopilot.gates.backend import BackendGate
from repopilot.gates.contract import compile_openapi
from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    FieldSpec,
    SchemaSpec,
)

PING_MAIN = """\
from fastapi import FastAPI
from pydantic import BaseModel

class PingOut(BaseModel):
    message: str

app = FastAPI()

@app.get("/api/ping", response_model=PingOut)
def ping():
    return PingOut(message="pong")
"""

PING_TEST = """\
from fastapi.testclient import TestClient
from app.main import app

def test_ping():
    client = TestClient(app)
    resp = client.get("/api/ping")
    assert resp.status_code == 200
    assert resp.json() == {"message": "pong"}
"""


def _write_ping_contract(workspace):
    arch = ArchitectOutput(
        summary="ping",
        auth_required=False,
        entities=[],
        schemas=[SchemaSpec(name="PingOut", fields=[FieldSpec(name="message", type="string")])],
        endpoints=[
            EndpointSpec(
                method="GET",
                path="/api/ping",
                summary="ping",
                auth_required=False,
                response_schema="PingOut",
            )
        ],
    )
    contract_dir = workspace / "contract"
    contract_dir.mkdir(parents=True, exist_ok=True)
    (contract_dir / "openapi.json").write_text(
        json.dumps(compile_openapi(arch), ensure_ascii=False), encoding="utf-8"
    )


def test_backend_gate_passes_for_matching_backend(tmp_path):
    _write_ping_contract(tmp_path)
    app_dir = tmp_path / "backend" / "app"
    tests_dir = tmp_path / "backend" / "tests"
    app_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "main.py").write_text(PING_MAIN, encoding="utf-8")
    (tests_dir / "test_ping.py").write_text(PING_TEST, encoding="utf-8")

    result = BackendGate(tmp_path).run()

    assert result.passed, result.contract_problems
    assert result.pytest_ok
    assert result.contract_ok
    assert result.contract_problems == []


def test_backend_gate_fails_without_backend(tmp_path):
    _write_ping_contract(tmp_path)

    result = BackendGate(tmp_path).run()

    assert not result.passed
    assert not result.pytest_ok
    assert not result.contract_ok
    assert any("缺少" in p for p in result.contract_problems)
