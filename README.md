# RepoPilot

> 基于 LangGraph 的多智能体软件研发协作平台：用一句自然语言需求，产出一个可运行、测试通过的 Vue3 + FastAPI 应用。

输入需求后，Manager 拆解任务，Architect 定义机器可校验的 OpenAPI 契约，Frontend Agent 与 Backend Agent 基于同一份契约并行开发，确定性门禁负责验证，失败按规则回退修复；关键节点支持人工审批，运行状态可持久化、中断后可恢复。

## 核心特性

- **契约先行**：Architect 输出 OpenAPI 3.1 契约，前后端基于同一份契约并行开发。
- **并行编排**：LangGraph `Send` 分发前后端任务，汇合后统一验证；失败只回退失败侧。
- **确定性门禁**：契约 diff、pytest、前端构建、接口调用覆盖全部由工具判定，不依赖 LLM 判断。
- **失败可回退**：按问题类型路由回对应 Agent，带单侧重试上限、全局轮次上限与 Token 预算熔断。
- **人工审批**：契约确认与交付确认两处 `interrupt` 暂停，支持 `resume` 跨进程恢复。
- **Docker 沙箱**：门禁命令在受限容器中执行（CPU/内存/PID 限制、测试阶段禁网）；subprocess 模式需显式设置 `REPOPILOT_ALLOW_SUBPROCESS=true` 才允许。
- **过程可追溯**：每次 run 独立工作区 + git 提交，产出 Diff、测试报告、结构化事件日志与 Token 用量。
- **能力受控**：Skills 分级注册，文件访问限定在工作区内，越界路径直接拒绝；Frontend/Backend 写入目录互相隔离。
- **产物可校验**：每轮生成输出 manifest（路径/大小/SHA-256），门禁与恢复前校验契约哈希和产物哈希。
- **结构化反馈**：门禁输出 `GateFeedback`（failure_code、影响文件、复现命令、日志路径），完整日志落盘 `logs/`。
- **上下文与 Token 优化**：统一 ContextBuilder 构建 messages；历史 `write_file`/`write_files` 参数压缩为路径/长度/哈希元数据；支持 `write_files` 批量写入（前置全量路径与权限校验）；Worker 使用完整契约摘要与架构摘要并阻止整文件重复读取；记录供应商返回的缓存命中 Token（`cache_read_tokens` / `cache_miss_tokens` / `cache_reported_calls`）。
- **可度量与可追踪**：内置固定评测集与 `repopilot eval`，输出交付成功率、修复轮数与 Token 统计；Token 用量持久化，支持 `status` 状态查询与 `trace` 链路时间线/失败定位；Skill 调用记录权限级别与耗时审计事件。
- **幂等与健壮性**：审批事件基于确定性 `approval_id` 去重；Manager/Architect 结构化输出解析失败自动重试；审批恢复前校验 run_id、契约哈希与 manifest 一致性。
- **增量修订（Revision）**：对已交付项目执行 `repopilot revise <run_id> "修改需求"`；Manager 基于项目事实输出结构化 `RevisionPlan`（frontend / backend / both / architect），在隔离工作区 `workspaces/<run_id>--<revision_id>/` 内增量修改，双门禁回归通过后合并回原项目并写入 `revisions.json`；失败或拒绝不改动原项目。
- **多后端技术栈**：统一 `ProjectConfig` 记录目标软件技术栈；默认 `fastapi`，可用 `--backend-stack springboot` 或 `REPOPILOT_BACKEND_STACK=springboot` 切换为 Java 17 + Spring Boot + MyBatis-Plus + Maven 后端；前端仍只依赖 OpenAPI 契约。
- **Spring Boot 门禁**：Docker 内离线执行 `mvn test` / `mvn package`，通过临时探针测试使用 springdoc 导出 OpenAPI 并与契约逐字段 diff，校验 MySQL 运行时配置与 H2 测试配置。

## 工作原理

```mermaid
flowchart TD
    A([需求输入]) --> B[Manager 拆解]
    B --> C[Architect 定契约<br/>数据模型 · OpenAPI · 页面清单]
    C -->|校验失败| C
    C --> D{契约确认审批}
    D -->|拒绝| Z([结束：rejected])
    D -->|批准| E[Send 并行分发]
    E --> F[Frontend Agent<br/>Vue3 页面与 API 封装]
    E --> G[Backend Agent<br/>FastAPI 接口与测试]
    F --> H[汇合门禁<br/>前端构建 · 接口覆盖 · 契约 diff · pytest]
    G --> H
    H -->|失败侧未超限| E
    H -->|超限 / 预算熔断| Z
    H -->|两侧通过| I{交付确认审批}
    I -->|批准| J([交付 done])
    I -->|拒绝| Z
```

详细设计见 [PLAN.md](PLAN.md)。

## 快速开始

环境要求：

- Python ≥ 3.11
- Node.js 20+（仅 `subprocess` 模式需要，由宿主机执行前端构建）
- Docker Desktop（默认 `REPOPILOT_SANDBOX_MODE=docker`；不使用 Docker 时需设置 `REPOPILOT_SANDBOX_MODE=subprocess` 且显式设置 `REPOPILOT_ALLOW_SUBPROCESS=true`）

```bash
# 创建虚拟环境并安装（Windows PowerShell 激活：.\.venv\Scripts\Activate.ps1）
python -m venv .venv
pip install -e ".[dev]"

# 配置模型与环境变量
cp .env.example .env
# 编辑 .env：至少填写第 1 组模型 REPOPILOT_MODEL_1_API_KEY / REPOPILOT_MODEL_1_NAME / REPOPILOT_MODEL_1_BASE_URL
# 支持预留 4 组候选模型，用 REPOPILOT_ACTIVE_MODEL=1..4 切换当前生效的一组；旧版单模型键仍兼容
# 国内网络使用 Docker 时，可设置 REPOPILOT_SANDBOX_IMAGE_REGISTRY=docker.m.daocloud.io
```

```bash
# 运行一次生成（在契约确认与交付确认处交互审批）
repopilot run "做一个学生信息管理系统，包含登录、学生增删改查和分页筛选"

# 跳过人工审批（自动化 / 评测）
repopilot run "做一个图书管理系统，包含图书的增删改查、分页和按书名搜索" --auto-approve

# 使用 Spring Boot 后端技术栈（默认仍为 fastapi）
repopilot run "做一个学生信息管理系统，包含登录、学生增删改查、分页和按姓名搜索" --backend-stack springboot --auto-approve

# 审批点被中止或进程退出后，从 SQLite Checkpointer 恢复
repopilot resume <run_id>

# 对已交付项目执行增量修订（隔离工作区开发，验收通过后合并回原项目）
repopilot revise <run_id> "把学生列表页面标题改为学生信息管理，并增加一行使用说明"
repopilot revise <run_id> "给学生增加邮箱字段" --auto-approve

# 查看一次运行的状态、审批等待、Token 用量与门禁摘要
repopilot status <run_id>

# 查看一次运行的链路时间线（工具调用、门禁、审批、耗时）与失败定位摘要
repopilot trace <run_id>

# 在固定评测集上运行并输出统计
repopilot eval --limit 1
repopilot eval --task book-management
```

运行结束后，终端会打印需求计划、架构设计、API 契约、门禁结果与 Token 用量；产物位于 `workspaces/<run-id>/`。

## 产物示例

一次成功运行的工作区结构：

```text
workspaces/<run-id>/
├── .gitignore
├── run_meta.json             # run_id、原始需求、创建时间
├── project_config.json       # 目标软件技术栈配置（frontend/backend/database/api）
├── plan.json                 # Manager 输出的结构化开发计划
├── token_usage.json          # 累计 Token 用量（含 by_agent，resume 续算）
├── contract/
│   ├── openapi.json          # Architect 定义的 API 契约
│   ├── architecture.json     # 数据模型 / 接口 / 前端页面清单
│   ├── meta.json             # 契约版本与 SHA-256（冻结校验）
│   └── backend-openapi.json  # 后端实际导出的 OpenAPI（用于 diff）
├── manifests/
│   ├── frontend.json         # 前端产物清单 latest（含 run_id/attempt/契约版本）
│   ├── frontend-attempt-1.json
│   ├── backend.json
│   └── backend-attempt-1.json
├── logs/                     # 完整门禁日志（pytest / build / contract diff / api coverage）
├── backend/
│   ├── app/                  # FastAPI 应用（main / models / schemas / auth / routers）
│   ├── tests/                # Backend Agent 生成的 pytest 测试
│   └── requirements.txt
├── frontend/
│   ├── src/                  # Vue3 页面、路由、api 封装
│   ├── package.json
│   └── vite.config.js
├── events.jsonl              # 结构化事件日志（含 run_id/event_id/耗时/审批/Token/git）
├── gate_result.json          # 门禁结果、失败原因、审批记录、Token 统计
├── revisions.json            # 修订版本链：current_revision 与每次修订记录（仅修订后生成）
└── revisions/<revision_id>/  # 修订计划、门禁结果、Diff 与修订记录
```

`gate_result.json` 摘要（成功示例）：

```json
{
  "passed": true,
  "status": "done",
  "attempts": 2,
  "failure_reason": null,
  "contract_version": "v1-9c247590",
  "contract_approved": true,
  "delivery_approved": true,
  "token_usage": {
    "input_tokens": 445013,
    "output_tokens": 43531,
    "total_tokens": 488544,
    "calls": 28,
    "budget": 2000000
  },
  "frontend": {"passed": true, "build_ok": true, "api_ok": true},
  "backend": {"passed": true, "pytest_ok": true, "contract_ok": true}
}
```

工作区同时是一个 git 仓库，契约与每轮门禁结果分别提交，可直接用 `git log` / `git diff` 回溯过程。

## 评测

固定需求集位于 `evals/tasks.json`，通过标准为确定性门禁全部通过且 `status=done`。以下为 `repopilot eval --limit 1` 的真实运行结果（模型 `deepseek-flash`，Docker 沙箱）：

| 任务 | 是否交付 | 修复轮数 | 前端构建 | 接口覆盖 | 后端 pytest | 契约一致 | Token |
| --- | --- | --- | --- | --- | --- | --- | --- |
| student-management | 是 | 1 | 通过 | 通过 | 通过 | 通过 | 488544 |

汇总：成功率 1/1（100%），平均修复轮数 1.0，总 Token 488,544。完整结果保存在 `evals/results/latest.json`，运行 `repopilot eval` 可补齐其余任务。

Spring Boot 技术栈真实运行验证（模型 `deepseek-flash`，Docker 沙箱，需求：学生信息管理系统，含登录、学生增删改查、分页和按姓名搜索）：

| 后端栈 | 是否交付 | 修复轮数 | 前端构建 | 接口覆盖 | Maven 测试 | Maven 打包 | 契约一致 | Token |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| springboot | 是 | 1 | 通过 | 通过 | 通过 | 通过（生成可执行 jar） | 通过（springdoc 导出 + diff） | 891598 |

说明：首轮门禁发现生成代码对非法 JWT 未返回 401 导致 1 个测试失败，Backend Agent 按结构化反馈修复后第 2 轮通过；本次运行共 34 次模型调用。

### 上下文与 Token 优化实测（实验室管理系统，Spring Boot）

同一模糊需求“做一个实验室管理系统，包含三种查询方式”在前两次运行中被模型扩展为 36 / 48 个接口并触发 2M 预算熔断；第三次固定功能范围（19 接口 / 4 实体 / 6 页面，需求文本与基线相同但范围更明确）后首轮通过。真实结果对比：

| 运行 | 项目范围 | 结果 | Token / 调用 | 关键观察 |
| --- | --- | --- | --- | --- |
| 基线（优化前） | 25 接口 / 5 实体 / 6 页面 | done | 1,695,185 / 38 次（Backend 27） | 输入占 93.4%；无缓存统计 |
| 测试1：仅 P0 历史压缩 | 36 接口 / 5 实体 / 10 页面 | 失败（预算熔断） | 记录 1,976,419 后熔断 / 74 次 | Backend 平均每次输入 51,275 → 29,951（-41.6%）；77KB 契约被截断导致模型整文件读取 59 次 |
| 测试2：P0 + 批量写入 + 缓存 + 摘要 | 48 接口 / 6 实体 / 8 页面 | 失败（预算熔断） | 记录 1,987,166 后熔断 / 69 次 | 仍重复读取 93KB 契约 21+ 次；缓存读取 1,284,608（占输入 70.4%）；`write_files` 批量调用 23 次 |
| 测试3：最终版（增加整文件读取守卫） | 19 接口 / 4 实体 / 6 页面 | **done（首轮通过）** | **641,693 / 30 次（Backend 16）** | 耗时 260.6s；23 个 JUnit 测试通过、契约 diff 通过、前端构建/接口覆盖通过；`cache_read=360,448`（64.0%）、`cache_miss=203,057` |

说明：
- 测试3为消除模糊需求导致的范围漂移固定了功能范围，因此总 Token 不能与基线直接绝对比较；按单接口归一化：基线约 67.8k tokens/接口 → 测试3约 33.8k tokens/接口（约 -50.2%）。
- 测试3生成工作区：`workspaces/20261225-010525-做一个实验室管理系统-包含三种查询方式-功能范围-089ec2`（已 git 忽略）。
- `cache_read_tokens` 是供应商返回的输入 Token 中的缓存命中子集，不减少原始输入 Token 计数，但通常可降低实际计费成本；预算熔断仍按原始 Token 计算。

**测试 3 交付质量运行时验收**（MySQL 8 独立库 `repopilot_acceptance` + Spring Boot jar + Vue 前端）：

- **API 功能验收 42/42 通过**：未登录/错误密码 401、`admin/admin123` 登录与 `/api/auth/me`、实验室与设备 CRUD、重复编码 400、缺必填字段 400、分页、预约 CRUD/筛选、删除 204 与删除后 404；实验室与设备的精确查询、关键字搜索、条件筛选及查询中心接口全部返回正确结果。
- **浏览器界面验收 8/8 通过**：登录、首页、实验室管理（3 行）、设备管理（3 行）、预约管理（2 行）、查询中心三种查询方式（`LAB-PHY-001` 精确匹配、`化学` 关键字、`active + capacity_min=25` 筛选）。
- 结论：Token 优化后的交付项目在确定性门禁与真实运行时均正常可用，未发现质量下降。

## 项目结构

```text
repopilot/
├── cli.py            # run / resume / revise / eval / status / trace / version 命令与审批交互
├── runner.py         # 单次 run 的公共执行逻辑（CLI 与评测共用）
├── eval_runner.py    # 评测执行与指标汇总
├── checkpoint.py     # SQLite Checkpointer 封装与恢复一致性校验
├── budget.py         # Token 用量统计、预算预留与熔断
├── costs.py          # 可选成本估算
├── config.py         # 环境变量配置
├── llm.py            # OpenAI 兼容模型接入
├── status.py         # 运行状态查询
├── trace.py          # 链路时间线与失败定位摘要
├── project_config.py # ProjectConfig、STACK_SPECS（版本常量）、读写与摘要
├── graph/            # LangGraph 主图、修订图、State、条件边、并行分发、审批节点
├── agents/           # manager / architect / frontend / backend / springboot_prompt / context_builder
├── revision/         # Project Context Loader、隔离修订工作区、版本记录与合并回写、编排服务
├── schemas/          # 节点 I/O 模型 + protocol.py + revision.py（RevisionPlan/RevisionRecord）
├── skills/           # Skills Registry 与内置文件/搜索能力
├── gates/            # 契约 diff、前端门禁、后端门禁 facade（backend_fastapi / backend_springboot）
├── sandbox/          # subprocess / Docker 执行器（环境变量脱敏）
├── workspace/        # 工作区、git 提交、run_meta、manifest
└── events/           # 结构化事件日志
evals/
├── tasks.json        # 固定评测需求集
└── results/          # 评测结果（latest.json + 时间戳快照）
tests/                # 单元测试与集成测试
workspaces/           # 每次 run 的产物目录（已 git 忽略）
```

## 路线图

- [x] M0 骨架：CLI、Skills Registry、Manager、结构化事件日志
- [x] M1 垂直切片：Architect 契约 + Backend Agent + 测试闭环
- [x] M2 并行生成：Send 并行 + Frontend Agent + 工作区 git 化
- [x] M3 闭环：门禁、失败回退、预算熔断、Docker 沙箱、Checkpointer、人工审批
- [x] M4 可信：评测集、成本统计、文档与演示
- [x] 架构优化：协议统一、上下文与成本控制、trace/审计、审批幂等、subprocess 安全开关
- [x] Revision 增量修订：结构化 RevisionPlan、隔离修订工作区、契约版本递增与重新审批、双门禁回归、验收后合并与 `revisions.json` 版本链
- [x] Spring Boot 技术栈：ProjectConfig、Spring Boot + MyBatis-Plus 生成规范、Maven 离线沙箱、springdoc 契约导出与 Maven 门禁（默认仍为 FastAPI，不破坏旧流程）
- [x] 上下文与 Token 优化：历史 `tool_calls` 压缩、`write_files` 批量写入、契约/架构摘要与整文件读取守卫、缓存命中统计；实验室管理系统真实对照单接口 Token 约下降 50%

## 限制

- 目标软件默认 Vue3 + Element Plus + FastAPI，可选 Spring Boot 后端；面向中小型 CRUD Web 应用，不支持多语言多框架混用。
- 门禁由确定性检查承担（pytest / 契约 diff / 前端构建 / 接口覆盖），未单独实现 Tester / Reviewer Agent。
- 不做生产部署、多语言多框架、复杂权限与报表。
- 生成代码在独立工作区与 Docker 沙箱中执行；审批点仅覆盖契约确认与交付确认；subprocess 模式仅建议在可信开发环境显式开启。
- 评测集共 4 条任务，当前真实评测只完成了 `student-management` 1 条；TaskManager 仅保留设计说明，未实现。
- Revision 每次只合并一个修订，合并前校验 `base_revision` 防止静默覆盖；不做并发分支合并、长期聊天记忆与向量库检索。
- Spring Boot 门禁使用预热的 `repopilot-sandbox-java` Docker 镜像离线执行 Maven（`mvn -o`；首次使用会自动构建镜像，构建阶段需要网络下载依赖）；测试容器保留默认网络接口（MyBatis-Plus 3.5.7 在 `--network none` 下初始化会失败），依赖解析仍为离线。subprocess 模式需本机安装 Maven。运行时配置 MySQL，门禁测试使用 H2（MySQL 兼容模式），不自动启动 MySQL 容器；Revision 中不允许更换技术栈。

## License

[MIT](LICENSE)
