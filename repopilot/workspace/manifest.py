"""产物清单：记录生成文件的路径、大小与 SHA-256，并关联 run/attempt/契约版本。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from repopilot.schemas.protocol import ArtifactManifest, ArtifactRef

IGNORED_DIRS = {".git", "node_modules", "dist", "target", "__pycache__", ".pytest_cache", ".venv"}
IGNORED_SUFFIXES = {".pyc", ".pyo", ".db", ".sqlite3"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_files(workspace: Path, subdir: str):
    base = workspace / subdir
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace)
        if any(part in IGNORED_DIRS for part in rel.parts):
            continue
        if path.suffix in IGNORED_SUFFIXES:
            continue
        yield path, rel


def build_manifest(
    workspace: Path,
    subdir: str,
    producer: str,
    *,
    version: str = "",
    run_id: str = "",
    attempt: int = 0,
    contract_version: str = "",
) -> str:
    """生成 manifest，写入按轮次命名的快照与 latest 文件，返回 latest 相对路径。"""
    workspace = Path(workspace).resolve()
    files: list[ArtifactRef] = []
    for path, rel in _iter_files(workspace, subdir):
        files.append(
            ArtifactRef(
                path=rel.as_posix(),
                sha256=sha256_file(path),
                size_bytes=path.stat().st_size,
                producer=producer,
                version=version or contract_version,
            )
        )
    manifest = ArtifactManifest(
        producer=producer,
        version=version,
        run_id=run_id,
        attempt=attempt,
        contract_version=contract_version,
        files=files,
    )
    text = manifest.model_dump_json(indent=2)
    manifests_dir = workspace / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    if attempt > 0:
        (manifests_dir / f"{producer}-attempt-{attempt}.json").write_text(text, encoding="utf-8")
    latest = manifests_dir / f"{producer}.json"
    latest.write_text(text, encoding="utf-8")
    return f"manifests/{producer}.json"


def load_manifest(workspace: Path, manifest_ref: str) -> ArtifactManifest:
    path = Path(workspace) / manifest_ref
    data = json.loads(path.read_text(encoding="utf-8"))
    return ArtifactManifest.model_validate(data)


def verify_manifest(
    workspace: Path,
    manifest_ref: str,
    *,
    expected_run_id: str | None = None,
    expected_attempt: int | None = None,
    expected_contract_version: str | None = None,
) -> list[str]:
    """校验 manifest 的关联字段与文件存在性/哈希，返回问题列表。"""
    workspace = Path(workspace).resolve()
    manifest_path = workspace / manifest_ref
    if not manifest_path.is_file():
        return [f"缺少 manifest: {manifest_ref}"]
    try:
        manifest = load_manifest(workspace, manifest_ref)
    except (OSError, ValueError) as exc:
        return [f"manifest 无法解析: {manifest_ref} ({exc})"]

    problems: list[str] = []
    if expected_run_id and manifest.run_id and manifest.run_id != expected_run_id:
        problems.append(
            f"manifest run_id 不一致: 期望 {expected_run_id}，实际 {manifest.run_id}"
        )
    if expected_attempt is not None and manifest.attempt != expected_attempt:
        problems.append(
            f"manifest attempt 不一致: 期望 {expected_attempt}，实际 {manifest.attempt}"
        )
    if (
        expected_contract_version
        and manifest.contract_version
        and manifest.contract_version != expected_contract_version
    ):
        problems.append(
            "manifest contract_version 不一致: "
            f"期望 {expected_contract_version}，实际 {manifest.contract_version}"
        )

    for entry in manifest.files:
        target = workspace / entry.path
        if not target.is_file():
            problems.append(f"缺少产物文件: {entry.path}")
            continue
        actual = sha256_file(target)
        if actual != entry.sha256:
            problems.append(f"产物哈希不一致: {entry.path}")
    return problems
