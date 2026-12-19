# RepoPilot 下一阶段架构优化报告（最终版）

对应任务：通信与任务可靠性（阶段一）、上下文与成本控制（阶段二）、轻量 trace 与 Skill 审计（P2/P3）；TaskManager 经确认未实现；Git 提交由用户统一执行。

## 一、已实现

### 阶段一：通信与任务可靠性

1. **统一协议**：`GateFeedback` 放入 `AgentPayload.payload["feedback"]`；`GateFeedback` 增加 `details`；`ApprovalDecision` 增加 `approval_id`；`ArtifactManifest` 增加 `run_id/attempt/contract_version`
2. **关联校验**：`_validate_worker_envelope` 校验协议版本、目标 Agent、`task_id`、`run_id`、`attempt`、`artifact_refs` 与契约哈希
3. **审批幂等**：确定性 `approval_id = "{run_id}:{kind}"`；`EventLogger.emit_unique` 基于文件 `dedup_key` 去重，恢复重跑不重复写事件
4. **Manifest 关联**：写入 `manifests/<producer>-attempt-<n>.json` + latest；Gate 校验 run_id/attempt/contract_version，新增 `ARTIFACT_VERSION_MISMATCH`
5. **安全开关**：`REPOPILOT_ALLOW_SUBPROCESS` 默认 false，未显式允许时拒绝 subprocess 模式；`SubprocessExecutor` 继续过滤全部 `REPOPILOT_*` 环境变量

### 阶段二：上下文与成本控制

1. `ContextBuilder`：token 估算、优先级裁剪（`max_context_tokens=16000`）、契约/架构摘要退化、工具输出上限 14000、`read_file` 上限 12000
2. 工具历史压缩 `trim_tool_history(keep_recent=8)`（较早 ToolMessage 替换为占位）；重复工具调用超过 5 次返回错误提示
3. `TokenTracker`：`RLock` 线程安全、`reserve/release` 调用前预留 + `record(reserved=...)` 结算、`max_output_tokens`（默认 4096）、`token_usage.json` 原子写入
4. **Manager 结构化输出重试**：真实评测中出现一次模型返回非法 JSON，`ManagerAgent.plan` 增加最多 3 次解析重试（反馈要求仅返回合法 JSON，不要 Markdown 代码块）

### P2：轻量链路追踪

- 新增 `repopilot/trace.py` 与 `repopilot trace <run_id> [--limit N]`：从 `events.jsonl` 重建时间线（工具调用/结果、LLM 用量、门禁、审批、git commit、运行状态），失败时输出定位摘要（失败原因、前后端门禁问题、日志目录）

### P3：安全审计与测试

- `ToolLoopAgent` 增加 `tool_call` / `tool_result` 审计事件：包含 `level`（权限级别）、`ok`、`duration_ms`、`chars`
- 新增 symlink 越界测试（Windows 无权限创建 symlink 时自动 skip）
- 新增 `tests/test_trace.py`、`test_context_builder` 相关测试、`test_observability` 预算预留/并发测试

### 未实现（经确认跳过）

- 阶段三轻量 TaskManager
- P1 的“紧凑架构摘要 + 激进历史裁剪”实验：真实运行显示会导致 Backend 反复读取/重写（最高 60 步失败）或 Token 波动增大，**已回退为完整契约 + 完整架构 JSON 注入 + keep_recent=8**，保留已验证可靠的配置

## 二、已通过自动化测试

```text
.\.venv\Scripts\python.exe -m pytest -q                    → 89 passed, 1 skipped in 91.78s
.\.venv\Scripts\python.exe -m ruff check repopilot tests   → All checks passed!
```

覆盖：预算预留/结算/并发、`ensure_sandbox_allowed`、审批事件去重、Manifest 关联、上下文预算/历史压缩、协议字段、trace 时间线、T05/T06/T12、路径穿越与 symlink 越界（symlink 在无权限环境 skip）。

## 三、已通过真实模型验证

最终代码执行 `repopilot eval --limit 1`（`deepseek-flash`，Docker 沙箱，auto_approve）：

- 任务：`student-management`，交付成功，`status=done`，门禁 2 轮通过（修复轮数 1），耗时 134.47s
- Token：488,544（input 445,013 / output 43,531 / 28 次调用 / 预算 2,000,000 / `usage_missing=0`）
- 按 Agent：manager 1,945（1 次）、architect 8,494（1 次）、frontend 51,384（4 次）、backend 426,721（22 次）
- 契约版本：`v1-9c247590`
- 工作区：`workspaces/20261220-025137-做一个学生信息管理系统-包含登录-学生增删改查--167b82/`
- 与优化前（796,971 / 180.38s）相比：Token -39%，耗时 -25%，修复轮数不变（1），交付成功

**关于成本数据的诚实说明**：同一任务在多次真实运行中，Backend 工具调用次数在 20–43 次之间波动（模型行为随机性），总 Token 在 **429,062 ~ 743,190** 之间变化（成功运行）。当前可靠配置下的最新一次为 488,544。P1 尝试的紧凑摘要配置并未带来稳定收益且出现过失败，因此已回退；成本控制机制（预算预留/熔断、历史压缩、重复调用保护、工具输出上限）本身已通过测试与运行验证。

## 四、尚未验证

1. TaskManager：未实现
2. 全量 4 条评测：仅真实跑了 `student-management` 1 条
3. 最终代码上的真实交互式审批 / 跨进程 `resume`：由 `test_approval` 自动化测试覆盖，未再用真实模型人工输入重跑
4. 两个真实模型 run 并发执行：并发隔离测试使用假 Agent + 共享 SQLite
5. 显式允许 subprocess 后的真实运行：仅单元测试；真实评测均走 Docker
6. 真实模型跑到 Token 预算耗尽：预算熔断仅单元测试覆盖
7. symlink 越界测试：当前 Windows 环境无 symlink 权限，测试被 skip；代码逻辑仍通过 `resolve()` + `is_relative_to` 拦截
