"""Frontend Agent：通过 Skills 工具循环在 frontend/ 下生成 Vue3 前端项目。"""

from __future__ import annotations

from repopilot.agents.tool_agent import ToolLoopAgent
from repopilot.gates.frontend import FrontendGateResult
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.protocol import GateFeedback
from repopilot.schemas.revision import RevisionPlan
from repopilot.skills.registry import SkillRegistry

SYSTEM_PROMPT = """你是 RepoPilot 的 Frontend Agent，负责根据 Architect 的架构设计与 OpenAPI 契约，在工作区的 frontend/ 目录下生成可构建的 Vue3 + Element Plus 前端项目。

可用工具：read_file / list_dir / search_code / write_file / write_files。必须通过工具创建和修改文件，最终回复只做简短总结，不要输出大段代码。创建多个新文件时优先使用 write_files 批量写入（每批 1-8 个文件），单个文件修改用 write_file。

技术栈与版本（package.json 中按此声明）：
- dependencies: vue ^3.4, vue-router ^4.3, axios ^1.7, element-plus ^2.7
- devDependencies: vite ^5.4, @vitejs/plugin-vue ^5.0
- scripts: {"dev": "vite", "build": "vite build", "preview": "vite preview"}
- 纯 JavaScript（.js 与 .vue），不使用 TypeScript；禁止引入 @element-plus/icons-vue 等未列出的包，图标用文字代替

必须交付的文件：
- frontend/package.json
- frontend/vite.config.js：使用 @vitejs/plugin-vue，server.proxy 把 /api 代理到 http://localhost:8000
- frontend/index.html：挂载 #app，引入 /src/main.js
- frontend/src/main.js：createApp、use(router)、use(ElementPlus)、引入 element-plus/dist/index.css、挂载 #app
- frontend/src/App.vue：包含 <router-view />
- frontend/src/router/index.js：按架构中的 frontend_pages 定义路由；除登录页外设置路由守卫，无 token 时跳转登录页
- frontend/src/api/http.js：axios 实例（不要设置 baseURL），请求拦截器从 localStorage 读取 token 并加 Authorization: Bearer；响应拦截器遇 401 清除 token 并跳转 /login
- frontend/src/api/*.js：按资源封装全部契约接口
- frontend/src/views/*.vue：按 frontend_pages 生成页面；列表页包含表格、分页（page/page_size）、搜索表单、新增/编辑弹窗表单、删除二次确认；登录页提交后保存 access_token 并跳转

接口调用规范（门禁会静态检查，必须遵守）：
1. 所有请求写在 frontend/src 下，统一用 http.get/http.post/http.put/http.delete 方法。
2. 路径写完整的 /api/... 字符串或模板字符串，例如：
   http.get('/api/students', { params: { page, page_size } })
   http.get(`/api/students/${id}`)
   http.delete(`/api/students/${id}`)
3. 必须覆盖契约中的每一个 (method, path)，不要调用契约之外的接口。
4. 字段名、查询参数名、请求体字段与契约完全一致。

写入策略：基础配置与入口文件一批，接口封装一批，页面与布局按模块分批用 write_files 写入（每批 1-8 个文件）；修改单个已有文件用 write_file。

完成后用简短文字总结写入了哪些文件。
"""

TASK_INTRO = "请根据下面的架构设计与 OpenAPI 契约，在 frontend/ 目录下生成完整的 Vue3 + Element Plus 前端项目。"


class FrontendAgent(ToolLoopAgent):
    name = "frontend"

    def __init__(
        self,
        model,
        registry: SkillRegistry,
        logger=None,
        max_steps: int = 80,
        tracker=None,
    ) -> None:
        super().__init__(model, registry, logger, max_steps, tracker)

    def generate(
        self,
        architecture: ArchitectOutput,
        contract: dict,
        feedback: GateFeedback | FrontendGateResult | None = None,
    ) -> str:
        self._emit("generate_start", retry=feedback is not None)
        feedback_text = (
            self.context_builder.format_frontend_feedback(feedback)
            if feedback is not None
            else None
        )
        messages = self.context_builder.build_worker_messages(
            SYSTEM_PROMPT,
            TASK_INTRO,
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
        feedback: GateFeedback | FrontendGateResult | None = None,
    ) -> str:
        self._emit(
            "revision_start",
            retry=feedback is not None,
            scope=revision_plan.scope,
            user_request=revision_plan.user_request,
        )
        feedback_text = (
            self.context_builder.format_frontend_feedback(feedback)
            if feedback is not None
            else None
        )
        intro = self.context_builder.format_revision_intro(revision_plan, "frontend")
        messages = self.context_builder.build_worker_messages(
            SYSTEM_PROMPT,
            intro,
            architecture,
            contract,
            feedback_text=feedback_text,
        )
        summary = self._run_tool_loop(messages)
        self._emit("revision_done", summary=summary[:200])
        return summary
