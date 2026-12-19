import pytest

from repopilot.skills import SkillError, SkillLevel, build_default_registry


def test_read_write_list_search(tmp_path):
    registry = build_default_registry(tmp_path)

    message = registry.invoke("write_file", path="app/main.py", content="def hello():\n    return 1\n")
    assert "已写入" in message
    assert registry.invoke("read_file", path="app/main.py") == "def hello():\n    return 1\n"
    assert registry.invoke("list_dir", path="app") == ["main.py"]
    hits = registry.invoke("search_code", query="def hello", glob="*.py")
    assert hits == [{"path": "app/main.py", "line": 1, "text": "def hello():"}]


def test_path_traversal_blocked(tmp_path):
    registry = build_default_registry(tmp_path)

    with pytest.raises(SkillError, match="越界"):
        registry.invoke("read_file", path="../outside.txt")
    with pytest.raises(SkillError, match="越界"):
        registry.invoke("write_file", path="..\\evil.txt", content="x")
    with pytest.raises(SkillError, match="越界"):
        registry.invoke("write_file", path=str(tmp_path.parent / "evil.txt"), content="x")


def test_unknown_skill_and_invalid_args(tmp_path):
    registry = build_default_registry(tmp_path)

    with pytest.raises(SkillError, match="未知 Skill"):
        registry.invoke("does_not_exist")
    with pytest.raises(SkillError, match="参数校验失败"):
        registry.invoke("search_code")


def test_read_file_supports_line_range(tmp_path):
    registry = build_default_registry(tmp_path)
    registry.invoke("write_file", path="lines.txt", content="l1\nl2\nl3\nl4\n")

    assert registry.invoke("read_file", path="lines.txt", start_line=2, end_line=3) == "l2\nl3\n"


def test_read_file_truncates_large_content(tmp_path):
    registry = build_default_registry(tmp_path)
    registry.invoke("write_file", path="big.txt", content="a" * 25000)

    result = registry.invoke("read_file", path="big.txt")

    assert result.startswith("a" * 100)
    assert "已截断" in result
    assert len(result) < 21000


def test_write_file_rejects_oversized_content(tmp_path):
    registry = build_default_registry(tmp_path)

    with pytest.raises(SkillError, match="超过上限"):
        registry.invoke("write_file", path="huge.txt", content="x" * 200001)


def test_write_prefixes_restrict_writes_but_allow_reads(tmp_path):
    registry = build_default_registry(tmp_path, write_prefixes=("frontend",))
    (tmp_path / "contract").mkdir()
    (tmp_path / "contract" / "openapi.json").write_text("{}", encoding="utf-8")

    assert "已写入" in registry.invoke("write_file", path="frontend/a.js", content="x")
    with pytest.raises(SkillError, match="允许目录"):
        registry.invoke("write_file", path="backend/a.py", content="x")
    with pytest.raises(SkillError, match="允许目录"):
        registry.invoke("write_file", path="root.txt", content="x")
    assert registry.invoke("read_file", path="contract/openapi.json") == "{}"


def test_symlink_escape_is_blocked(tmp_path):
    outside = tmp_path.parent / "outside_secret.txt"
    outside.write_text("secret", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    link = workspace / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建 symlink")
    registry = build_default_registry(workspace)

    with pytest.raises(SkillError, match="越界"):
        registry.invoke("read_file", path="link.txt")
    with pytest.raises(SkillError, match="越界"):
        registry.invoke("write_file", path="link.txt", content="x")


def test_level_requires_approval(tmp_path):
    read_only = build_default_registry(tmp_path, max_level=SkillLevel.READ)
    with pytest.raises(SkillError, match="权限"):
        read_only.invoke("write_file", path="a.txt", content="x")

    approved = build_default_registry(
        tmp_path,
        max_level=SkillLevel.READ,
        approver=lambda skill, args: True,
    )
    assert "已写入" in approved.invoke("write_file", path="a.txt", content="x")
