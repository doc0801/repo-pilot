"""RepoPilot CLI 入口。"""

import json

import typer
from rich.console import Console
from rich.table import Table

from repopilot import __version__
from repopilot.agents.architect import ArchitectAgent
from repopilot.agents.backend import BackendAgent
from repopilot.agents.frontend import FrontendAgent
from repopilot.agents.manager import ManagerAgent
from repopilot.config import Settings
from repopilot.events.logger import EventLogger
from repopilot.gates.backend import BackendGate, GateResult
from repopilot.gates.frontend import FrontendGate, FrontendGateResult
from repopilot.graph.main import build_graph
from repopilot.llm import build_chat_model
from repopilot.schemas.architecture import ArchitectOutput
from repopilot.schemas.plan import DevPlan
from repopilot.skills import build_default_registry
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
def run(requirement: str = typer.Argument(..., help="自然语言软件需求")) -> None:
    """执行一次生成流程：需求 → 计划 → 契约 → 前后端并行生成 → 门禁验证。"""
    settings = Settings()
    try:
        model = build_chat_model(settings)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from None

    workspace = create_run_workspace(settings.workspace_root, requirement)
    logger = EventLogger(workspace / "events.jsonl")
    logger.emit("cli", "run_start", requirement=requirement, workspace=str(workspace))

    registry = build_default_registry(workspace)
    manager = ManagerAgent(model, logger)
    architect = ArchitectAgent(model, workspace, logger)
    frontend = FrontendAgent(model, registry, logger)
    backend = BackendAgent(model, registry, logger)
    frontend_gate = FrontendGate(
        workspace, logger=logger, npm_registry=settings.npm_registry
    )
    backend_gate = BackendGate(workspace, logger=logger)
    graph = build_graph(
        manager,
        architect,
        frontend,
        backend,
        frontend_gate,
        backend_gate,
        max_attempts=settings.max_node_retries + 1,
    )
    try:
        result = graph.invoke(
            {
                "requirement": requirement,
                "run_id": workspace.name,
                "frontend_attempts": 0,
                "backend_attempts": 0,
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.emit("cli", "run_failed", error=str(exc))
        console.print(f"[red]执行失败:[/] {exc}")
        if not settings.model_base_url:
            console.print(
                "[yellow]提示:[/] REPOPILOT_MODEL_BASE_URL 为空，请求会发往官方 OpenAI 地址；"
                "使用其他服务商时请填写其 OpenAI 兼容地址"
            )
        raise typer.Exit(code=1) from None

    plan: DevPlan = result["plan"]
    plan_path = workspace / "plan.json"
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    architecture: ArchitectOutput | None = result.get("architecture")
    fg: FrontendGateResult | None = result.get("frontend_gate")
    bg: GateResult | None = result.get("backend_gate")
    status = result.get("status", "failed")
    attempts = result.get("attempts", 0)

    gate_payload = {
        "passed": status == "done",
        "status": status,
        "attempts": attempts,
        "frontend": None
        if fg is None
        else {
            "passed": fg.passed,
            "build_ok": fg.build_ok,
            "api_ok": fg.api_ok,
            "api_problems": fg.api_problems,
            "build_output": fg.build_output,
            "install_output": fg.install_output,
        },
        "backend": None
        if bg is None
        else {
            "passed": bg.passed,
            "pytest_ok": bg.pytest_ok,
            "contract_ok": bg.contract_ok,
            "contract_problems": bg.contract_problems,
            "pytest_output": bg.pytest_output,
            "openapi_error": bg.openapi_error,
        },
    }
    (workspace / "gate_result.json").write_text(
        json.dumps(gate_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.emit("cli", "run_done", status=status, attempts=attempts, plan=str(plan_path))

    _print_plan(plan)
    if architecture is not None:
        _print_architecture(architecture)
    if fg is not None and bg is not None:
        _print_gates(fg, bg, attempts)
    console.print(f"\n工作区: [bold]{workspace}[/]")
    console.print(f"计划文件: [bold]{plan_path}[/]")

    if status != "done":
        console.print("[red]未通过门禁，本次运行失败[/]")
        raise typer.Exit(code=1)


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
    console.print(f"  后端 pytest: {'通过' if bg.pytest_ok else '未通过'}")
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
        console.print("[yellow]后端 pytest 输出（尾部）:[/]")
        console.print(bg.pytest_output[-1500:])


if __name__ == "__main__":
    app()
