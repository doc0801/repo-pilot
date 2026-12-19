import json

from repopilot.gates.frontend import (
    FrontendGate,
    check_api_coverage,
    extract_api_calls,
)

CONTRACT = {
    "paths": {
        "/api/students": {"get": {}, "post": {}},
        "/api/students/{id}": {"get": {}, "put": {}, "delete": {}},
    }
}


def test_extract_api_calls():
    source = """
    http.get('/api/students', { params: { page, page_size } })
    http.post("/api/students", payload)
    http.get(`/api/students/${id}`)
    http.put(`/api/students/${id}`, payload)
    http.delete('/api/students/' + id)
    http.get('/not-api/ignored')
    """

    calls = extract_api_calls(source)

    assert calls == {
        ("GET", "/api/students"),
        ("POST", "/api/students"),
        ("GET", "/api/students/{id}"),
        ("PUT", "/api/students/{id}"),
        ("DELETE", "/api/students/{id}"),
    }


def test_check_api_coverage_passes_when_all_calls_present(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "api.js").write_text(
        """
        http.get('/api/students')
        http.post('/api/students', body)
        http.get(`/api/students/${id}`)
        http.put(`/api/students/${id}`, body)
        http.delete(`/api/students/${id}`)
        """,
        encoding="utf-8",
    )

    assert check_api_coverage(CONTRACT, src) == []


def test_check_api_coverage_reports_missing_and_extra(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "api.js").write_text(
        """
        http.get('/api/students')
        http.get('/api/users')
        """,
        encoding="utf-8",
    )

    problems = check_api_coverage(CONTRACT, src)

    assert any("缺少接口调用: POST /api/students" in p for p in problems)
    assert any("缺少接口调用: DELETE /api/students/{id}" in p for p in problems)
    assert any("契约外接口调用: GET /api/users" in p for p in problems)


def test_frontend_gate_reports_contract_hash_mismatch(tmp_path):
    contract_dir = tmp_path / "contract"
    contract_dir.mkdir()
    (contract_dir / "openapi.json").write_text(
        json.dumps(CONTRACT, ensure_ascii=False), encoding="utf-8"
    )

    result = FrontendGate(tmp_path).run(expected_contract_hash="0" * 64)

    assert not result.passed
    assert result.feedback is not None
    assert result.feedback.failure_code == "CONTRACT_VERSION_MISMATCH"


def test_frontend_gate_reports_missing_manifest(tmp_path):
    contract_dir = tmp_path / "contract"
    contract_dir.mkdir()
    (contract_dir / "openapi.json").write_text(
        json.dumps(CONTRACT, ensure_ascii=False), encoding="utf-8"
    )

    result = FrontendGate(tmp_path).run(manifest_path="manifests/frontend.json")

    assert not result.passed
    assert result.feedback is not None
    assert result.feedback.failure_code == "MISSING_ARTIFACT"
    assert any("manifest" in problem for problem in result.api_problems)


def test_frontend_gate_fails_without_package_json(tmp_path):
    contract_dir = tmp_path / "contract"
    contract_dir.mkdir()
    (contract_dir / "openapi.json").write_text(
        json.dumps(CONTRACT, ensure_ascii=False), encoding="utf-8"
    )

    result = FrontendGate(tmp_path).run()

    assert not result.passed
    assert not result.build_ok
    assert any("package.json" in problem for problem in result.api_problems)
