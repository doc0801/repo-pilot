"""Backend Agent：通过 Skills 工具循环在 backend/ 下生成后端代码与测试。

按 ProjectConfig 的后端技术栈选择生成规范：fastapi（默认）或 springboot。
"""

from __future__ import annotations

from repopilot.agents.springboot_prompt import (
    SPRINGBOOT_TASK_INTRO,
    build_springboot_system_prompt,
)
from repopilot.agents.tool_agent import ToolLoopAgent
from repopilot.gates.backend import GateResult
from repopilot.project_config import backend_stack_of
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.protocol import GateFeedback
from repopilot.schemas.revision import RevisionPlan
from repopilot.skills.registry import SkillRegistry

SYSTEM_PROMPT = """你是 RepoPilot 的 Backend Agent，负责根据 Architect 的架构设计与 OpenAPI 契约，在工作区的 backend/ 目录下生成可运行的 FastAPI 后端代码与 pytest 测试。

可用工具：read_file / list_dir / search_code / write_file / write_files。必须通过工具创建和修改文件，最终回复只做简短总结，不要输出大段代码。创建多个新文件时优先使用 write_files 批量写入（每批 1-8 个文件），单个文件修改用 write_file。

必须交付的文件：
- backend/app/__init__.py
- backend/app/main.py：创建 FastAPI 应用，注册全部路由；启动时建表，若用户表为空则创建默认管理员 admin / admin123（契约含登录时）
- backend/app/database.py：SQLAlchemy engine / SessionLocal / Base / get_db；数据库地址读环境变量 DATABASE_URL，默认 sqlite:///./app.db
- backend/app/models.py：SQLAlchemy 模型（表名、字段、唯一约束与架构设计一致）
- backend/app/schemas.py：Pydantic 请求/响应模型，字段与契约完全一致
- backend/app/auth.py：鉴权依赖；JWT 用标准库 hmac + hashlib + base64 实现 HS256；密码用 hashlib.pbkdf2_hmac 哈希；使用 fastapi.security.HTTPBearer(auto_error=False)，未认证返回 401
- backend/app/routers/*.py：按资源拆分路由
- backend/tests/test_api.py：pytest + TestClient 测试
- backend/requirements.txt：依赖清单（fastapi、sqlalchemy、pydantic、pytest、httpx、uvicorn）

硬性约束：
1. 只能使用已安装的包：fastapi、pydantic、sqlalchemy、pytest、httpx 以及 Python 标准库；禁止使用 passlib、python-jose、PyJWT、python-multipart、email-validator 等未安装包。
2. 接口的路径、HTTP 方法、状态码、鉴权要求、请求字段、响应字段与必填项必须与契约 JSON 完全一致；不要添加契约之外的接口。
3. 受保护接口使用 HTTPBearer 依赖，使 OpenAPI 中带有 security 标记；登录接口不需要鉴权。
4. 响应模型使用契约中的响应 schema；创建接口按契约指定 status_code。
5. 查询参数名称、类型、必填性与契约一致（required=false 的参数应有默认值）。
6. 可选字段（required=false）在 Pydantic 中写成 `T | None = None`。
7. 登录成功返回 access_token 与 token_type。
8. 测试使用 TestClient 与临时 SQLite 文件（在导入 app 之前设置环境变量 DATABASE_URL 指向临时文件），覆盖契约中每个接口的成功路径和至少一个鉴权失败或校验失败路径；测试不得依赖 MySQL 或网络。
9. 完成后用简短文字总结写入了哪些文件。
10. 按依赖分批写入：先写公共配置、数据库、模型与 Schema，再按模块写路由/服务，最后写测试；同层或同模块的多个新文件优先用一次 write_files 写入（每批 1-8 个文件），不要逐个小文件反复调用，也不要把大量无关代码塞进一次输出。
"""

TASK_INTRO = "请根据下面的架构设计与 OpenAPI 契约，在 backend/ 目录下生成完整的 FastAPI 后端代码与 pytest 测试。"


def _prompt_for(project_config) -> tuple[str, str]:
    if backend_stack_of(project_config) == "springboot":
        return build_springboot_system_prompt(project_config), SPRINGBOOT_TASK_INTRO
    return SYSTEM_PROMPT, TASK_INTRO


class BackendAgent(ToolLoopAgent):
    name = "backend"

    def __init__(
        self,
        model,
        registry: SkillRegistry,
        logger=None,
        max_steps: int = 60,
        tracker=None,
    ) -> None:
        super().__init__(model, registry, logger, max_steps, tracker)

    def generate(
        self,
        architecture: ArchitectOutput,
        contract: dict,
        feedback: GateFeedback | GateResult | None = None,
        project_config=None,
    ) -> str:
        stack = backend_stack_of(project_config)
        self._emit("generate_start", retry=feedback is not None, backend_stack=stack)
        feedback_text = (
            self.context_builder.format_backend_feedback(feedback)
            if feedback is not None
            else None
        )
        system_prompt, task_intro = _prompt_for(project_config)
        messages = self.context_builder.build_worker_messages(
            system_prompt,
            task_intro,
            architecture,
            contract,
            feedback_text=feedback_text,
        )
        summary = self._run_tool_loop(messages)
        self._emit("generate_done", summary=summary[:200])
        return summary

    def generate_revision(
        self,
        architecture: ArchitectOutput,
        contract: dict,
        revision_plan: RevisionPlan,
        feedback: GateFeedback | GateResult | None = None,
        project_config=None,
    ) -> str:
        stack = backend_stack_of(project_config)
        self._emit(
            "revision_start",
            retry=feedback is not None,
            scope=revision_plan.scope,
            user_request=revision_plan.user_request,
            backend_stack=stack,
        )
        feedback_text = (
            self.context_builder.format_backend_feedback(feedback)
            if feedback is not None
            else None
        )
        system_prompt, _task_intro = _prompt_for(project_config)
        intro = self.context_builder.format_revision_intro(revision_plan, "backend")
        messages = self.context_builder.build_worker_messages(
            system_prompt,
            intro,
            architecture,
            contract,
            feedback_text=feedback_text,
        )
        summary = self._run_tool_loop(messages)
        self._emit("revision_done", summary=summary[:200])
        return summary
