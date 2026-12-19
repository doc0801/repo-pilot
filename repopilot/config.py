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
    # Docker 镜像仓库前缀（国内可设 docker.m.daocloud.io 等镜像源；留空用 Docker Hub）
    sandbox_image_registry: str = ""

    # 前端依赖安装使用的 npm 镜像（留空使用默认 registry）
    npm_registry: str = ""

    # 是否跳过契约确认与交付确认（自动化/评测时设为 true）
    auto_approve: bool = False

    # subprocess 模式会在宿主机执行生成代码，必须显式允许
    allow_subprocess: bool = False

    # 单次模型调用预留的最大输出 token（用于预算预留）
    max_output_tokens: int = 4096

    # 可选成本估算：每百万 token 单价（0 表示不估算）
    price_input_per_m: float = 0.0
    price_output_per_m: float = 0.0
    price_currency: str = "CNY"
