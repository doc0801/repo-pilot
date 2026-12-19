# RepoPilot 架构完善实施报告（阶段 1–5）

> 说明：本文档是阶段 1–5 完成时的历史快照，其中 Token 数字为当时真实运行记录；最新优化结果与成本波动说明见 [OPTIMIZATION_REPORT.md](OPTIMIZATION_REPORT.md)。
> 用途：提交给外部评审（GPT）做最终审查。
> 基线：M4 已完成（4 个 Agent + 契约/交付审批 + 确定性门禁 + SQLite Checkpointer + Docker 沙箱 + 评测集）。
> 本次改造严格按《多 Agent 软件开发平台_架构完善与实施任务书》分 5 个阶段落地，未推倒重写主流程。

---

## 0. 审查入口

建议优先阅读以下文件：

| 关注点 | 文件 |
| --- | --- |
| 协议模型 | `repopilot/schemas/protocol.py` |
| State 定义 | `repopilot/graph/state.py` |
| 主图、Send、审批、路由 | `repopilot/graph/main.py` |
| 上下文构建 | `repopilot/agents/context_builder.py` |
| 工具边界 | `repopilot/skills/registry.py`、`repopilot/skills/builtin.py` |
| 产物 manifest | `repopilot/workspace/manifest.py` |
| 结构化门禁 | `repopilot/gates/backend.py`、`repopilot/gates/frontend.py` |
| 预算与事件 | `repopilot/budget.py`、`repopilot/events/logger.py` |
| 恢复校验与状态查询 | `repopilot/checkpoint.py`、`repopilot/status.py` |
| 沙箱环境脱敏 | `repopilot/sandbox/executor.py` |
| CLI | `repopilot/cli.py` |
| 公共执行逻辑 | `repopilot/runner.py` |

复现命令（Windows PowerShell，已激活 `.venv`）：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check repopilot tests
.\.venv\Scripts\repopilot.exe status <run_id>
.\.venv\Scripts\repopilot.exe eval --limit 1
```

---

## 1. 总体改动一览

### 新增文件

- `repopilot/schemas/protocol.py`：`AgentPayload`、`GateFeedback`、`ApprovalDecision`、`ArtifactRef`、`ArtifactManifest`
- `repopilot/agents/context_builder.py`：统一上下文构建与裁剪
- `repopilot/workspace/manifest.py`：产物清单与 SHA-256 校验
- `repopilot/status.py`：运行状态聚合查询
- `tests/test_protocol.py`、`tests/test_context_builder.py`、`tests/test_manifest.py`、`tests/test_observability.py`

### 修改文件

`graph/state.py`、`graph/main.py`、`agents/base.py`、`agents/manager.py`、`agents/architect.py`、`agents/frontend.py`、`agents/backend.py`、`agents/tool_agent.py`、`skills/registry.py`、`skills/builtin.py`、`gates/backend.py`、`gates/frontend.py`、`budget.py`、`events/logger.py`、`checkpoint.py`、`workspace/manager.py`、`workspace/__init__.py`、`sandbox/executor.py`、`runner.py`、`cli.py`、`PLAN.md`、`README.md`，以及多个测试文件。

---

## 2. 阶段 1：通信协议与 State 增强

### 2.1 协议模型（`schemas/protocol.py`）

- `ArtifactRef`：`path`、`sha256`、`size_bytes`、`producer`、`version`
- `ArtifactManifest`：`producer`、`version`、`created_at`、`files: list[ArtifactRef]`
- `GateFeedback`：`gate_name`、`passed`、`failure_code`、`summary`、`affected_files`、`failed_checks`、`reproduction`、`log_ref`、`contract_version`、`attempt`
- `ApprovalDecision`：`approved`、`comment`、`reviewer`、`decided_at`、`decision_id`
- `AgentPayload`：`run_id`、`task_id`、`source_agent`、`target_agent`、`schema_version`、`payload_type`、`payload`、`artifact_refs`、`attempt`、`created_at`

### 2.2 Send payload 封装

- `after_contract_approval` 和 `route_after_gate` 通过 `_worker_payload()` 生成 `AgentPayload.model_dump()`，字段包含 `run_id`、`task_id`（如 `frontend.generate`）、`source_agent="architect"`、`target_agent`、`payload_type="generation_request"`、`payload={contract, architecture, plan, contract_version, contract_hash}`、`artifact_refs=[contract/openapi.json]`、`attempt`
- **实现细节/取舍**：`feedback`（`GateResult` / `FrontendGateResult` dataclass）作为 Send payload 的独立键 `feedback` 放在 envelope 之外。原因是 Pydantic `model_dump()` 会把 `Any` 字段中的 dataclass 转成 dict，导致 Agent 侧无法按对象属性读取反馈。节点侧先校验 envelope，再单独取 `feedback`。
- `frontend_node` / `backend_node` 对 envelope 做 `AgentPayload.model_validate` 后再执行生成

### 2.3 State 新增字段（`graph/state.py`）

- 契约：`contract_version`、`contract_hash`
- 审批：`contract_approval`、`delivery_approval`（保留原 `contract_approved` / `delivery_approved` 布尔字段兼容）
- 产物：`frontend_manifest`、`backend_manifest`
- 观测：`token_usage`（字段已预留）
- 原有字段保持语义：`plan/architecture/contract` 为可序列化 dict；前后端结果与门禁各自独立字段

### 2.4 契约版本与哈希

- `architect_node` 在 `architect.design()` 写出 `contract/openapi.json` 后，计算文件字节 SHA-256，生成 `contract_version = "v1-<hash前8位>"`，写入 `contract/meta.json`（`version`、`sha256`、`created_at`），并写回 State

### 2.5 审批记录

- 审批节点用 `_normalize_decision()` 兼容 bool 与 dict 两种 resume 值，统一生成 `ApprovalDecision`
- State 保存完整审批记录（含 `comment`、`reviewer`、`decided_at`、`decision_id`），并写入 `events.jsonl`
- CLI `_ask_approval` 返回 dict：批准时 `{"approved": true, "reviewer": "cli-user"}`；拒绝时通过 `typer.prompt` 收集可选原因
- `auto_approve` 路径也会生成 `reviewer="auto-approve"` 的审批记录

### 2.6 run_id 与 run_meta

- `workspace/manager.py`：`run_id = 时间戳-slug-6位随机hex`，与 workspace 目录名一致；写入 `run_meta.json`（`run_id`、`requirement`、`created_at`）
- 新增 `read_run_meta()`；`thread_id` 继续使用 `run_id`（= workspace 目录名）

---

## 3. 阶段 2：上下文管理与工具边界

### 3.1 ContextBuilder（`agents/context_builder.py`）

- `build_manager_messages(system_prompt, requirement)` → `[("system", ...), ("human", ...)]`（保持原有 tuple 格式以兼容现有测试/模型调用）
- `build_architect_messages(system_prompt, plan, feedback=None)` → `SystemMessage` + 计划 JSON + 可选反馈消息
- `build_validation_feedback(problems)` → 校验问题反馈消息
- `build_worker_messages(system_prompt, task_intro, architecture, contract, feedback_text=None, contract_path=...)` → System + Human（架构 JSON + 契约 JSON + 可选反馈）
- `_dump_contract`：契约 JSON 超过 `max_contract_json_chars`（默认 40000）时截断并提示完整契约路径
- `format_backend_feedback` / `format_frontend_feedback`：优先注入结构化 `GateFeedback` 字段（failure_code、summary、affected_files、reproduction、log_ref），再附原有输出尾部
- `truncate_tool_output`：工具输出超过 `max_tool_output_chars`（默认 8000）截断并附提示

### 3.2 Agent 重构

- `BaseAgent` 持有 `context_builder`
- Manager/Architect/Frontend/Backend 全部改用 `self.context_builder`，移除了各自的 prompt 拼接与 `_build_prompt`
- 重试仍为全新 messages，只注入本次反馈，不累积上一轮工具历史

### 3.3 工具边界

- `skills/registry.py`：`SkillRegistry` 新增 `write_prefixes` 与 `ensure_write_allowed(target)`；写入路径不在允许的一级目录内抛 `SkillError`
- `skills/builtin.py`
  - `ReadFileArgs` 增加 `start_line`、`end_line`；单次读取上限 `MAX_READ_CHARS = 20000`，超限截断并提示分段读取
  - `WriteFileArgs` 上限 `MAX_WRITE_CHARS = 200000`
  - `_write_file` 在写入前调用 `registry.ensure_write_allowed`
- `runner.build_runtime`：Frontend 使用 `write_prefixes=("frontend",)` 的 registry，Backend 使用 `write_prefixes=("backend",)` 的 registry；读取仍允许整个工作区（可读契约与对方目录）

---

## 4. 阶段 3：产物一致性与结构化门禁

### 4.1 Manifest（`workspace/manifest.py`）

- `build_manifest(workspace, subdir, producer, version="")`：递归扫描子目录，排除 `.git`、`node_modules`、`dist`、`__pycache__`、`.pytest_cache`、`.venv` 与 `.pyc/.pyo/.db/.sqlite3`，生成 `manifests/<producer>.json` 并返回相对路径
- `verify_manifest(workspace, manifest_ref)`：校验 manifest 存在、可解析、每个文件存在且 SHA-256 一致，返回问题列表
- `graph/main.py`：Frontend/Backend 节点在生成后调用 `build_manifest`，写入 `frontend_manifest` / `backend_manifest`

### 4.2 门禁执行顺序与失败码

`BackendGate.run(attempt=..., expected_contract_hash=..., manifest_path=...)` 顺序：

1. manifest 校验（若提供）→ `ARTIFACT_HASH_MISMATCH` / `MISSING_ARTIFACT`
2. 契约文件存在性与冻结哈希 → `MISSING_ARTIFACT` / `CONTRACT_VERSION_MISMATCH`
3. 后端 `app/main.py` 存在性 → `MISSING_ARTIFACT`
4. 导出 OpenAPI → `OPENAPI_EXPORT_FAILED`
5. 契约 diff → `CONTRACT_MISMATCH`（差异写入 `logs/contract-diff.json`）
6. pytest → `TEST_FAILED`（输出写入 `logs/backend-pytest.log`）

`FrontendGate.run(...)` 顺序：

1. manifest 校验
2. 契约存在性与冻结哈希
3. `frontend/package.json` / `src` 存在性
4. `npm install` → `INSTALL_FAILED`（`logs/frontend-install.log`）
5. `npm run build` → `BUILD_FAILED`（`logs/frontend-build.log`）
6. 接口调用覆盖 → `API_COVERAGE_MISMATCH`（`logs/frontend-api-coverage.json`）

两个门禁均输出 `feedback: GateFeedback`，同时保留原字段（`pytest_ok`、`contract_ok`、`contract_problems`、`pytest_output`、`build_ok`、`api_ok`、`api_problems`、`build_output` 等）兼容现有调用与测试。

### 4.3 图上的门禁处理

- `gate_node` 将 `attempt`、`contract_hash`、`manifest_path` 传给门禁
- 若任一门的 `feedback.failure_code == "CONTRACT_VERSION_MISMATCH"`：直接 `status=failed, failure_reason=contract_version_mismatch`，不再回退前后端重试
- 已通过一侧的门禁结果继续复用，不重跑

---

## 5. 阶段 4：恢复一致性、预算持久化与可观测性

### 5.1 TokenTracker（`budget.py`）

- 新增字段：`usage_path`、`by_agent`、`usage_missing`
- 初始化时若 `usage_path` 存在则加载历史用量（支持 resume 续算预算）
- `record(node, input, output, duration_ms=None)`：
  - 累计总量、`by_agent`、`calls`
  - 若 `input==output==0` 记录 `usage_missing += 1` 并写 `usage_missing` 事件（不伪造估算）
  - 每次记录后持久化 `workspace/token_usage.json`
  - 超过预算抛 `BudgetExceededError`
- 新增 `check_budget()`：模型调用前检查 `total_tokens >= budget` 即熔断
- `snapshot()` 包含 `by_agent` 与 `usage_missing`
- `runner.build_runtime` 传入 `usage_path=workspace / "token_usage.json"`

### 5.2 Agent 调用前后

- Manager / Architect / ToolLoopAgent：调用模型前 `_check_budget()`；调用后计时并通过 `_record_usage(..., duration_ms=...)` 记录
- `BaseAgent` 增加 `_check_budget()` 与 `_record_usage(message, duration_ms=...)`

### 5.3 EventLogger（`events/logger.py`）

- `EventLogger(path, *, echo=True, run_id="")`
- 每条事件包含：`event_id`（uuid前缀-序号）、`timestamp`（UTC ISO 毫秒）、`run_id`、`ts`（保留兼容）、`node`、`event`、payload
- CLI run/resume、runner.run_requirement 均传入 `run_id=workspace.name`

### 5.4 Resume 一致性校验（`checkpoint.py`）

新增 `validate_resume(workspace, state) -> list[str]`：

- `run_meta.json` 存在，`run_id` 与 checkpoint 一致且与 workspace 目录名一致
- 若 State 有 `contract_hash`：`contract/openapi.json` 存在且 SHA-256 一致
- 若 State 有 `frontend_manifest` / `backend_manifest`：`verify_manifest` 通过

CLI `resume` 在 `snapshot` 有待审批中断后调用 `validate_resume`，不一致直接打印问题并退出。

### 5.5 `repopilot status <run_id>`（`status.py` + `cli.py`）

- `collect_status(settings, run_id, include_checkpoint=True)` 聚合：
  - `run_meta.json`、`plan.json`、`gate_result.json`、`token_usage.json`、`events.jsonl` 行数
  - 通过 `graph.get_state` 读取 checkpoint：`pending_approval`（`contract_approval` / `delivery_approval`）、`next_nodes`、State 中的 `status` / `failure_reason` / `attempts` / `contract_version`
- CLI 打印主状态表与按 Agent 的 Token 表

---

## 6. 阶段 5：安全、测试与文档

### 6.1 安全收口

- `sandbox/executor.py`：`SubprocessExecutor._build_env(cwd)` 过滤所有 `REPOPILOT_*` 环境变量（含模型 API Key），只保留运行必需变量，再设置 `PYTHONPATH` 与 `PYTHONUTF8`
- Docker 模式此前已限制：`--cpus 2`、`--memory 1g/2g`、`--pids-limit 256`、`--cap-drop ALL`、`--security-opt no-new-privileges`、测试/构建阶段 `--network none`、工作区只挂载 `/workspace`；命令由门禁代码固定构造，模型无法自由执行任意 shell

### 6.2 测试补齐与 T01–T14 对应

| 编号 | 场景 | 覆盖方式 |
| --- | --- | --- |
| T01 | 正常端到端 | 真实 `repopilot eval --limit 1` 交付成功；`test_workflow::test_parallel_generation_and_git_commits` |
| T02 | 契约审批拒绝 | `test_approval::test_contract_rejected`、`test_approval_records_comment_and_reviewer` |
| T03 | 交付审批拒绝 | `test_approval::test_delivery_rejected` |
| T04 | 仅前端失败 | `test_workflow::test_retry_only_failed_side` |
| T05 | 仅后端失败 | `test_workflow::test_retry_only_backend_side`（新增） |
| T06 | 双侧失败 | `test_workflow::test_both_sides_fail_and_retry`（新增） |
| T07 | 契约不一致 | `test_contract` diff 测试、`test_backend_gate` 契约失败/哈希不一致测试 |
| T08 | 重试耗尽 | `test_workflow::test_fails_after_max_attempts`、`test_global_max_rounds_limit` |
| T09 | Token 超限 | `test_budget`、`test_observability::test_token_tracker_check_budget_before_call` |
| T10 | 审批暂停后恢复 | `test_approval::test_contract_and_delivery_approval`、`test_resume_with_new_graph_instance` |
| T11 | Workspace 缺失/哈希不符 | `test_manifest`、`test_observability::test_validate_resume_detects_inconsistency`、门禁 manifest 测试 |
| T12 | 并发 run 隔离 | `test_workflow::test_concurrent_runs_isolated`（新增） |
| T13 | 路径穿越 | `test_skills::test_path_traversal_blocked`、写入前缀测试 |
| T14 | 超大工具输出 | `test_context_builder::test_tool_loop_truncates_large_tool_output`、`test_skills::test_read_file_truncates_large_content`、门禁日志文件测试 |

### 6.3 文档

- `PLAN.md` 新增第 14 节（通信协议、上下文、产物一致性、恢复/预算/可观测性）
- `README.md` 更新核心特性、`status` 命令、产物示例（run_meta/token_usage/manifests/logs）、项目结构与最新真实评测数据

---

## 7. 测试与真实验证结果

### 7.1 自动化测试

```text
pytest -q                          → 77 passed in 86.18s
ruff check repopilot tests         → All checks passed!
```

### 7.2 真实模型验证（阶段 5 完成后执行）

命令：`repopilot eval --limit 1`（模型 `deepseek-flash`，Docker 沙箱，`auto_approve`）

- 任务：`student-management`（学生信息管理系统）
- 结果：交付成功，`status=done`，门禁 2 轮通过（修复轮数 1），耗时 180.38s
- Token：总 796,971（input 740,514 / output 56,457 / 41 次调用 / 预算 2,000,000 / `usage_missing=0`）
- 按 Agent：manager 1,584（1 次）、architect 8,296（1 次）、frontend 67,328（6 次）、backend 719,763（33 次）
- 契约版本：`v1-fbf3433e`
- 工作区确认生成：`run_meta.json`、`token_usage.json`、`manifests/frontend.json`、`manifests/backend.json`、`logs/backend-pytest.log`、`logs/contract-diff.json`、`events.jsonl`、`gate_result.json`
- 评测结果写入 `evals/results/latest.json` 与时间戳快照；README 评测表已更新

说明：阶段 1–4 完成后未再执行真实模型交互式审批/`resume`（人工输入）流程；该链路由 `test_approval` 的单元测试（含 SQLite 重启恢复）覆盖。阶段 4 之前曾用真实模型跑通过“中断审批 → 跨进程 `resume` 批准 → 交付成功”（备忘录系统），但当时尚无阶段 1–4 的协议/manifest/校验改动。

---

## 8. 明确的设计取舍（未采纳项）

1. **契约哈希不一致不自动回 Architect 重写**：直接 `failed / contract_version_mismatch`，避免第二套审批状态机；正常流程契约只在 Architect 生成一次。
2. **不做 attempt 专属目录快照**：重试覆盖写文件，每轮 gate 后有 git commit 可回溯，manifest 可校验。
3. **不引入消息队列/事件总线**：State + Send + Workspace + events.jsonl 已满足单进程工作流。
4. **不做多进程 SQLite 并发优化**：当前为单进程 CLI；并发隔离通过 `run_id`/`thread_id` 与独立 workspace 保证。
5. **旧工作区不兼容 `resume` 校验**：阶段 1–4 之前生成的工作区没有 `run_meta.json`/manifest，`validate_resume` 会拒绝，属于预期。

---

## 9. 建议评审重点关注的问题

1. **Send payload 结构**：`AgentPayload` envelope 与 `feedback` 独立键并存是否可接受？是否应把 `GateFeedback` 也放入 envelope 并统一序列化（需要调整反馈对象类型）？
2. **Checkpoint 序列化**：`GateResult` / `FrontendGateResult` dataclass 通过 `JsonPlusSerializer(allowed_msgpack_modules=...)` 白名单反序列化；是否应改为纯 dict 彻底规避未来版本兼容风险？
3. **门禁失败路由**：当前契约哈希不一致直接失败；`CONTRACT_MISMATCH`（实现与契约不一致）仍归因 Backend。是否足以满足“契约本身错误应回 Architect”的要求？
4. **上下文裁剪**：当前按字符数截断（契约 JSON 40000、工具输出 8000、read_file 20000），未按 token 计算；是否需要在后续接入 tokenizer？
5. **Token 预算**：`check_budget` 在调用前检查 `total >= budget`，调用后按真实 usage 更新；是否需要在调用前预留本次最大输出 token 的估算？
6. **审批节点重跑**：`interrupt` 恢复时审批节点会从头执行，`approval_required` 事件会重复写入 `events.jsonl`；目前不影响业务状态，是否需要去重？
7. **`run_id` 与 workspace 名称一致**：加了 6 位随机后缀保证唯一性，`resume` 以目录名为 run_id；是否还需要独立的 run 索引表？
8. **测试覆盖**：真实模型只跑了 1 条评测；最终代码上未重跑真实交互式 `resume`；并发隔离测试使用假 Agent + 共享 SQLite 文件。是否需要补真实全量 4 条评测与真实 CLI resume？
9. **安全边界**：SubprocessExecutor 已脱敏环境变量，但仍直接在宿主机执行生成代码（仅 Docker 模式隔离）；是否要求 subprocess 模式也禁用或加更严格限制？

---

## 10. 当前仓库状态

- 工作目录：`C:\Users\liuyu\Desktop\repo pilot`
- 根目录尚未 `git init` / 提交；`workspaces/` 在根 `.gitignore` 中忽略
- 依赖：Python 3.13.1、venv `.venv`、LangGraph 1.3.3、langgraph-checkpoint-sqlite 3.2.0、langchain-openai 1.8.10、FastAPI、SQLAlchemy、GitPython、pytest、ruff 等
- 最新真实运行工作区：`workspaces/20261220-014517-做一个学生信息管理系统-包含登录-学生增删改查--99c30a/`
