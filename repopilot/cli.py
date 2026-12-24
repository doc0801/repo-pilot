"""RepoPilot CLI 入口。"""

import json
from pathlib import Path

import click
import typer
from langgraph.types import Command
from rich.console import Console
from rich.table import Table

from repopilot import __version__
from repopilot.budget import BudgetExceededError, TokenTracker
from repopilot.checkpoint import create_checkpointer, validate_resume
from repopilot.config import Settings
from repopilot.eval_runner import load_tasks, render_markdown, run_eval
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import GateResult
from repopilot.gates.frontend import FrontendGateResult
from repopilot.llm import build_chat_model
from repopilot.project_config import build_project_config, write_project_config
from repopilot.revision.service import run_revision
from repopilot.runner import (
    build_runtime,
    ensure_sandbox_allowed,
    extract_interrupts,
    interrupt_payload,
    invoke_with_approvals,
    summarize_run,
)
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.schemas.revision import RevisionPlan, RevisionRecord
from repopilot.status import collect_status
from repopilot.trace import load_trace
from repopilot.workspace.manager import create_run_workspace

app = typer.Typer(
    name="repopilot",
    help="多智能体软件研发协作平台：契约先行、前后端并行生成、确定性门禁兜底。",
    no_args_is_help=True,
)
console = Console()


@app.command()
def version() -> None:
    """显示版本号。"""
    console.print(f"RepoPilot [bold green]{__version__}[/]")


@app.command()
def run(
    requirement: str = typer.Argument(..., help="自然语言软件需求"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="跳过契约确认与交付确认"),
    backend_stack: str = typer.Option(
        "",
        "--backend-stack",
        help="目标后端技术栈: fastapi | springboot（默认读取 REPOPILOT_BACKEND_STACK，缺省 fastapi）",
    ),
) -> None:
    """执行一次生成流程：需求 → 计划 → 契约 → 前后端并行生成 → 门禁 → 交付。"""
    settings = Settings()
    try:
        project_config = build_project_config(backend_stack or settings.backend_stack)
        ensure_sandbox_allowed(settings)
        model = build_chat_model(settings)
    except (RuntimeError, ValueError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    workspace = create_run_workspace(settings.workspace_root, requirement)
    write_project_config(workspace, project_config)
    logger = EventLogger(workspace / "events.jsonl", run_id=workspace.name)
    logger.emit(
        "cli",
        "run_start",
        requirement=requirement,
        workspace=str(workspace),
        sandbox=settings.sandbox_mode,
        backend_stack=project_config.backend.stack,
    )

    checkpointer = create_checkpointer(settings.db_url)
    graph, tracker = build_runtime(settings, model, workspace, logger, checkpointer)
    config = {"configurable": {"thread_id": workspace.name}}
    approve = auto_approve or settings.auto_approve
    initial_state = {
        "requirement": requirement,
        "run_id": workspace.name,
        "project_config": project_config.model_dump(),
        "frontend_attempts": 0,
        "backend_attempts": 0,
        "attempts": 0,
        "auto_approve": approve,
    }
    try:
        result = invoke_with_approvals(
            graph, initial_state, config, auto_approve=approve, ask_approval=_ask_approval
        )
    except BudgetExceededError as exc:
        _abort_on_budget(workspace, logger, tracker, exc)
    except (click.Abort, EOFError):
        _abort_on_prompt(workspace, logger)
    except Exception as exc:  # noqa: BLE001
        _abort_on_error(settings, logger, exc)

    summary = summarize_run(settings, workspace, logger, tracker, result)
    _print_summary(summary, settings)


@app.command()
def resume(
    run_id: str = typer.Argument(..., help="要恢复的 run_id（workspaces 下的目录名）"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="跳过契约确认与交付确认"),
) -> None:
    """恢复一个在审批点暂停的运行（需要 SQLite Checkpointer 中的状态）。"""
    settings = Settings()
    workspace = Path(settings.workspace_root) / run_id
    if not workspace.is_dir():
        console.print(f"[red]工作区不存在:[/] {workspace}")
        raise typer.Exit(code=1)
    try:
        ensure_sandbox_allowed(settings)
        model = build_chat_model(settings)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    logger = EventLogger(workspace / "events.jsonl", run_id=run_id)
    checkpointer = create_checkpointer(settings.db_url)
    graph, tracker = build_runtime(settings, model, workspace, logger, checkpointer)
    config = {"configurable": {"thread_id": run_id}}
    snapshot = graph.get_state(config)
    if not getattr(snapshot, "values", None):
        console.print(f"[red]未找到可恢复的运行:[/] {run_id}")
        raise typer.Exit(code=1)
    pending = extract_interrupts(snapshot)
    if not pending:
        console.print("[yellow]该运行没有待审批的暂停[/]")
        raise typer.Exit(code=1)

    consistency = validate_resume(workspace, dict(snapshot.values))
    if consistency:
        console.print("[red]恢复校验失败，工作区与 checkpoint 不一致：[/]")
        for problem in consistency:
            console.print(f"  - {problem}")
        raise typer.Exit(code=1)

    approve = auto_approve or settings.auto_approve
    logger.emit("cli", "run_resume", run_id=run_id)
    try:
        result = dict(snapshot.values)
        while pending:
            payload = interrupt_payload(pending[0])
            approved = True if approve else _ask_approval(payload)
            result = graph.invoke(Command(resume={"approved": approved}), config=config)
            pending = extract_interrupts(result)
    except BudgetExceededError as exc:
        _abort_on_budget(workspace, logger, tracker, exc)
    except (click.Abort, EOFError):
        _abort_on_prompt(workspace, logger)
    except Exception as exc:  # noqa: BLE001
        _abort_on_error(settings, logger, exc)

    summary = summarize_run(settings, workspace, logger, tracker, result)
    _print_summary(summary, settings)


@app.command()
def revise(
    run_id: str = typer.Argument(..., help="要修订的原项目 run_id（workspaces 下的目录名）"),
    request: str = typer.Argument(..., help="增量修改需求"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="跳过契约确认与交付确认"),
) -> None:
    """在隔离工作区对已有项目执行增量修订，验收通过后合并回原项目。"""
    settings = Settings()
    try:
        ensure_sandbox_allowed(settings)
        model = build_chat_model(settings)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    try:
        summary = run_revision(
            settings,
            model,
            run_id,
            request,
            auto_approve=auto_approve,
            ask_approval=_ask_approval,
        )
    except BudgetExceededError as exc:
        console.print(f"[red]执行中止:[/] {exc}")
        raise typer.Exit(code=1) from None
    except (click.Abort, EOFError):
        console.print("[yellow]审批已中止，修订工作区已保留。[/]")
        raise typer.Exit(code=1) from None
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]修订失败:[/] {exc}")
        raise typer.Exit(code=1) from None

    _print_revision_summary(summary, settings)


@app.command("eval")
def eval_cmd(
    task: list[str] | None = typer.Option(  # noqa: B008
        None, "--task", help="只运行指定任务 id，可重复传入"
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="只运行前 N 条任务"
    ),
    backend_stack: str = typer.Option(
        "",
        "--backend-stack",
        help="目标后端技术栈: fastapi | springboot（默认读取 REPOPILOT_BACKEND_STACK，缺省 fastapi）",
    ),
) -> None:
    """在固定评测集上运行完整流水线，输出成功率、修复轮数与 Token 统计。"""
    settings = Settings()
    try:
        project_config = build_project_config(backend_stack or settings.backend_stack)
        ensure_sandbox_allowed(settings)
        model = build_chat_model(settings)
    except (RuntimeError, ValueError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    try:
        tasks = load_tasks()
        payload = run_eval(
            settings,
            tasks,
            task_ids=task or None,
            limit=limit,
            model=model,
            backend_stack=project_config.backend.stack,
        )
    except (ValueError, TypeError) as exc:
        console.print(f"[red]评测参数错误:[/] {exc}")
        raise typer.Exit(code=1) from None

    _print_eval(payload, settings)
    summary = payload["summary"]
    if summary["success_count"] < summary["total_tasks"]:
        raise typer.Exit(code=1)


@app.command()
def status(run_id: str = typer.Argument(..., help="要查看的 run_id（workspaces 下的目录名）")) -> None:
    """查看一次运行的当前状态、审批等待、Token 用量与门禁摘要。"""
    settings = Settings()
    try:
        info = collect_status(settings, run_id)
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    table = Table(title=f"运行状态: {run_id}")
    table.add_column("项目", style="cyan")
    table.add_column("值")
    usage = info.get("token_usage") or {}
    frontend = info.get("frontend") or {}
    backend = info.get("backend") or {}
    rows = [
        ("需求", info.get("requirement") or "-"),
        ("状态", str(info.get("status"))),
        ("失败原因", str(info.get("failure_reason") or "-")),
        ("门禁轮次", str(info.get("attempts", 0))),
        ("后端技术栈", str(info.get("backend_stack") or "fastapi")),
        ("契约版本", str(info.get("contract_version") or "-")),
        ("待审批", str(info.get("pending_approval") or "无")),
        ("下一节点", ", ".join(info.get("next_nodes") or []) or "-"),
        (
            "Token",
            (
                f"total={usage.get('total_tokens', 0)} "
                f"(input={usage.get('input_tokens', 0)}, output={usage.get('output_tokens', 0)}, "
                f"calls={usage.get('calls', 0)})"
                + _cache_usage_suffix(usage)
            ),
        ),
        (
            "前端门禁",
            (
                f"passed={frontend.get('passed')} build_ok={frontend.get('build_ok')} "
                f"api_ok={frontend.get('api_ok')}"
            ),
        ),
        (
            "后端门禁",
            (
                f"passed={backend.get('passed')} test_ok={backend.get('pytest_ok')} "
                f"contract_ok={backend.get('contract_ok')}"
            ),
        ),
        ("事件数", str(info.get("events_count", 0))),
        ("工作区", info.get("workspace", "")),
    ]
    for key, value in rows:
        table.add_row(key, value)
    console.print(table)
    by_agent = usage.get("by_agent") or {}
    if by_agent:
        agent_table = Table(title="按 Agent 的 Token 用量")
        agent_table.add_column("Agent", style="cyan")
        agent_table.add_column("input")
        agent_table.add_column("output")
        agent_table.add_column("calls")
        for name, stats in by_agent.items():
            agent_table.add_row(
                name,
                str(stats.get("input_tokens", 0)),
                str(stats.get("output_tokens", 0)),
                str(stats.get("calls", 0)),
            )
        console.print(agent_table)
    if info.get("checkpoint_error"):
        console.print(f"[yellow]checkpoint 读取失败:[/] {info['checkpoint_error']}")


@app.command()
def trace(
    run_id: str = typer.Argument(..., help="要查看的 run_id（workspaces 下的目录名）"),
    limit: int = typer.Option(80, "--limit", help="最多显示最近 N 条事件"),
) -> None:
    """查看一次运行的链路时间线，以及失败时的定位摘要。"""
    settings = Settings()
    workspace = Path(settings.workspace_root) / run_id
    if not workspace.is_dir():
        console.print(f"[red]工作区不存在:[/] {workspace}")
        raise typer.Exit(code=1)

    info = load_trace(workspace, limit=limit)
    table = Table(title=f"链路时间线: {run_id}（最近 {len(info['entries'])} 条）")
    table.add_column("时间", style="dim")
    table.add_column("节点", style="cyan")
    table.add_column("事件", style="green")
    table.add_column("摘要")
    for entry in info["entries"]:
        timestamp = str(entry.get("timestamp") or "")
        short_time = timestamp[11:23] if len(timestamp) > 19 else timestamp
        table.add_row(
            short_time,
            str(entry.get("node", "")),
            str(entry.get("event", "")),
            str(entry.get("summary", "")),
        )
    console.print(table)

    failure = info.get("failure")
    if failure:
        console.print("\n[bold red]失败定位摘要[/]")
        console.print(f"  状态: {failure.get('status')}  原因: {failure.get('failure_reason') or '-'}")
        for label in ("frontend", "backend"):
            side = failure.get(label) or {}
            if not side:
                continue
            if label == "frontend":
                problems = side.get("api_problems") or []
                console.print(
                    f"  前端: passed={side.get('passed')} build_ok={side.get('build_ok')} "
                    f"api_ok={side.get('api_ok')} problems={len(problems)}"
                )
                for problem in problems[:5]:
                    console.print(f"    - {problem}")
            else:
                problems = side.get("contract_problems") or []
                console.print(
                    f"  后端: passed={side.get('passed')} pytest_ok={side.get('pytest_ok')} "
                    f"contract_ok={side.get('contract_ok')} problems={len(problems)}"
                )
                for problem in problems[:5]:
                    console.print(f"    - {problem}")
        logs_dir = workspace / "logs"
        if logs_dir.is_dir():
            console.print(f"  日志目录: {logs_dir}")
    else:
        status = (info.get("gate") or {}).get("status")
        if status:
            console.print(f"\n运行状态: [green]{status}[/]")


def _ask_approval(payload: dict) -> dict:
    kind = payload.get("type")
    if kind == "contract_approval":
        console.print("\n[bold yellow]需要审批：API 契约[/]")
        if payload.get("revision_id"):
            console.print(
                f"增量修订: {payload['revision_id']}（基于 {payload.get('base_revision')}）"
            )
        console.print(f"需求摘要: {payload.get('summary', '')}")
        console.print(f"实体: {'、'.join(payload.get('entities', [])) or '无'}")
        if payload.get("contract_version"):
            console.print(f"契约版本: {payload['contract_version']}")
        table = Table(title="待确认接口")
        table.add_column("方法", style="cyan")
        table.add_column("路径")
        table.add_column("鉴权")
        for endpoint in payload.get("endpoints", []):
            table.add_row(
                endpoint.get("method", ""),
                endpoint.get("path", ""),
                "需要" if endpoint.get("auth_required") else "否",
            )
        console.print(table)
        if payload.get("frontend_pages"):
            console.print(
                "前端页面: "
                + "、".join(
                    f"{page.get('name')}({page.get('route')})"
                    for page in payload["frontend_pages"]
                )
            )
        console.print(f"契约文件: {payload.get('contract_path', '')}")
        approved = typer.confirm("是否批准该契约并继续开发？", default=True)
        return _decision_dict(approved)
    if kind == "delivery_approval":
        console.print("\n[bold yellow]需要审批：交付确认[/]")
        if payload.get("revision_id"):
            console.print(
                f"增量修订: {payload['revision_id']}（基于 {payload.get('base_revision')}，"
                f"scope={payload.get('scope') or '-'}）"
            )
        console.print(f"工作区: {payload.get('workspace', '')}")
        if payload.get("contract_version"):
            console.print(f"契约版本: {payload['contract_version']}")
        frontend = payload.get("frontend", {})
        backend = payload.get("backend", {})
        console.print(
            f"前端: 构建={'通过' if frontend.get('build_ok') else '未通过'} "
            f"接口覆盖={'通过' if frontend.get('api_ok') else '未通过'}"
        )
        console.print(
            f"后端测试: {'通过' if backend.get('pytest_ok') else '未通过'} "
            f"契约一致性: {'通过' if backend.get('contract_ok') else '未通过'}"
            f"（技术栈: {payload.get('backend_stack') or '-'}）"
        )
        console.print(f"尝试轮次: {payload.get('attempts', 0)}")
        approved = typer.confirm("是否批准交付？", default=True)
        return _decision_dict(approved)
    approved = typer.confirm("是否批准继续？", default=True)
    return _decision_dict(approved)


def _decision_dict(approved: bool) -> dict:
    comment = ""
    if not approved:
        comment = typer.prompt("拒绝原因（可选，直接回车跳过）", default="", show_default=False)
    return {"approved": approved, "comment": comment, "reviewer": "cli-user"}


def _abort_on_budget(workspace: Path, logger: EventLogger, tracker: TokenTracker, exc) -> None:
    logger.emit("cli", "run_failed", error=str(exc), reason="token_budget_exceeded")
    console.print(f"[red]执行中止:[/] {exc}")
    (workspace / "gate_result.json").write_text(
        json.dumps(
            {
                "passed": False,
                "status": "failed",
                "reason": "token_budget_exceeded",
                "error": str(exc),
                "token_usage": tracker.snapshot(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    raise typer.Exit(code=1) from None


def _abort_on_error(settings: Settings, logger: EventLogger, exc: Exception) -> None:
    logger.emit("cli", "run_failed", error=str(exc))
    console.print(f"[red]执行失败:[/] {exc}")
    if not settings.model_base_url:
        console.print(
            "[yellow]提示:[/] 当前模型配置的 BASE_URL 为空，请求会发往官方 OpenAI 地址；"
            "使用其他服务商时请填写其 OpenAI 兼容地址"
        )
    raise typer.Exit(code=1) from None


def _abort_on_prompt(workspace: Path, logger: EventLogger) -> None:
    logger.emit("cli", "run_paused", run_id=workspace.name, reason="approval_aborted")
    console.print("[yellow]审批已中止，运行状态已保存。[/]")
    console.print(f"可用以下命令继续：repopilot resume {workspace.name}")
    raise typer.Exit(code=1) from None


def _cache_usage_suffix(usage: dict) -> str:
    if not usage.get("cache_reported_calls"):
        return ""
    return (
        f" | cache_read={usage.get('cache_read_tokens', 0)}"
        f" cache_write={usage.get('cache_write_tokens', 0)}"
        f" cache_miss={usage.get('cache_miss_tokens', 0)}"
        f"（{usage.get('cache_reported_calls', 0)} 次调用返回缓存统计）"
    )


def _print_summary(summary: dict, settings: Settings) -> None:
    plan: DevPlan | None = summary.get("plan")
    architecture: ArchitectOutput | None = summary.get("architecture")
    fg: FrontendGateResult | None = summary.get("frontend_gate")
    bg: GateResult | None = summary.get("backend_gate")
    token_usage = summary.get("token_usage") or {}
    estimated_cost = summary.get("estimated_cost")
    status = summary.get("status", "failed")
    attempts = summary.get("attempts", 0)
    workspace = summary.get("workspace")
    plan_path = summary.get("plan_path")

    if plan is not None:
        _print_plan(plan)
    if architecture is not None:
        _print_architecture(architecture)
    if summary.get("backend_stack"):
        console.print(f"\n[bold]后端技术栈[/] {summary['backend_stack']}")
    if fg is not None and bg is not None:
        _print_gates(fg, bg, attempts)
    token_line = (
        f"  Token 用量: input={token_usage.get('input_tokens', 0)} "
        f"output={token_usage.get('output_tokens', 0)} "
        f"total={token_usage.get('total_tokens', 0)} / 预算={token_usage.get('budget', 0)}"
        f"（{token_usage.get('calls', 0)} 次调用）"
        + _cache_usage_suffix(token_usage)
    )
    if estimated_cost is not None:
        token_line += f" 估算成本={estimated_cost} {settings.price_currency}"
    console.print(token_line)
    console.print(f"\n工作区: [bold]{workspace}[/]")
    console.print(f"计划文件: [bold]{plan_path}[/]")

    if status != "done":
        if summary.get("failure_reason"):
            console.print(f"[red]失败原因:[/] {summary['failure_reason']}")
        if architecture is None and summary.get("architect_error"):
            console.print(f"[yellow]Architect 错误:[/] {summary['architect_error']}")
        console.print("[red]本次运行未交付[/]")
        raise typer.Exit(code=1)


def _print_revision_summary(summary: dict, settings: Settings) -> None:
    plan: RevisionPlan | None = summary.get("revision_plan")
    fg: FrontendGateResult | None = summary.get("frontend_gate")
    bg: GateResult | None = summary.get("backend_gate")
    token_usage = summary.get("token_usage") or {}
    record: RevisionRecord | None = summary.get("revision_record")
    console.print(
        f"\n[bold green]增量修订[/] {summary.get('revision_id')} "
        f"（基于 {summary.get('base_revision')}）"
    )
    if plan is not None:
        console.print(
            f"修订范围: [bold]{plan.scope}[/]  风险: {plan.risk_level}  "
            f"置信度: {plan.confidence}"
        )
        console.print(f"修改摘要: {plan.change_summary}")
        console.print(f"判断依据: {plan.reason}")
        if plan.affected_files:
            console.print("受影响文件: " + "、".join(plan.affected_files))
        if plan.acceptance_criteria:
            console.print("验收条件:")
            for index, item in enumerate(plan.acceptance_criteria, start=1):
                console.print(f"  {index}. {item}")
    if fg is not None and bg is not None:
        _print_gates(fg, bg, summary.get("attempts", 0))
    console.print(
        f"  Token 用量: input={token_usage.get('input_tokens', 0)} "
        f"output={token_usage.get('output_tokens', 0)} "
        f"total={token_usage.get('total_tokens', 0)} / 预算={token_usage.get('budget', 0)}"
        f"（{token_usage.get('calls', 0)} 次调用）"
        + _cache_usage_suffix(token_usage)
    )
    console.print(f"修订工作区: [bold]{summary.get('revision_workspace')}[/]")
    if summary.get("accepted"):
        console.print(
            f"[bold green]修订已验收并合并回原项目[/] {summary.get('canonical_workspace')} "
            f"（commit={record.git_commit if record else '-'}）"
        )
        if record is not None and record.diff_stat:
            console.print(f"变更统计:\n{record.diff_stat}")
        return
    if summary.get("failure_reason") or summary.get("merge_error"):
        console.print(
            f"[red]失败原因:[/] {summary.get('failure_reason') or summary.get('merge_error')}"
        )
    console.print("[red]修订未合并，原项目保持不变；修订工作区已保留用于排查[/]")
    raise typer.Exit(code=1)


def _print_eval(payload: dict, settings: Settings) -> None:
    table = Table(title="评测结果")
    table.add_column("任务", style="cyan")
    table.add_column("交付")
    table.add_column("状态")
    table.add_column("修复轮数")
    table.add_column("Token")
    table.add_column("成本")
    table.add_column("耗时(s)")
    for item in payload["tasks"]:
        tokens = (item.get("token_usage") or {}).get("total_tokens", 0)
        cost = item.get("estimated_cost")
        cost_text = "-" if cost is None else f"{cost} {settings.price_currency}"
        table.add_row(
            item.get("id", ""),
            "是" if item.get("delivered") else "否",
            item.get("status", ""),
            str(item.get("repair_rounds", 0)),
            str(tokens),
            cost_text,
            str(item.get("duration_seconds", 0)),
        )
    console.print(table)

    summary = payload["summary"]
    console.print(
        f"[bold green]汇总[/] 成功率={summary['success_count']}/{summary['total_tasks']} "
        f"({summary['success_rate']:.0%})  平均修复轮数={summary['avg_repair_rounds']}  "
        f"总 Token={summary['total_tokens']}  平均 Token={summary['avg_tokens']}"
    )
    if summary.get("total_estimated_cost") is not None:
        console.print(
            f"总估算成本={summary['total_estimated_cost']} {settings.price_currency}"
        )
    console.print("\n[bold]README 表格[/]")
    console.print(render_markdown(payload))


def _print_plan(plan: DevPlan) -> None:
    req = plan.requirement
    console.print(f"\n[bold green]需求概述[/] {req.summary}")
    console.print(f"[bold]是否需要鉴权[/] {'是' if plan.auth_required else '否'}")
    table = Table(title="模块清单")
    table.add_column("模块", style="cyan")
    table.add_column("职责")
    table.add_column("实体")
    table.add_column("操作")
    for module in plan.modules:
        table.add_row(
            module.name,
            module.description,
            "、".join(module.entities),
            "、".join(module.operations),
        )
    console.print(table)
    console.print("[bold]验收条件[/]")
    for index, criterion in enumerate(req.acceptance_criteria, start=1):
        console.print(f"  {index}. {criterion}")
    if req.non_goals:
        console.print("[bold]不做的事[/]")
        for goal in req.non_goals:
            console.print(f"  - {goal}")


def _print_architecture(architecture: ArchitectOutput) -> None:
    console.print(f"\n[bold green]架构设计[/] {architecture.summary}")
    console.print(f"实体: {'、'.join(e.name for e in architecture.entities) or '无'}")
    table = Table(title="API 契约")
    table.add_column("方法", style="cyan")
    table.add_column("路径")
    table.add_column("鉴权")
    table.add_column("请求")
    table.add_column("响应")
    for endpoint in architecture.endpoints:
        table.add_row(
            endpoint.method,
            endpoint.path,
            "需要" if endpoint.auth_required else "否",
            endpoint.request_schema or "-",
            endpoint.response_schema or "-",
        )
    console.print(table)
    if architecture.frontend_pages:
        console.print(
            "前端页面: "
            + "、".join(f"{page.name}({page.route})" for page in architecture.frontend_pages)
        )


def _print_gates(fg: FrontendGateResult, bg: GateResult, attempts: int) -> None:
    console.print("\n[bold green]门禁结果[/]")
    console.print(f"  尝试轮次: {attempts}")
    console.print(f"  前端构建: {'通过' if fg.build_ok else '未通过'}")
    console.print(f"  前端接口覆盖: {'通过' if fg.api_ok else '未通过'}")
    console.print(f"  后端测试: {'通过' if bg.pytest_ok else '未通过'}")
    console.print(f"  后端契约一致性: {'通过' if bg.contract_ok else '未通过'}")

    if fg.api_problems:
        console.print("[yellow]前端接口覆盖问题:[/]")
        for problem in fg.api_problems[:15]:
            console.print(f"  - {problem}")
    if not fg.build_ok and fg.build_output:
        console.print("[yellow]前端构建输出（尾部）:[/]")
        console.print(fg.build_output[-1500:])
    if bg.contract_problems:
        console.print("[yellow]后端契约差异:[/]")
        for problem in bg.contract_problems[:15]:
            console.print(f"  - {problem}")
    if not bg.pytest_ok and bg.pytest_output:
        console.print("[yellow]后端测试输出（尾部）:[/]")
        console.print(bg.pytest_output[-1500:])


if __name__ == "__main__":
    app()
