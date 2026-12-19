# RepoPilot 架构审计报告（优化前）

审计范围：M4 + 阶段 1–5 完成后的代码，重点检查通信协议、并行写入、Token 预算、上下文裁剪、Manifest、Checkpoint 幂等、审批事件与执行安全边界。

## 问题清单

| # | 问题 | 代码位置 | 风险 | 处理 |
| --- | --- | --- | --- | --- |
| 1 | `feedback` 以 dataclass 放在 Send payload 顶层，与 `AgentPayload` 协议分离；Checkpoint 依赖 `allowed_msgpack_modules` 白名单 | `graph/main.py`、`checkpoint.py` | 中 | 反馈统一为 `GateFeedback` 并放入 `AgentPayload.payload["feedback"]`，节点校验后还原；State 中的门禁结果 dataclass 保留以兼容现有 CLI/测试（后续可继续迁移） |
| 2 | Send payload 未校验 `run_id` / `task_id` / `attempt` / `schema_version` 与节点目标 | `graph/main.py` | 中 | 新增 `_validate_worker_envelope`：校验目标、task_id、协议版本、attempt、run_id、契约引用哈希一致 |
| 3 | `TokenTracker` 无锁，并行分支共享实例时 `record/check_budget/_persist` 存在竞态；预算只在调用后计量 | `budget.py`、`agents/base.py` | 高 | 增加 `RLock`；新增 `reserve/release` 调用前预留；`record(reserved=...)` 结算；`token_usage.json` 原子写入 |
| 4 | 上下文只按字符数裁剪，完整契约 JSON + 架构 JSON 每轮注入，工具历史无限增长；最近真实评测 backend 消耗 719,763 / 796,971 tokens（90%） | `agents/context_builder.py`、`agents/tool_agent.py` | 高（成本） | 增加 token 估算与优先级裁剪；契约/架构改为紧凑摘要（完整文件按需读取）；工具输出上限 4000 字符；较早工具输出压缩为占位；重试只注入最新 `GateFeedback` |
| 5 | Manifest 缺少 `run_id` / `attempt` / `contract_version`，重试覆盖同一文件 | `workspace/manifest.py` | 中 | `ArtifactManifest` 增加关联字段；写入 `manifests/<producer>-attempt-<n>.json` 并更新 latest；Gate 校验关联字段，不一致返回 `ARTIFACT_VERSION_MISMATCH` |
| 6 | 审批节点恢复时从头执行，`approval_required` 事件重复写入 | `graph/main.py`、`events/logger.py` | 低 | 确定性 `approval_id`；`EventLogger.emit_unique` 基于文件已有 `dedup_key` 去重（支持跨进程恢复） |
| 7 | subprocess 模式在宿主机执行生成代码，虽已清理 `REPOPILOT_*` 环境变量但权限不受限 | `sandbox/executor.py`、`runner.py`、`cli.py` | 中高 | 新增 `REPOPILOT_ALLOW_SUBPROCESS`（默认 false）；未显式允许时拒绝 subprocess 模式并提示使用 docker |
| 8 | State 并行写入 | `graph/state.py`、`graph/main.py` | 已控制 | 前后端字段独立、无共享写 key；已有 `test_concurrent_runs_isolated` 覆盖，无需 Reducer |
| 9 | Checkpoint 恢复一致性 | `checkpoint.py`、`cli.py` | 已控制 | `validate_resume` 校验 run_id、契约哈希、manifest；补充审批事件去重测试 |
| 10 | 轻量 TaskManager | 无 | 低（设计项） | 本次不实现：LangGraph 已负责任务编排与状态，当前 State/events/gate_result 足以审计；保留后续按需设计 |

## 阶段划分

- 阶段一：协议统一、关联校验、审批事件幂等、Manifest 关联、subprocess 安全开关
- 阶段二：ContextBuilder token 估算与优先级、契约/架构摘要、工具历史压缩、Token 预算预留与并发安全
- 阶段三（TaskManager）：暂不实现
- 验证：pytest 全量、ruff、并发/恢复/幂等/预算/Manifest 测试，以及真实模型 `eval --limit 1` Token 对比
