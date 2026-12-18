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
