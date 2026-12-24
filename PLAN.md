# RepoPilot 实施方案（定稿）

> 本文档是 RepoPilot 的开发蓝图与范围约定。实现过程中如需偏离，先改本文档再改代码。

## 1. 定位

输入一句自然语言需求，RepoPilot 以「契约先行、前后端并行、门禁兜底」的方式，产出一个**可运行、测试通过**的 Vue3 + FastAPI CRUD 应用，并给出完整的过程证据：接口契约、Git Diff、测试报告、事件日志。

项目的重点不是「调用一次大模型生成代码」，而是：多 Agent 分工协作、工作流编排、能力（Skills）管理、确定性验证、失败反馈与工程化交付。

## 2. 两套系统

| 对象 | 职责 | 技术栈 |
| --- | --- | --- |
| RepoPilot 平台 | 接收需求、调度 Agent、管理 Skills、保存任务状态、输出执行事件 | Python、LangGraph、FastAPI、Pydantic v2、SQLite（后续 PostgreSQL） |
| 生成的软件 | 由 Agent 实际生成并交付的业务应用 | Vue3 + Vite + Element Plus；后端默认 FastAPI + SQLAlchemy，可选 Spring Boot + MyBatis-Plus；MySQL、JWT、Pytest / JUnit 5、Docker Compose |

硬规则：

- 平台数据与目标软件数据物理隔离，平台只使用 SQLite/PostgreSQL，目标软件使用独立数据库。
- **RepoPilot 进程永不 import 生成的代码**，只通过 subprocess / docker exec 与工作区交互。
- 每次 run 使用独立工作区目录，并初始化为独立 git 仓库。

## 3. 核心原则

1. **契约先行**：Architect 先产出机器可校验的 OpenAPI 3.1 契约，前后端 Agent 才能开工。
2. **产物落盘，状态只放摘要**：State 中只保存路径、摘要、状态与指标，代码永远不进 State。
3. **确定性门禁优先**：能用工具判定的问题（契约 diff、测试、构建、静态检查）不交给 LLM 判断。
4. **回退规则写死**：失败路由由确定性规则决定，不由 LLM 决定。
5. **每条回路都有刹车**：节点级重试上限 + 全局轮次上限 + token/时间预算熔断。
6. **危险操作要审批**：文件写入范围受限，shell / docker / git commit 需策略或人工审批。

## 4. 主流程

```
需求输入 → Manager 拆解 → Architect 定契约
                              ↓（LangGraph Send 并行）
              Frontend Agent ‖ Backend Agent
                              ↓（汇合）
                      确定性质量门禁
                     ┌────────┴────────┐
                  通过                失败
                   ↓                   ↓
                 交付          按规则回退到对应 Agent / Architect
```

门禁检查项（按顺序执行，任一失败即终止本轮）：

| 检查 | 工具 | 失败回退目标 |
| --- | --- | --- |
| 后端单元与接口测试 | pytest（SQLite + TestClient） | Backend Agent |
| 接口契约一致性 | `app.openapi()` 与契约 JSON 结构化 diff | Backend Agent |
| 前端构建 | `npm run build` | Frontend Agent |
| 前端接口调用合法性 | 扫描 `src/api/` 调用是否都在契约内 | Frontend Agent |
| 静态检查 | ruff / eslint | 对应 Agent |
| 交付验证 | `docker compose up` + 冒烟测试 | 终止并输出未通过项 |

说明：迭代期测试使用 SQLite + TestClient 以获得秒级反馈；MySQL + Docker Compose 只作为交付前的最终验证。

## 5. 节点契约

所有节点的输入输出均为 Pydantic 模型，禁止依赖自由文本传递。

| 节点 | 输入 | 输出 | 出口门禁 |
| --- | --- | --- | --- |
| Manager | 自然语言需求 | 需求规格、模块清单、验收条件 | schema 校验 |
| Architect | 需求规格 | OpenAPI JSON、数据模型清单、前端页面与路由清单 | OpenAPI 可校验 |
| Frontend Agent | 契约 + 页面清单 | 文件变更列表、路由表、构建结果 | 前端构建通过 |
| Backend Agent | 契约 + 数据模型 | 文件变更列表、迁移脚本、测试结果 | 测试通过 + 契约 diff 为空 |
| Tester | 工作区 + 门禁结果 | 用例结果、失败摘要、问题定位 | 全部通过 / 触发回退 |
| Manager（决策） | 门禁结果 | 回退目标 或 交付结论 | 轮次与预算未超限 |
| Reviewer（可选） | 全部门禁通过后的产物 | 架构一致性与安全的高层意见 | 仅建议，不阻断 |

## 6. State 设计

- 并行分支不得写同一字段：Frontend / Backend 各自独立字段，或使用 `Annotated[dict, merge]` 之类的 reducer。
- 产物字段只存 `{path, summary, status, metrics}`。
- 回喂给 Agent 的错误信息必须裁剪：失败用例 + traceback 尾部 N 行 + 契约 diff 摘要，禁止整份日志入上下文。
- 持久化：v1 使用 SQLite Checkpointer；需要并发后再迁移 PostgreSQL。
- 人工审批：v1 仅在「契约确认」与「交付确认」两处使用 Interrupt。

## 7. Skills 与权限

| 级别 | Skills | 约束 |
| --- | --- | --- |
| L0 只读 | 读文件、列目录、代码搜索、读契约 | 无需审批，路径限制在工作区内 |
| L1 写入 | 写文件、删除文件 | 仅限工作区；越界拒绝 |
| L2 执行 | 运行 pytest、npm build、ruff | 超时与资源限制 |
| L3 危险 | 任意 shell、docker、git commit / push | 需审批或显式策略开关 |

每个 Skill 在 Registry 中声明：名称、描述、Pydantic 参数 schema、权限级别、超时。Agent 只能通过 Registry 调用，不直接执行系统命令。

## 8. 里程碑与验收

里程碑以验收标准驱动，不绑定日历。

| 里程碑 | 内容 | 验收标准 |
| --- | --- | --- |
| M0 骨架 | CLI、Skills Registry、Manager、结构化事件日志 | 一句需求能转成结构化开发计划 |
| M1 垂直切片 | Architect（OpenAPI）+ Backend Agent + SQLite 测试 | 生成的后端 pytest 全绿，导出接口与契约完全一致 |
| M2 并行生成 | Send 并行、Frontend Agent、工作区 git 化 | 前端可构建，前后端联调跑通一个 CRUD 模块 |
| M3 闭环 | 门禁、失败回退、重试与预算熔断、Docker 沙箱 | 注入一个后端 bug，系统能在限定轮次内定位并修复 |
| M4 可信 | 评测集、成本统计、README / 架构图 / 演示 | `repopilot eval` 输出成功率、平均修复轮数、token 成本 |

## 9. 评测集

`evals/` 下固定 3–5 条需求（如学生管理、图书管理、库存管理、任务看板），每条包含需求文本与验收条件。

每次评测记录：是否交付、契约一致率、测试通过率、修复轮数、token 消耗、耗时。README 中公布最近一次结果。

## 10. 不做的事（Non-goals）

- 多语言、多框架的通用代码生成（首版仅 Vue3 + FastAPI）
- 复杂业务系统：细粒度权限、工作流引擎、报表、大数据量
- 自动部署到生产环境
- 平台自身的完整管理工作台（v1 只做 CLI + 只读 run 详情页，或不做）
- 由 LLM 自主决定回退目标

## 11. 主要风险与对策

| 风险 | 对策 |
| --- | --- |
| 前后端接口对不上 | 契约机器可校验，后端导出 OpenAPI 做结构化 diff |
| 修复循环不收敛 | 重试上限、轮次上限、预算熔断、错误信息裁剪、超限降级交付 |
| 环境问题干扰迭代 | 迭代期 SQLite + TestClient，容器只做最终验证 |
| Token 爆炸 | 产物落盘、文件级生成、State 只放摘要、模型分级 |
| 执行生成代码的安全风险 | Docker 沙箱、禁网、资源与时长限制、路径白名单、权限分级 |
| 单人范围失控 | 里程碑验收制，平台前端后置 |

## 12. 目录结构

```
repo-pilot/
├── README.md
├── PLAN.md
├── pyproject.toml
├── repopilot/
│   ├── cli.py                  # CLI 入口
│   ├── graph/                  # LangGraph 主图、State、条件边、并行分发
│   ├── agents/                 # manager / architect / frontend / backend / tester
│   ├── schemas/                # 节点 I/O 的 Pydantic 模型
│   ├── skills/                 # Skills Registry 与实现
│   ├── gates/                  # 契约 diff、测试、构建、静态检查
│   ├── workspace/              # 工作区与 git 管理
│   ├── sandbox/                # Docker 沙箱
│   └── events/                 # 结构化事件日志
├── evals/                      # 评测集与运行脚本
└── workspaces/                 # 每次 run 的产物目录（git 忽略）
```

## 13. 技术栈

| 用途 | 选型 |
| --- | --- |
| 编排 | LangGraph（Send 并行、Conditional Edge、Checkpointer、Interrupt） |
| 服务与校验 | FastAPI、Pydantic v2 |
| 持久化 | SQLite（平台）→ PostgreSQL（并发需求出现后） |
| 契约 | OpenAPI 3.1 JSON |
| 目标软件 | Vue3 + Vite + Element Plus；FastAPI + SQLAlchemy（默认）或 Spring Boot + MyBatis-Plus（可选）；MySQL、JWT |
| 测试与检查 | Pytest、JUnit 5、Maven、httpx、ruff、eslint、npm build |
| 隔离与交付 | Docker、Docker Compose、GitPython |

## 14. 架构增强（M4 之后落地）

在保留主流程的前提下，补齐了通信协议、上下文、产物一致性与可观测性：

### 14.1 通信协议

- `schemas/protocol.py` 定义 `AgentPayload`、`GateFeedback`、`ApprovalDecision`、`ArtifactRef`、`ArtifactManifest`
- `Send` 的 payload 使用 `AgentPayload` 封装（`run_id`、`task_id`、`source_agent`、`target_agent`、`payload_type`、`payload`、`artifact_refs`、`attempt`）；`feedback` 作为独立键保留门禁对象
- 审批结果统一为 `ApprovalDecision`（`approved`、`comment`、`reviewer`、`decided_at`、`decision_id`），写入 State 与事件日志

### 14.2 上下文管理

- `agents/context_builder.py` 统一构建 Manager/Architect/Worker messages，负责契约/架构摘要、历史工具调用压缩与重试反馈格式化
- Worker 使用完整契约摘要（Schema 字段、必填、约束、状态码、鉴权）与架构摘要；仅在门禁明确指出信息缺失时才分段读取完整契约
- `trim_tool_history` 保留最近 3 个 Assistant 工具轮次，压缩更早的 ToolMessage 输出与 `AIMessage.tool_calls` 中的 `write_file`/`write_files` 全文为路径、长度与 SHA-256 元数据
- `write_file` 上限 200000 字符；新增 `write_files` 批量写入（单批 1–8 个文件、总字符 120000，写入前完成全部路径与权限校验，失败不产生部分写入）
- Frontend / Backend 各自使用带 `write_prefixes` 的 Skills Registry：只能写 `frontend/` 或 `backend/`，读取仍可访问整个工作区

### 14.3 产物一致性与结构化门禁

- `workspace/manifest.py` 生成 `manifests/<producer>.json`（路径、大小、SHA-256），Gate 与恢复前校验
- Architect 写入 `contract/meta.json`，State 保存 `contract_version/contract_hash`；Gate 重算哈希，不一致直接 `contract_version_mismatch` 失败
- 门禁输出 `GateFeedback`：`failure_code`、`summary`、`affected_files`、`failed_checks`、`reproduction`、`log_ref`、`contract_version`、`attempt`
- 完整日志写入 `workspace/logs/`（pytest、build、contract diff、api coverage），Agent 重试反馈只注入摘要与日志引用

### 14.4 恢复、预算与可观测性

- `run_id` 带 6 位随机后缀并写入 `run_meta.json`；`thread_id = run_id`
- `resume` 前执行 `validate_resume`：校验 run_id、契约哈希、前后端 manifest 哈希
- `TokenTracker` 持久化到 `workspace/token_usage.json`，支持 resume 续算、`by_agent` 拆分、调用前 `check_budget()`、`usage_missing` 标记
- 事件日志增加 `event_id`、`timestamp`、`run_id`、`duration_ms`；CLI 新增 `repopilot status <run_id>`
- `SubprocessExecutor` 构造子进程环境时移除全部 `REPOPILOT_*` 变量，避免模型密钥泄露给生成代码

## 15. Revision 增量修订模式

在已有交付项目上做增量修改，不推倒重写主流程，复用 Send、审批、门禁、Checkpointer、Manifest、Trace 与 Token 预算。

### 15.1 入口与范围判断

- 独立入口：`repopilot revise <run_id> "<修改需求>" [--auto-approve]`；`resume` 只用于恢复主流程审批中断，不作为修改入口。
- Manager 读取 Project Context Loader 汇总的项目事实（原需求、模块、架构、契约摘要、门禁、文件清单、历史修订），输出结构化 `RevisionPlan`。
- `scope` 四类：
  - `frontend`：只影响页面/交互/样式或已有接口调用方式；
  - `backend`：只影响后端内部逻辑，契约不变；
  - `both`：前后端逻辑均变化但契约字段不变；
  - `architect`：涉及数据库模型、API 路径/参数/响应字段/鉴权等，需要 Architect 先修订契约。
- 代码规则兜底（`normalize_revision_plan`）：`contract_change` / `database_change` 强制升级 `architect`；`affected_files` 只保留项目中真实存在的文件；`affected_files` 含 `contract/`、`risk_level=high` 或 `confidence<0.6` 升级 `architect`；`required_agents` 按最终 scope 推导。

### 15.2 隔离工作区与版本链

- 修订前校验原项目已完成且门禁全绿（`validate_revision_project`）。
- 在 `workspaces/<run_id>--<revision_id>/` 创建隔离副本：复制 `contract/`、`manifests/`、`frontend/`、`backend/`、`run_meta.json`、`plan.json`，忽略 `node_modules`、`dist`、`__pycache__`、`.db` 等本地产物。
- 修订工作区初始化 git baseline 提交，并为前后端重建 `attempt=0` 的 baseline manifest；未参与修改的一侧在门禁中按 `attempt=0` 做完整回归校验。
- 修订成功验收后，把 `contract/`、`manifests/`、`frontend/`、`backend/` 同步回原项目（保留原工作区 `node_modules`/`dist` 等），更新根 `gate_result.json`，写入 `revisions.json`（`current_revision` 与修订记录）和 `revisions/<revision_id>/`（计划、门禁结果、Diff、记录），并提交原工作区 git。
- 合并前校验 `base_revision == current_revision`，冲突时拒绝合并；修订失败/拒绝时保留修订工作区（含 Diff、日志、记录），原项目保持不变。

### 15.3 修订图与门禁

- 独立修订图 `graph/revision.py`：`revision_manager →（按 scope 路由）`
  - `frontend` / `backend` / `both`：只 Send 对应 Worker，复用修订提示词与 `write_prefixes` 写入隔离；
  - `architect`：`architect_revise → approve_contract → Send 前后端`，契约版本递增（`v1-xxxx → v2-yyyy`），必须重新契约审批；
  - 汇合到 `gate`，通过后进入 `approve_delivery`。
- Worker 的 `AgentPayload.task_id` 使用 `<target>.revise`，payload 携带 `revision_plan`，其余契约哈希与 artifact_refs 校验沿用主图协议。
- 门禁只重试 active 且未超限的一侧；未参与修改一侧回归失败直接失败（`*_regression_failed`），不重试；保留单侧重试上限、全局轮次上限与契约哈希冻结校验。
- 修订完成后统一产出 `revision_record.json`、`revision_plan.json`、`diff.patch` 与 `gate_result.json`。

### 15.4 测试场景

- A：frontend-only，只跑 Frontend，Backend 与契约不变，Backend 走 baseline manifest 回归。
- B：backend-only，只跑 Backend，Frontend 与契约不变。
- C：both/architect，`contract_change` 强制 architect、契约版本递增与重新审批、契约拒绝不改原项目。
- D：连续两次修订基于最新版本，`revisions.json` 关系正确，`base_revision` 冲突拒绝合并。
- E：门禁失败/审批拒绝保留修订工作区证据（Diff/记录/日志），原项目不变。

## 16. 多后端技术栈（Spring Boot）

在保留 FastAPI 默认能力与现有 LangGraph / Revision 机制的前提下，增加 Java + Spring Boot 后端技术栈。

### 16.1 ProjectConfig

- `project_config.py` 定义 `ProjectConfig`（frontend/backend/database/api）与 `STACK_SPECS` 版本常量（Spring Boot 3.3.5、Java 17、MyBatis-Plus 3.5.7、springdoc 2.6.0、基础包 `com.example`）。
- 配置落盘到工作区 `project_config.json`，写入 State 的 `project_config`、Worker payload、Revision 工作区与 `gate_result.json`；旧工作区缺省回退 FastAPI。
- 解析优先级：CLI `--backend-stack` > `REPOPILOT_BACKEND_STACK` > `fastapi`；Revision 继承原项目配置且禁止更换技术栈（`RevisionPlan.stack_change_required` → `stack_change_unsupported`）。

### 16.2 生成能力

- Manager / Architect Prompt 参数化并注入技术栈摘要；Architect 输出仍为语言无关的 OpenAPI 契约与架构 schema。
- Frontend 不感知后端语言，继续只依赖契约。
- Backend 按 `backend.stack` 选择 Prompt：FastAPI 原文保留；Spring Boot 规范位于 `agents/springboot_prompt.py`，覆盖固定目录、依赖版本、MyBatis-Plus、schema.sql、H2 测试配置、JWT/BCrypt 可选安全、统一异常处理以及 springdoc 契约注解要求。
- 本方案不引入第二套 Markdown Skill 加载器；现有 `skills/` 仍为可执行工具注册表。

### 16.3 沙箱与门禁

- `sandbox/executor.py` 新增 `kind="java"`：基于 `maven:3.9-eclipse-temurin-17` 构建 `repopilot-sandbox-java` 镜像，预热与 Prompt 同版本的 Maven 依赖；门禁在离线模式下运行 `mvn -o`（测试容器保留默认网络接口以规避 MyBatis-Plus 3.5.7 在 `--network none` 下枚举网卡失败，依赖解析仍离线）；`target/` 在 `.gitignore`、manifest、skills 与 Revision 合并中忽略/保留。
- `gates/backend.py` 保留兼容 facade；FastAPI 实现迁至 `gates/backend_fastapi.py`，新增 `gates/backend_springboot.py`：
  - manifest 与契约冻结校验沿用原逻辑；
  - 结构检查：`pom.xml`、`Application.java`、`application.yml`、`application-test.yml`、`schema.sql`、固定依赖版本、鉴权项目的 security starter；
  - 数据库配置检查：`application.yml` 必须为 MySQL，`application-test.yml` 必须为 H2（MODE=MySQL）；
  - 契约导出：门禁临时注入探针测试（`@SpringBootTest` + `@ActiveProfiles("test")` + springdoc `OpenAPI` bean），`mvn -o test` 执行后删除探针，读取 `contract/backend-openapi.json` 做 `diff_openapi`；
  - 测试通过后执行 `mvn -o -DskipTests package` 并校验生成可执行 jar；
  - 失败码：`MISSING_ARTIFACT`、`DATABASE_CONFIG_INVALID`、`COMPILE_FAILED`、`TEST_FAILED`、`OPENAPI_EXPORT_FAILED`、`CONTRACT_MISMATCH`、`PACKAGE_FAILED` 及原有 manifest/契约冻结失败码。
- `gates/contract.py` 归一化时忽略数值类型 `int32/int64/float/double` 的 format 差异，兼容 springdoc OpenAPI 3.0 输出。
- `GateResult` 保留 `pytest_ok`/`pytest_output` 兼容字段并增加 `stack`；CLI/状态/评测展示“后端测试”与技术栈。

### 16.4 测试与验收

- 单元测试覆盖 ProjectConfig 读写/回退/Revision 复制、Prompt 按技术栈选择、主图配置透传、Spring Boot 门禁用假执行器覆盖通过/缺文件/缺安全依赖/数据库配置错误/编译失败/测试失败/契约差异/OpenAPI 导出失败/打包失败/manifest 篡改、Docker Java 命令与镜像、契约格式归一化。
- 真实端到端验证：构建 Java 沙箱镜像后执行 `repopilot run ... --backend-stack springboot --auto-approve`，要求 Maven 测试/打包通过且契约一致；真实结果再写入 README。

## 17. 上下文与 Token 优化（工程化迭代）

在保留 LangGraph 主流程与技术栈能力的前提下，针对真实运行中 93.4% 输入 Token 占比与历史源码重复进入上下文的问题做优化。

### 17.1 实现内容

- 历史工具调用压缩：`ContextBuilder.trim_tool_history` 同时压缩较早 `ToolMessage` 与 `AIMessage.tool_calls.arguments`；`write_file`/`write_files` 保留 path、content_length、content_sha256 与占位说明，保留最近 3 个工具调用轮次完整交互，保持 `tool_call_id` 配对与幂等。
- 预算估算：`BaseAgent._estimate_messages_tokens` 纳入 `tool_calls` 参数，预算预留反映压缩后的真实上下文。
- 批量写入：`write_files` 技能支持单批 1–8 个文件、单批总字符上限 120000；写入前统一校验路径越界、写入前缀权限、重复路径与大小限制，任一失败整批不写入；FastAPI / Spring Boot / Frontend Prompt 引导按依赖分批批量写入。
- Worker 分层上下文：`contract_digest` 完整保留全部 Schema 字段、约束、状态码、鉴权与接口；Worker 默认注入契约摘要 + 架构摘要；`ToolLoopAgent` 阻止对 `contract/openapi.json`、`contract/architecture.json` 的无行段整文件读取，引导仅在门禁明确指出缺失时分段读取。
- 缓存统计：`extract_usage_details` 兼容 DeepSeek `prompt_cache_hit_tokens`/`prompt_cache_miss_tokens`、OpenAI `prompt_tokens_details.cached_tokens` 与 LangChain `input_token_details`；`TokenTracker` 持久化 `cache_read_tokens`、`cache_write_tokens`、`cache_miss_tokens`、`cache_reported_calls` 与 by_agent 缓存拆分，CLI 输出缓存统计。
- 测试：新增历史压缩（write_file/write_files、配对/幂等/工具循环）、预算估算、`write_files` 权限/重复/限额、契约摘要完整性/大契约不截断、整文件读取守卫与缓存字段提取/持久化测试。

### 17.2 真实端到端对照结果（Spring Boot 实验室管理系统）

| 运行 | 范围 | 结果 | Token / 调用 | 说明 |
| --- | --- | --- | --- | --- |
| 基线 | 25 接口 / 5 实体 / 6 页面 | done | 1,695,185 / 38 次 | 输入 1,583,962（93.4%）；无缓存统计 |
| 测试1（P0） | 36 接口 / 5 实体 / 10 页面 | 失败（预算熔断） | 记录 1,976,419 / 74 次 | Backend 平均输入 51,275 → 29,951（-41.6%）；77KB 契约被截断导致 59 次整文件读取 |
| 测试2（P0+批量+缓存+摘要） | 48 接口 / 6 实体 / 8 页面 | 失败（预算熔断） | 记录 1,987,166 / 69 次 | 仍重复读取 93KB 契约 21+ 次；`cache_read` 1,284,608（占输入 70.4%）；`write_files` 23 批 |
| 测试3（最终版） | 19 接口 / 4 实体 / 6 页面 | **done（首轮通过）** | **641,693 / 30 次** | 260.6s；Backend 16 次、Frontend 12 次；`cache_read` 360,448（64.0%）、`cache_miss` 203,057；23 个 JUnit 测试通过、契约 diff 通过 |

- 测试1/2 因模糊需求导致模型不断扩大范围（36 / 48 接口）而触发 2M 预算熔断，同时暴露出契约截断与模型重复读取问题；最终版固定功能范围（19 接口 / 4 实体 / 6 页面）验证优化效果。
- 按单接口归一化：基线约 67.8k tokens/接口 → 测试3约 33.8k tokens/接口（约 -50.2%）；Backend 调用 27 → 16 次。
- 全量测试：158 passed, 1 skipped；`ruff check repopilot tests` 通过。

### 17.3 交付质量运行时验收（测试3项目）

在确定性门禁之外，对测试3生成项目启动真实运行环境进行功能验收：

- 环境：MySQL 8（Docker 容器 `repopilot-mysql`，独立数据库 `repopilot_acceptance`）、`laboratory-backend-1.0.0.jar`（8000）、Vue Vite dev server（5173）。
- API 功能验收：**42/42 项通过**
  - 鉴权：未登录访问受保护接口 401、错误密码 401、`admin/admin123` 登录返回 Bearer token、`/api/auth/me` 返回 admin；
  - 实验室与设备：各创建 3 条数据、重复编码 400、缺必填字段 400、详情、编辑、分页；删除临时记录返回 204，删除后查询 404；
  - 三种查询方式：按 `code` 精确查询、按 `name` 关键字搜索、按 `status + capacity_min / laboratory_id` 条件筛选，实验室/设备 CRUD 接口与 `/api/query/*` 查询中心接口均正确；
  - 预约：创建 2 条、按实验室与状态筛选、`pending → approved` 编辑、详情、删除链路全部正确。
- 浏览器界面验收：**8/8 项通过**
  - 登录、首页统计与导航、实验室管理 3 行、设备管理 3 行、预约管理 2 行；
  - 查询中心精确查询 `LAB-PHY-001` → 物理实验室、关键字 `化学` → 化学实验室、筛选 `active + capacity_min=25` → 物理实验室。
- 结论：优化后的项目在编译/门禁之外，真实数据库启动、鉴权、CRUD、三种查询方式、分页、错误处理与前端联调均正常，未发现质量下降；验收后已停止后端、前端与 MySQL 容器。
