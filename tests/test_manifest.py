import json

from repopilot.workspace.manifest import build_manifest, load_manifest, verify_manifest


def test_build_and_verify_manifest(tmp_path):
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "main.js").write_text("console.log(1)\n", encoding="utf-8")
    (tmp_path / "frontend" / "package.json").write_text("{}", encoding="utf-8")
    ignored = tmp_path / "frontend" / "node_modules" / "pkg"
    ignored.mkdir(parents=True)
    (ignored / "index.js").write_text("x", encoding="utf-8")

    manifest_ref = build_manifest(tmp_path, "frontend", "frontend", version="v1")

    assert manifest_ref == "manifests/frontend.json"
    manifest = load_manifest(tmp_path, manifest_ref)
    paths = {entry.path for entry in manifest.files}
    assert paths == {"frontend/package.json", "frontend/src/main.js"}
    assert all(len(entry.sha256) == 64 for entry in manifest.files)
    assert verify_manifest(tmp_path, manifest_ref) == []


def test_verify_manifest_detects_tamper_and_missing(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    manifest_ref = build_manifest(tmp_path, "backend", "backend")

    (tmp_path / "backend" / "main.py").write_text("print('changed')\n", encoding="utf-8")
    problems = verify_manifest(tmp_path, manifest_ref)
    assert any("哈希不一致" in problem for problem in problems)

    (tmp_path / "backend" / "main.py").unlink()
    problems = verify_manifest(tmp_path, manifest_ref)
    assert any("缺少产物文件" in problem for problem in problems)

    assert verify_manifest(tmp_path, "manifests/missing.json") == ["缺少 manifest: manifests/missing.json"]


def test_manifest_file_is_valid_json(tmp_path):
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "a.js").write_text("x", encoding="utf-8")
    manifest_ref = build_manifest(
        tmp_path,
        "frontend",
        "frontend",
        run_id="run-abc",
        attempt=2,
        contract_version="v1-deadbeef",
    )
    data = json.loads((tmp_path / manifest_ref).read_text(encoding="utf-8"))
    assert data["producer"] == "frontend"
    assert data["run_id"] == "run-abc"
    assert data["attempt"] == 2
    assert data["contract_version"] == "v1-deadbeef"
    assert data["files"][0]["path"] == "frontend/a.js"
    assert (tmp_path / "manifests" / "frontend-attempt-2.json").is_file()
    assert verify_manifest(
        tmp_path,
        manifest_ref,
        expected_run_id="run-abc",
        expected_attempt=2,
        expected_contract_version="v1-deadbeef",
    ) == []


def test_verify_manifest_detects_attempt_and_version_mismatch(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "main.py").write_text("x", encoding="utf-8")
    manifest_ref = build_manifest(
        tmp_path, "backend", "backend", run_id="run-1", attempt=1, contract_version="v1-aaa"
    )

    problems = verify_manifest(
        tmp_path,
        manifest_ref,
        expected_run_id="run-2",
        expected_attempt=2,
        expected_contract_version="v1-bbb",
    )
    assert any("run_id 不一致" in p for p in problems)
    assert any("attempt 不一致" in p for p in problems)
    assert any("contract_version 不一致" in p for p in problems)
