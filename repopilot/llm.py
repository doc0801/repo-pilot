"""模型接入：从配置创建 OpenAI 兼容的 Chat 模型。"""

from __future__ import annotations

from repopilot.config import Settings


def build_chat_model(settings: Settings):
    if not settings.model_api_key or not settings.model_name:
        raise RuntimeError(
            "缺少模型配置：请在 .env 中设置 REPOPILOT_MODEL_API_KEY 与 "
            "REPOPILOT_MODEL_NAME（可参考 .env.example）"
        )
    from langchain_openai import ChatOpenAI

    kwargs: dict = {
        "api_key": settings.model_api_key,
        "model": settings.model_name,
        "temperature": 0,
        "timeout": settings.model_timeout,
    }
    if settings.model_base_url:
        kwargs["base_url"] = settings.model_base_url
    return ChatOpenAI(**kwargs)
