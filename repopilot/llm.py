"""模型接入：按默认配置或 Agent 覆盖配置创建 OpenAI 兼容的 Chat 模型。"""

from __future__ import annotations

from repopilot.config import AGENT_MODEL_NAMES, Settings


def build_chat_model(settings: Settings, agent: str = "default"):
    profile = settings.agent_model_profile(agent)
    if not profile.api_key or not profile.name:
        if agent == "default":
            raise RuntimeError(
                "缺少模型配置：请在 .env 中设置 REPOPILOT_MODEL_API_KEY 与 "
                "REPOPILOT_MODEL_NAME（可参考 .env.example）"
            )
        env_prefix = f"REPOPILOT_{agent.upper()}_MODEL_"
        raise RuntimeError(
            f"缺少 {agent} 的模型配置：请设置 {env_prefix}NAME 与 {env_prefix}API_KEY，"
            "或填写默认模型 REPOPILOT_MODEL_NAME / REPOPILOT_MODEL_API_KEY"
            "（可参考 .env.example）"
        )
    from langchain_openai import ChatOpenAI

    kwargs: dict = {
        "api_key": profile.api_key,
        "model": profile.name,
        "temperature": 0,
        "timeout": settings.model_timeout,
    }
    if profile.base_url:
        kwargs["base_url"] = profile.base_url
    return ChatOpenAI(**kwargs)


def resolve_agent_models(settings: Settings, base_model) -> dict[str, object]:
    """把单个默认模型解析为四个 Agent 各自的模型实例。

    - base_model 为 None（如 status 只读查询）时保持全 None，不触发真实模型构建；
    - base_model 为 dict 时按 key 取（缺失回退 default/manager）；
    - 否则对配置了覆盖字段的 Agent 单独构建模型，未配置的复用 base_model。
    """
    if base_model is None:
        return {agent: None for agent in AGENT_MODEL_NAMES}
    if isinstance(base_model, dict):
        fallback = base_model.get("default") or base_model.get("manager")
        return {agent: base_model.get(agent, fallback) for agent in AGENT_MODEL_NAMES}
    models: dict[str, object] = {}
    cache: dict[tuple[str, str, str], object] = {}
    for agent in AGENT_MODEL_NAMES:
        if not settings.has_agent_model_override(agent):
            models[agent] = base_model
            continue
        profile = settings.agent_model_profile(agent)
        key = (profile.api_key, profile.name, profile.base_url)
        if key not in cache:
            cache[key] = build_chat_model(settings, agent=agent)
        models[agent] = cache[key]
    return models
