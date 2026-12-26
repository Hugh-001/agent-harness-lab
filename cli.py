#!/usr/bin/env python3
"""最小 CLI：事件渲染、工具审批、trace 落盘与回放。

用法：
    python3 cli.py                       # 交互模式
    python3 cli.py "列出当前目录"         # 单次任务
    python3 cli.py --trace "任务"         # 同时写入 traces/*.jsonl
    python3 cli.py --replay traces/x.jsonl "任务"   # 离线回放
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from harness import (
    DEFAULT_MODE,
    PERMISSION_MODES,
    Agent,
    Context,
    ErrorEvent,
    McpManager,
    ModelClient,
    ReplayModel,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolRegistry,
    ToolResultEvent,
    Trace,
    TracedAgent,
    TracedModel,
    TurnEnd,
    TurnStart,
    build_model_config,
    decide,
    deny_message,
    is_dangerous,
    load_env,
    load_mcp_config,
    load_session,
    make_system_prompt,
    mcp_config_path,
    new_trace_path,
    normalize_mode,
    register_builtin,
    save_session,
    summary_enabled,
    write_agents_md,
)

DIM, BOLD, RED, YELLOW, CYAN, RESET = (
    "\033[2m",
    "\033[1m",
    "\033[31m",
    "\033[33m",
    "\033[36m",
    "\033[0m",
)


class Approver:
    """工具审批：先按权限模式判定，只有"需要确认"才打断用户。

    - read_only：非只读工具一律拒绝，理由回灌给模型
    - default：写文件与执行命令逐个确认，输入 a 本会话内该工具全部允许
    - accept_edits：写文件放行，命令仍需确认
    - auto：全部放行（AGENT_AUTO_APPROVE=1 在默认模式下等价于此）
    - 非交互（脚本 / CI / 管道）：无法确认的一律拒绝，避免静默执行
    """

    def __init__(self, can_prompt: bool, mode: str = DEFAULT_MODE) -> None:
        self.can_prompt = can_prompt
        self.mode = normalize_mode(mode)
        self.session_allowed: set[str] = set()
        self._lock = asyncio.Lock()

    def set_mode(self, mode: str) -> str:
        self.mode = normalize_mode(mode)
        return self.mode

    async def __call__(self, call: ToolCall) -> bool | str:
        if call.name in self.session_allowed:
            return True

        verdict = decide(self.mode, call)
        if verdict == "allow":
            return True
        if verdict == "deny":
            reason = deny_message(self.mode)
            print(f"{RED}✗ {reason}{RESET}")
            return reason

        # 同一轮可能有多个工具调用并发，审批必须串行，否则输入会错乱
        async with self._lock:
            if not self.can_prompt:
                print(
                    f"{RED}✗ 非交互模式无法确认，已拒绝 {call.name}"
                    f"（加 --mode auto 或用 AGENT_AUTO_APPROVE=1 可放行）{RESET}"
                )
                return False

            print(f"{YELLOW}⚠ 需要确认 {call.name}{RESET} {_describe(call)}")
            answer = (
                await asyncio.to_thread(input, "  允许执行？[y]是 [n]否 [a]本会话总是: ")
            ).strip().lower()
            if answer == "a":
                self.session_allowed.add(call.name)
                return True
            return answer in {"y", "yes"}


def _describe(call: ToolCall) -> str:
    args = call.arguments
    if call.name == "bash":
        command = str(args.get("command", ""))
        marker = f"{RED}危险命令 {RESET}" if is_dangerous(call) else ""
        return f"{marker}{DIM}{command}{RESET}"
    if call.name in {"write_file", "edit_file"}:
        return f"{DIM}{args.get('path', '')}{RESET}"
    return f"{DIM}{json.dumps(args, ensure_ascii=False)[:160]}{RESET}"


def init_agents_md(workspace: Path, can_prompt: bool) -> None:
    """在终端里生成 AGENTS.md 初稿；已存在时按需确认覆盖。"""
    target = workspace / "AGENTS.md"
    if target.exists():
        if not can_prompt:
            print(f"{YELLOW}⚠ AGENTS.md 已存在，非交互模式不覆盖：{target}{RESET}")
            return
        answer = input(f"{YELLOW}AGENTS.md 已存在，覆盖？[y/N]{RESET} ").strip().lower()
        if answer not in {"y", "yes"}:
            print(f"{DIM}已取消{RESET}")
            return
    try:
        path = write_agents_md(workspace, overwrite=True)
    except OSError as exc:
        print(f"{RED}✗ 写入失败：{exc}{RESET}")
        return
    print(f"{DIM}已生成 {path}，新建会话后生效{RESET}")


def resolve_mode(value: str | None) -> str:
    """命令行 > 环境变量 > 默认；AGENT_AUTO_APPROVE=1 只在默认模式下升级为全放行。"""
    mode = normalize_mode(value or os.environ.get("AGENT_PERMISSION_MODE") or DEFAULT_MODE)
    if mode == DEFAULT_MODE and os.environ.get("AGENT_AUTO_APPROVE") == "1":
        return "auto"
    return mode


def build_agent(
    workspace: Path,
    approver: Approver,
    model: Any = None,
    context: Context | None = None,
) -> Agent:
    registry = ToolRegistry(approve=approver)
    register_builtin(registry, workspace)
    ctx = context or Context(
        system_prompt=make_system_prompt(workspace),
        max_tokens=int(os.environ.get("AGENT_MAX_TOKENS", "32000")),
    )
    return Agent(
        model=model or ModelClient(build_model_config()),
        tools=registry,
        context=ctx,
        max_turns=int(os.environ.get("AGENT_MAX_TURNS", "24")),
        summarize=summary_enabled(),
    )


async def render(agent: Any, prompt: str) -> None:
    stream = agent.run(prompt)
    try:
        async for event in stream:
            if isinstance(event, TurnStart):
                if event.turn > 1:
                    print(f"\n{DIM}── turn {event.turn} ──{RESET}")
            elif isinstance(event, TextDelta):
                print(event.text, end="", flush=True)
            elif isinstance(event, ToolCallEvent):
                args = json.dumps(event.call.arguments, ensure_ascii=False)
                print(f"\n{CYAN}→ {event.call.name}{RESET} {DIM}{args}{RESET}")
            elif isinstance(event, ToolResultEvent):
                preview = event.result.content.replace("\n", " ⏎ ")
                color = RED if event.result.is_error else DIM
                print(f"{color}← {preview[:200]}{RESET} {DIM}{event.result.duration_ms}ms{RESET}")
            elif isinstance(event, ErrorEvent):
                print(f"{RED}✗ {event.message}{RESET}")
            elif isinstance(event, TurnEnd):
                if event.usage:
                    tokens = event.usage.get("total_tokens")
                    if tokens:
                        print(f"\n{DIM}tokens: {tokens} · 结束原因: {event.reason}{RESET}", end="")
    finally:
        # 提前退出时显式关闭生成器，保证 agent 的中断收尾逻辑立刻执行
        await stream.aclose()
    print()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="agent harness CLI")
    parser.add_argument("task", nargs="*", help="单次任务；省略则进入交互模式")
    parser.add_argument("--trace", action="store_true", help="把本次运行写入 traces/*.jsonl")
    parser.add_argument("--replay", metavar="TRACE", help="按指定 trace 离线回放，不访问网络")
    parser.add_argument(
        "--session",
        metavar="FILE",
        help="会话文件：已存在则续跑，每轮结束后写回（也可用 AGENT_SESSION 指定）",
    )
    parser.add_argument(
        "--mode",
        choices=PERMISSION_MODES,
        default=None,
        help="权限模式：read_only 只读 / default 需确认 / accept_edits 自动接受编辑 / auto 全放行",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="扫描工作目录生成 AGENTS.md 初稿后退出（已存在需确认覆盖）",
    )
    return parser.parse_args()


async def main() -> None:
    load_env()
    args = parse_args()
    workspace = Path(os.environ.get("AGENT_WORKSPACE", ".")).expanduser().resolve()
    mode = resolve_mode(args.mode)

    if args.init:
        init_agents_md(workspace, sys.stdin.isatty())
        return

    replay = ReplayModel(Path(args.replay)) if args.replay else None
    if replay is None and not os.environ.get("OPENAI_API_KEY"):
        print(f"{RED}缺少 OPENAI_API_KEY，请在 .env 中配置{RESET}")
        return

    config = build_model_config()
    model: Any = replay if replay is not None else ModelClient(config)

    trace: Trace | None = None
    trace_dir = os.environ.get("AGENT_TRACE_DIR", "traces")
    if args.trace or os.environ.get("AGENT_TRACE_DIR"):
        trace = Trace(new_trace_path(trace_dir))
        trace.write(
            "session",
            workspace=str(workspace),
            model="replay" if replay is not None else config.model,
            base_url=config.base_url,
            system_prompt=make_system_prompt(workspace),
            max_turns=int(os.environ.get("AGENT_MAX_TURNS", "24")),
            permission_mode=mode,
            replay=args.replay,
        )
        model = TracedModel(model, trace)

    # 会话续跑：文件存在就恢复历史，不存在则从空会话开始
    session_arg = args.session or os.environ.get("AGENT_SESSION")
    session_path = Path(session_arg).expanduser() if session_arg else None
    context: Context | None = None
    if session_path is not None and session_path.exists():
        context, meta = load_session(session_path)
        print(f"{DIM}已恢复会话：{len(context.messages)} 条消息 · {session_path}{RESET}")
        recorded = meta.get("workspace")
        if recorded and recorded != str(workspace):
            print(f"{YELLOW}⚠ 该会话记录的 workspace 是 {recorded}，当前是 {workspace}{RESET}")

    approver = Approver(can_prompt=sys.stdin.isatty(), mode=mode)
    agent: Any = build_agent(workspace, approver, model=model, context=context)
    base_agent: Agent = agent

    # 回放必须用与记录时完全一致的工具清单，不能临时挂 MCP 工具进去
    manager: McpManager | None = None
    if replay is None:
        manager = McpManager(load_mcp_config(mcp_config_path()))
        for problem in await manager.start():
            print(f"{YELLOW}⚠ MCP {problem}{RESET}")
        count = await manager.register(base_agent.tools)
        if count:
            print(f"{DIM}MCP：已接入 {count} 个远端工具{RESET}")

    if trace is not None:
        agent = TracedAgent(agent, trace)

    def persist() -> None:
        if session_path is None:
            return
        save_session(
            session_path,
            meta={
                "workspace": str(workspace),
                "model": "replay" if replay is not None else config.model,
                "permission_mode": approver.mode,
            },
            context=base_agent.context,
            trace=trace.path if trace is not None else None,
        )

    try:
        if args.task:
            await render(agent, " ".join(args.task))
            persist()
            return

        print(
            f"{BOLD}agent harness{RESET} {DIM}· workspace {workspace} · "
            f"权限 {approver.mode} · /mode 切换 · /init 生成 AGENTS.md · Ctrl-C 中断本轮{RESET}"
        )
        while True:
            try:
                prompt = await asyncio.to_thread(input, f"\n{BOLD}你 > {RESET}")
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if not prompt.strip():
                continue
            if prompt.strip() in {"/exit", "/quit"}:
                return
            if prompt.strip() == "/init":
                init_agents_md(workspace, sys.stdin.isatty())
                continue
            if prompt.strip().startswith("/mode"):
                pieces = prompt.strip().split(maxsplit=1)
                if len(pieces) == 1:
                    print(f"{DIM}当前权限模式：{approver.mode} · 可选：{', '.join(PERMISSION_MODES)}{RESET}")
                else:
                    print(f"{DIM}权限模式已切换为 {approver.set_mode(pieces[1].strip())}{RESET}")
                continue
            try:
                await render(agent, prompt)
                persist()
            except KeyboardInterrupt:
                print(f"\n{DIM}已中断本轮{RESET}")
                persist()
            except Exception as exc:
                print(f"{RED}✗ {type(exc).__name__}: {exc}{RESET}")
    finally:
        if manager is not None:
            await manager.close()
        if session_path is not None:
            persist()
            print(f"{DIM}session: {session_path}{RESET}")
        if trace is not None:
            trace.close()
            print(f"{DIM}trace: {trace.path}{RESET}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
