"""平台配置：从环境变量与 .env 读取。"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPOPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 模型接入（OpenAI 兼容接口）
    model_api_key: str = ""
    model_name: str = ""
    model_base_url: str = ""
    model_timeout: float = 120.0

    # 平台运行
    workspace_root: Path = Path("./workspaces")
    db_url: str = "sqlite:///./repopilot.db"

    # 修复循环刹车
    max_node_retries: int = 2
    max_rounds: int = 5
    token_budget: int = 2_000_000

    # 沙箱：docker | subprocess
    sandbox_mode: str = "docker"

    # 前端依赖安装使用的 npm 镜像（留空使用默认 registry）
    npm_registry: str = ""
