# RepoPilot 下一阶段架构优化报告

对应任务：通信与任务可靠性（阶段一）、上下文与成本控制（阶段二）；阶段三 TaskManager 经确认暂不实现；Git 提交由用户在全部完成后统一执行。

## 一、已实现

### 阶段一：通信与任务可靠性

1. **统一 AgentPayload / GateFeedback 通信协议**
   - `schemas/protocol.py`：`GateFeedback` 增加 `details`（失败详情摘要，用于重试反馈）；`ApprovalDecision` 增加 `approval_id`；`ArtifactManifest` 增加 `run_id`、`attempt`、`contract_version`
   - `graph/main.py`：Send payload 中的 `feedback` 改为 `GateFeedback.model_dump()` 放入 `AgentPayload.payload["feedback"]`；节点校验 envelope 后还原 `GateFeedback`，不再在 envelope 外挂 dataclass 反馈
2. **关联校验**
   - 新增 `_validate_worker_envelope`：校验 `schema_version==1`、`target_agent`、`task_id == "<target>.generate"`、`run_id` 非空、`attempt >= 1`、`artifact_refs` 非空且契约引用哈希与 payload `contract_hash` 一致
3. **关键操作幂等**
   - 审批 payload 增加确定性 `approval_id = "{run_id}:{kind}"`
   - `EventLogger.emit_unique(node, event, dedup_key=..., **payload)`：初始化时加载已有事件的 `dedup_key`，重复事件跳过（支持跨进程恢复）
   - 审批节点的 `approval_required` / `approval_decided` / `approval_skipped` 全部使用 `emit_unique`，恢复重跑不再重复写事件
4. **Manifest 与轮次/契约版本关联**
   - `build_manifest(..., run_id=, attempt=, contract_version=)` 写入 `manifests/<producer>-attempt-<n>.json` 并更新 `manifests/<producer>.json`
   - `verify_manifest(..., expected_run_id=, expected_attempt=, expected_contract_version=)` 校验关联字段
   - 门禁新增 `ARTIFACT_VERSION_MISMATCH`，Gate 校验 manifest 关联字段与文件哈希
5. **安全边界**
   - 新增配置 `REPOPILOT_ALLOW_SUBPROCESS`（默认 `false`）与 `ensure_sandbox_allowed`
   - `sandbox_mode=subprocess` 未显式允许时 CLI/runner 拒绝执行并提示使用 docker
   - 已有 `SubprocessExecutor` 环境变量脱敏（过滤全部 `REPOPILOT_*`）保持

### 阶段二：上下文与成本控制

1. **ContextBuilder 优化**
   - 新增 `estimate_tokens`（CJK 按 1 字符/token，其余约 4 字符/token 估算）
   - 保留字符数硬上限（工具输出 14000、契约 JSON 40000、read_file 12000）
   - `max_context_tokens=16000` 优先级裁剪：始终保留 System、任务目标、`GateFeedback`；完整契约/架构 JSON 超预算时退化为紧凑摘要/裁剪（`contract_digest` / `architecture_digest`）
   - 提示词明确“已提供完整契约与架构，不要重复读取 contract/ 文件”
2. **工具历史压缩**
   - `trim_tool_history(keep_recent=8)`：较早的 `ToolMessage` 内容替换为短占位
   - `ToolLoopAgent` 增加重复调用保护：相同 `(skill, args)` 超过 5 次返回错误提示，避免反复读取同一文件耗尽步数
3. **Token 预算预留与并发安全**
   - `TokenTracker` 增加 `threading.RLock`，保护 `check_budget/reserve/release/record/snapshot`
   - 新增 `reserve(estimated)` 调用前预留（估算输入 token + `max_output_tokens`，默认 4096）；`record(..., reserved=...)` 结算；异常时 `release`
   - `token_usage.json` 使用临时文件 + `os.replace` 原子写入
   - 各 Agent 调用模型前预留、调用后结算并记录耗时；`check_budget` 计入已预留额度
4. **Backend Token 优化结果**
   - 调优过程中发现：最初用紧凑摘要 + 4000 字符工具上限时，Backend 因读取到的契约 JSON 被截断而反复读取 `contract/openapi.json`（17 次）直至 60 步失败，Token 反而升到 1,782,487
   - 调整为“完整契约/架构注入 + 工具输出 14000 + 重复调用保护 + 历史压缩”后恢复成功
   - 最新真实评测：Backend 321,733 tokens / 20 次调用（优化前 719,763 / 33 次），全 run 429,062 tokens（优化前 796,971），耗时 106.33s（优化前 180.38s）

### 未实现（经确认暂不实现）

- 阶段三轻量 TaskManager：未新增 `schemas/task.py` / `TaskManager` 代码；原因见 `docs/AUDIT_REPORT.md` 第 10 项

## 二、已通过自动化测试

执行命令与结果：

```text
.\.venv\Scripts\python.exe -m pytest -q          → 87 passed in 91.15s
.\.venv\Scripts\python.exe -m ruff check repopilot tests → All checks passed!
```

新增/更新测试覆盖：

- `tests/test_budget.py` / `test_observability.py`：预算预留/结算、release、并发 8 线程 `record` 无丢失、预算边界、`ensure_sandbox_allowed`、`validate_resume`、`collect_status`
- `tests/test_approval.py`：审批事件去重（`test_resume_does_not_duplicate_approval_events`）、approval_id 写入、契约/交付审批拒绝、跨图实例恢复
- `tests/test_manifest.py`：manifest 的 run_id/attempt/contract_version 字段、attempt 文件快照、关联字段不一致检测
- `tests/test_context_builder.py`：token 估算、完整契约注入与预算退化、工具历史压缩、结构化 GateFeedback 格式化、工具输出截断
- `tests/test_workflow.py`：T05 仅后端失败、T06 双侧失败、T12 并发 run 隔离、架构/门禁重试
- `tests/test_protocol.py`：AgentPayload / GateFeedback / ApprovalDecision / ArtifactManifest 字段校验

说明：`test_workflow.py` 与 `test_approval.py` 使用假模型/假门禁验证图路由与 State 行为；`test_backend_gate.py`、`test_frontend_gate.py` 使用真实子进程运行最小 FastAPI 应用与 pytest。

## 三、已通过真实模型验证

命令：`repopilot eval --limit 1`（`deepseek-flash`，Docker 沙箱，auto_approve）

- 任务：`student-management`
- 结果：交付成功，`status=done`，门禁 2 轮通过（修复轮数 1），耗时 106.33s
- Token：429,062（input 390,271 / output 38,791 / 29 次调用 / 预算 2,000,000 / `usage_missing=0`）
- 按 Agent：manager 1,297（1 次）、architect 9,449（1 次）、frontend 96,583（7 次）、backend 321,733（20 次）
- 契约版本：`v1-694d509c`
- 工作区：`workspaces/20261220-022043-做一个学生信息管理系统-包含登录-学生增删改查--c9d1bc/`
- 产物包含 `run_meta.json`、`token_usage.json`、`manifests/frontend.json`、`manifests/frontend-attempt-1.json`、`manifests/backend.json`、`logs/`、`events.jsonl`（含 `dedup_key`、`approval_id`）、`gate_result.json`
- 与优化前对比（同一任务 `student-management`）：

| 指标 | 优化前 | 优化后 |
| --- | --- | --- |
| 总 Token | 796,971 | 429,062（-46%） |
| Backend Token / 调用次数 | 719,763 / 33 | 321,733 / 20 |
| 耗时 | 180.38s | 106.33s |
| 修复轮数 | 1 | 1 |
| 交付 | 是 | 是 |

## 四、尚未验证

1. **TaskManager**：未实现（经确认跳过）
2. **全量评测**：仅真实跑了 `student-management` 1 条；其余 3 条未跑
3. **真实交互式审批/跨进程 `resume`**：本轮优化后只跑了 `auto_approve` 真实评测；审批暂停/恢复由 `test_approval` 自动化测试覆盖（含 SQLite 跨实例恢复与事件去重），但未在最终代码上用真实模型 + CLI 人工输入重跑
4. **真实并发 run**：`test_concurrent_runs_isolated` 使用假 Agent + 共享 SQLite 文件验证隔离，未做两个真实模型 run 并发执行
5. **subprocess 模式真实运行**：`ensure_sandbox_allowed` 仅有单元测试；真实评测均使用 Docker 模式，未在显式允许 subprocess 后跑真实模型
6. **预算耗尽真实中断**：`BudgetExceededError` 由单元测试覆盖，未用真实模型跑到预算耗尽
