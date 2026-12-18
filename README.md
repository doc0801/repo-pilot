# RepoPilot

> 基于 LangGraph 的多智能体软件研发协作平台：用一句自然语言需求，产出一个可运行、测试通过的 Vue3 + FastAPI 应用。

<!-- TODO: 一句话卖点 + 一张演示截图或终端录屏 -->

## 这是什么

RepoPilot 模拟一个小型研发团队：Manager 拆解需求，Architect 先定义接口契约，Frontend Agent 与 Backend Agent 并行开发，Tester 与确定性门禁负责验证，失败按规则回退修复。

它要解决的不是「生成一段代码」，而是**多个 Agent 如何在统一契约下协作，并把结果验证到可交付**。

## 核心特性

- **契约先行**：Architect 输出机器可校验的 OpenAPI 3.1 契约，前后端基于同一份契约并行开发。
- **并行编排**：LangGraph `Send` 分发前后端任务，汇合后统一验证。
- **确定性门禁**：接口契约 diff、pytest、前端构建、静态检查全部由工具判定，不依赖 LLM 判断。
- **失败可回退**：按问题类型路由回对应 Agent，带重试上限与预算熔断。
- **过程可追溯**：每次 run 独立工作区 + git 提交，产出 Diff、测试报告与结构化事件日志。
- **能力受控**：Skills 分级注册，文件写入限定工作区，shell / docker / git 需审批或策略开关。

## 工作原理

```mermaid
flowchart TD
    A([需求输入]) --> B[Manager 拆解]
    B --> C[Architect 定契约<br/>架构 · 数据模型 · OpenAPI]
    C -->|Send 并行| D[Frontend Agent<br/>Vue3 页面与请求]
    C -->|Send 并行| E[Backend Agent<br/>FastAPI 接口与模型]
    D --> F[确定性质量门禁<br/>契约校验 · pytest · 前端构建]
    E --> F
    F -->|通过| G([通过并交付])
    F -->|失败| H{按规则回退}
    H --> D
    H --> E
    H --> C
```

详细设计见 [PLAN.md](PLAN.md)。

## 快速开始

<!-- TODO: 环境要求（Python 版本、Docker、Node） -->

```bash
# 安装
pip install -e .

# 配置模型密钥
cp .env.example .env

# 运行一次生成
repopilot run "做一个学生信息管理系统，包含登录、学生增删改查和分页筛选"

# 查看产物
cd workspaces/<run-id> && docker compose up
```

<!-- TODO: 实际命令与输出示例 -->

## 产物示例

<!-- TODO: 放一次完整 run 的目录树、测试报告、契约 diff 结果 -->

## 评测

固定需求集上的回归结果（由 `repopilot eval` 生成）：

| 需求 | 是否交付 | 契约一致 | 测试通过 | 修复轮数 | Token | 耗时 |
| --- | --- | --- | --- | --- | --- | --- |
| TODO | - | - | - | - | - | - |

<!-- TODO: 填入真实数据 -->

## 项目结构

```
repopilot/
├── graph/       # LangGraph 主图、State、条件边、并行分发
├── agents/      # manager / architect / frontend / backend / tester
├── schemas/     # 节点 I/O 的 Pydantic 模型
├── skills/      # Skills Registry 与实现
├── gates/       # 契约 diff、测试、构建、静态检查
├── workspace/   # 工作区与 git 管理
├── sandbox/     # Docker 沙箱
└── events/      # 结构化事件日志
evals/           # 评测集与运行脚本
workspaces/      # 每次 run 的产物目录
```

## 路线图

- [x] M0 骨架：CLI、Skills Registry、Manager、结构化事件日志
- [x] M1 垂直切片：Architect 契约 + Backend Agent + 测试闭环
- [x] M2 并行生成：Send 并行 + Frontend Agent + 工作区 git 化
- [ ] M3 闭环：门禁、失败回退、预算熔断、Docker 沙箱
- [ ] M4 可信：评测集、成本统计、文档与演示

## 限制

- 首版仅支持 Vue3 + FastAPI，目标为中小型 CRUD Web 应用。
- 不做生产部署，不做多语言多框架，不做复杂权限与报表。
- 生成代码在隔离工作区中执行，危险操作受策略与审批控制。

## License

[MIT](LICENSE)
