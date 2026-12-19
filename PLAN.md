# RepoPilot 实施方案（定稿）

> 本文档是 RepoPilot 的开发蓝图与范围约定。实现过程中如需偏离，先改本文档再改代码。

## 1. 定位

输入一句自然语言需求，RepoPilot 以「契约先行、前后端并行、门禁兜底」的方式，产出一个**可运行、测试通过**的 Vue3 + FastAPI CRUD 应用，并给出完整的过程证据：接口契约、Git Diff、测试报告、事件日志。

项目的重点不是「调用一次大模型生成代码」，而是：多 Agent 分工协作、工作流编排、能力（Skills）管理、确定性验证、失败反馈与工程化交付。

## 2. 两套系统

| 对象 | 职责 | 技术栈 |
| --- | --- | --- |
| RepoPilot 平台 | 接收需求、调度 Agent、管理 Skills、保存任务状态、输出执行事件 | Python、LangGraph、FastAPI、Pydantic v2、SQLite（后续 PostgreSQL） |
| 生成的软件 | 由 Agent 实际生成并交付的业务应用 | Vue3 + Vite + Element Plus、FastAPI、SQLAlchemy、MySQL、JWT、Pytest、Docker Compose |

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
| 目标软件 | Vue3 + Vite + Element Plus、FastAPI、SQLAlchemy、MySQL、JWT |
| 测试与检查 | Pytest、httpx、ruff、eslint、npm build |
| 隔离与交付 | Docker、Docker Compose、GitPython |

## 14. 架构增强（M4 之后落地）

在保留主流程的前提下，补齐了通信协议、上下文、产物一致性与可观测性：

### 14.1 通信协议

- `schemas/protocol.py` 定义 `AgentPayload`、`GateFeedback`、`ApprovalDecision`、`ArtifactRef`、`ArtifactManifest`
- `Send` 的 payload 使用 `AgentPayload` 封装（`run_id`、`task_id`、`source_agent`、`target_agent`、`payload_type`、`payload`、`artifact_refs`、`attempt`）；`feedback` 作为独立键保留门禁对象
- 审批结果统一为 `ApprovalDecision`（`approved`、`comment`、`reviewer`、`decided_at`、`decision_id`），写入 State 与事件日志

### 14.2 上下文管理

- `agents/context_builder.py` 统一构建 Manager/Architect/Worker messages，负责契约 JSON 大小控制与重试反馈格式化
- 工具输出截断到 8000 字符；`read_file` 支持 `start_line/end_line` 与 20000 字符上限；`write_file` 上限 200000 字符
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
