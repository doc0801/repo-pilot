import pytest

from repopilot.config import Settings
from repopilot.llm import build_chat_model, resolve_agent_models


def _default_settings(**kwargs) -> Settings:
    return Settings(
        _env_file=None,
        model_api_key="default-key",
        model_name="default-model",
        model_base_url="https://default.example/v1",
        **kwargs,
    )


def test_default_profile_uses_default_model():
    profile = _default_settings().agent_model_profile()
    assert profile.agent == "default"
    assert profile.api_key == "default-key"
    assert profile.name == "default-model"
    assert profile.base_url == "https://default.example/v1"


def test_agent_name_override_falls_back_to_default_provider():
    settings = _default_settings(backend_model_name="backend-model")
    profile = settings.agent_model_profile("backend")
    assert profile.agent == "backend"
    assert profile.name == "backend-model"
    assert profile.api_key == "default-key"
    assert profile.base_url == "https://default.example/v1"
    assert settings.has_agent_model_override("backend") is True
    assert settings.has_agent_model_override("frontend") is False


def test_agent_full_override_reads_env(monkeypatch):
    monkeypatch.setenv("REPOPILOT_FRONTEND_MODEL_NAME", "frontend-model")
    monkeypatch.setenv("REPOPILOT_FRONTEND_MODEL_API_KEY", "frontend-key")
    monkeypatch.setenv("REPOPILOT_FRONTEND_MODEL_BASE_URL", "https://frontend.example/v1")
    settings = _default_settings()
    profile = settings.agent_model_profile("frontend")
    assert profile.name == "frontend-model"
    assert profile.api_key == "frontend-key"
    assert profile.base_url == "https://frontend.example/v1"
    assert settings.agent_model_summary() == {
        "manager": "default-model",
        "architect": "default-model",
        "frontend": "frontend-model",
        "backend": "default-model",
    }


def test_unknown_agent_raises():
    settings = _default_settings()
    with pytest.raises(RuntimeError, match="未知 Agent"):
        settings.agent_model_profile("unknown")
    with pytest.raises(RuntimeError, match="未知 Agent"):
        settings.has_agent_model_override("unknown")


def test_build_chat_model_uses_default_and_agent_profile(monkeypatch):
    import langchain_openai

    captured: list[dict] = []

    class _FakeChat:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _FakeChat)
    settings = _default_settings(
        backend_model_name="backend-model",
        backend_model_base_url="https://backend.example/v1",
        model_timeout=45,
    )
    build_chat_model(settings)
    build_chat_model(settings, agent="backend")
    assert captured[0] == {
        "api_key": "default-key",
        "model": "default-model",
        "temperature": 0,
        "timeout": 45,
        "base_url": "https://default.example/v1",
    }
    assert captured[1] == {
        "api_key": "default-key",
        "model": "backend-model",
        "temperature": 0,
        "timeout": 45,
        "base_url": "https://backend.example/v1",
    }


def test_build_chat_model_reports_missing_config():
    settings = Settings(_env_file=None)
    with pytest.raises(RuntimeError, match="REPOPILOT_MODEL_API_KEY"):
        build_chat_model(settings)
    with pytest.raises(RuntimeError, match="REPOPILOT_BACKEND_MODEL_NAME"):
        build_chat_model(settings, agent="backend")


def test_resolve_agent_models_reuses_base_and_builds_overrides(monkeypatch):
    import langchain_openai

    captured: list[dict] = []

    class _FakeChat:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _FakeChat)
    base_model = object()
    settings = _default_settings(
        backend_model_name="backend-model",
        backend_model_api_key="backend-key",
        backend_model_base_url="https://backend.example/v1",
    )
    models = resolve_agent_models(settings, base_model)
    assert models["manager"] is base_model
    assert models["architect"] is base_model
    assert models["frontend"] is base_model
    assert isinstance(models["backend"], _FakeChat)
    assert captured == [
        {
            "api_key": "backend-key",
            "model": "backend-model",
            "temperature": 0,
            "timeout": 120.0,
            "base_url": "https://backend.example/v1",
        }
    ]


def test_resolve_agent_models_handles_none_and_dict():
    settings = Settings(_env_file=None)
    assert resolve_agent_models(settings, None) == {
        "manager": None,
        "architect": None,
        "frontend": None,
        "backend": None,
    }
    default_model = object()
    backend_model = object()
    models = resolve_agent_models(
        settings, {"default": default_model, "backend": backend_model}
    )
    assert models["manager"] is default_model
    assert models["backend"] is backend_model


def _runtime_settings() -> Settings:
    return Settings(
        _env_file=None,
        sandbox_mode="subprocess",
        allow_subprocess=True,
        model_api_key="default-key",
        model_name="default-model",
        model_base_url="https://default.example/v1",
        backend_model_name="backend-model",
    )


def _capturing_agent_classes(captured: dict):
    class _Manager:
        def __init__(self, model, logger, tracker=None):
            captured["manager"] = model

    class _Architect:
        def __init__(self, model, workspace, logger=None, tracker=None):
            self.workspace = workspace
            self.logger = logger
            captured["architect"] = model

    class _Frontend:
        def __init__(self, model, registry, logger=None, tracker=None):
            captured["frontend"] = model

    class _Backend:
        def __init__(self, model, registry, logger=None, tracker=None):
            captured["backend"] = model

    return _Manager, _Architect, _Frontend, _Backend


def test_build_runtime_assigns_models_per_agent(tmp_path, monkeypatch):
    import repopilot.runner as runner_mod
    from repopilot.events.logger import EventLogger

    captured: dict = {}
    manager_cls, architect_cls, frontend_cls, backend_cls = _capturing_agent_classes(
        captured
    )
    monkeypatch.setattr(runner_mod, "ManagerAgent", manager_cls)
    monkeypatch.setattr(runner_mod, "ArchitectAgent", architect_cls)
    monkeypatch.setattr(runner_mod, "FrontendAgent", frontend_cls)
    monkeypatch.setattr(runner_mod, "BackendAgent", backend_cls)
    monkeypatch.setattr(runner_mod, "build_graph", lambda *a, **k: object())

    workspace = tmp_path / "ws"
    workspace.mkdir()
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    base_model = object()
    runner_mod.build_runtime(
        _runtime_settings(), base_model, workspace, logger, checkpointer=None
    )

    assert captured["manager"] is base_model
    assert captured["architect"] is base_model
    assert captured["frontend"] is base_model
    assert captured["backend"] is not base_model


def test_build_revision_runtime_assigns_models_per_agent(tmp_path, monkeypatch):
    import repopilot.revision.service as service_mod
    from repopilot.events.logger import EventLogger

    captured: dict = {}
    manager_cls, architect_cls, frontend_cls, backend_cls = _capturing_agent_classes(
        captured
    )
    monkeypatch.setattr(service_mod, "ManagerAgent", manager_cls)
    monkeypatch.setattr(service_mod, "ArchitectAgent", architect_cls)
    monkeypatch.setattr(service_mod, "FrontendAgent", frontend_cls)
    monkeypatch.setattr(service_mod, "BackendAgent", backend_cls)
    monkeypatch.setattr(service_mod, "build_revision_graph", lambda *a, **k: object())

    workspace = tmp_path / "ws"
    workspace.mkdir()
    logger = EventLogger(tmp_path / "events.jsonl", echo=False)
    base_model = object()
    service_mod.build_revision_runtime(
        _runtime_settings(), base_model, workspace, logger, None, {}
    )

    assert captured["manager"] is base_model
    assert captured["architect"] is base_model
    assert captured["frontend"] is base_model
    assert captured["backend"] is not base_model
