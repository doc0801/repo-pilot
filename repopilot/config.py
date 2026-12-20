"""平台配置：从环境变量与 .env 读取。"""

from dataclasses import dataclass
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

AGENT_MODEL_NAMES = ("manager", "architect", "frontend", "backend")


@dataclass(frozen=True)
class ModelProfile:
    """某个 Agent 实际使用的模型配置（OpenAI 兼容接口）。"""

    agent: str
    api_key: str
    name: str
    base_url: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPOPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 模型接入（OpenAI 兼容接口）：默认模型 + 4 个 Agent 的可选覆盖配置
    model_timeout: float = 120.0
    model_api_key: str = ""
    model_name: str = ""
    model_base_url: str = ""

    # 按 Agent 覆盖模型（留空字段自动回退到默认模型）
    manager_model_api_key: str = ""
    manager_model_name: str = ""
    manager_model_base_url: str = ""
    architect_model_api_key: str = ""
    architect_model_name: str = ""
    architect_model_base_url: str = ""
    frontend_model_api_key: str = ""
    frontend_model_name: str = ""
    frontend_model_base_url: str = ""
    backend_model_api_key: str = ""
    backend_model_name: str = ""
    backend_model_base_url: str = ""

    def _agent_model_fields(self, agent: str) -> tuple[str, str, str]:
        if agent == "default":
            return (
                self.model_api_key.strip(),
                self.model_name.strip(),
                self.model_base_url.strip(),
            )
        if agent not in AGENT_MODEL_NAMES:
            raise RuntimeError(
                f"未知 Agent: {agent}（可选: {', '.join(AGENT_MODEL_NAMES)}）"
            )
        return (
            str(getattr(self, f"{agent}_model_api_key", "") or "").strip(),
            str(getattr(self, f"{agent}_model_name", "") or "").strip(),
            str(getattr(self, f"{agent}_model_base_url", "") or "").strip(),
        )

    def has_agent_model_override(self, agent: str) -> bool:
        """该 Agent 是否配置了任一覆盖字段。"""
        if agent not in AGENT_MODEL_NAMES:
            raise RuntimeError(
                f"未知 Agent: {agent}（可选: {', '.join(AGENT_MODEL_NAMES)}）"
            )
        return any(self._agent_model_fields(agent))

    def agent_model_profile(self, agent: str = "default") -> ModelProfile:
        """返回 Agent 生效的模型配置；覆盖字段为空时逐项回退默认模型。"""
        if agent == "default":
            api_key, name, base_url = self._agent_model_fields("default")
            return ModelProfile(
                agent="default", api_key=api_key, name=name, base_url=base_url
            )
        override_key, override_name, override_base_url = self._agent_model_fields(agent)
        default_key, default_name, default_base_url = self._agent_model_fields("default")
        return ModelProfile(
            agent=agent,
            api_key=override_key or default_key,
            name=override_name or default_name,
            base_url=override_base_url or default_base_url,
        )

    def agent_model_summary(self) -> dict[str, str]:
        """各 Agent 生效的模型名，用于评测/状态记录。"""
        return {
            agent: self.agent_model_profile(agent).name for agent in AGENT_MODEL_NAMES
        }

    # 平台运行
    workspace_root: Path = Path("./workspaces")
    db_url: str = "sqlite:///./repopilot.db"

    # 目标软件后端技术栈：fastapi | springboot
    backend_stack: str = "fastapi"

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
