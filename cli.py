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
import re
import sys
from pathlib import Path
from typing import Any

from harness import (
    Agent,
    Context,
    ErrorEvent,
    ModelClient,
    ModelConfig,
    ReplayModel,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolResultEvent,
    ToolRegistry,
    Trace,
    TracedAgent,
    TracedModel,
    TurnEnd,
    TurnStart,
    load_session,
    new_trace_path,
    register_builtin,
    save_session,
)

DIM, BOLD, RED, YELLOW, CYAN, RESET = (
    "\033[2m",
    "\033[1m",
    "\033[31m",
    "\033[33m",
    "\033[36m",
    "\033[0m",
)

# 命中这些模式的 bash 命令在审批时会额外标红，但仍由用户决定
DANGEROUS = re.compile(r"rm\s+(-\w+\s+)*/|sudo\b|mkfs\b|dd\s+if=|>\s*/dev/sd|:\s*\(\s*\)\s*\{")


class Approver:
    """工具审批：读操作直接放行，写和执行必须用户点头。

    - 交互终端：逐个确认，输入 a 表示本会话内该工具全部允许
    - 非交互（脚本 / CI / 管道）：默认拒绝，只有 AGENT_AUTO_APPROVE=1 才放行
    """

    SAFE_TOOLS = {"read_file"}

    def __init__(self, can_prompt: bool) -> None:
        self.can_prompt = can_prompt
        self.auto = os.environ.get("AGENT_AUTO_APPROVE") == "1"
        self.session_allowed: set[str] = set()
        self._lock = asyncio.Lock()

    async def __call__(self, call: ToolCall) -> bool:
        if call.name in self.SAFE_TOOLS or call.name in self.session_allowed:
            return True

        # 同一轮可能有多个工具调用并发，审批必须串行，否则输入会错乱
        async with self._lock:
            if not self.can_prompt:
                if self.auto:
                    return True
                print(
                    f"{RED}✗ 非交互模式无法确认，已拒绝 {call.name}"
                    f"（设置 AGENT_AUTO_APPROVE=1 可放行）{RESET}"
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
        marker = f"{RED}危险命令 {RESET}" if DANGEROUS.search(command) else ""
        return f"{marker}{DIM}{command}{RESET}"
    if call.name in {"write_file", "edit_file"}:
        return f"{DIM}{args.get('path', '')}{RESET}"
    return f"{DIM}{json.dumps(args, ensure_ascii=False)[:160]}{RESET}"


def load_env(path: Path = Path(".env")) -> None:
    """极简 .env 读取：不覆盖已存在的环境变量，避免额外依赖。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def build_model_config() -> ModelConfig:
    return ModelConfig(
        api_key=os.environ.get("OPENAI_API_KEY", ""),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com/v1"),
        model=os.environ.get("OPENAI_MODEL", "deepseek-chat"),
        include_usage=os.environ.get("AGENT_INCLUDE_USAGE", "1") != "0",
    )


def make_system_prompt(workspace: Path) -> str:
    return (
        f"你是一个通用 agent，工作目录是 {workspace}。"
        "通过工具完成用户任务，每次只做必要的调用，完成后用简洁中文说明结果。"
    )


def build_agent(
    workspace: Path,
    can_prompt: bool,
    model: Any = None,
    context: Context | None = None,
) -> Agent:
    registry = ToolRegistry(approve=Approver(can_prompt))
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
    return parser.parse_args()


async def main() -> None:
    load_env()
    args = parse_args()
    workspace = Path(os.environ.get("AGENT_WORKSPACE", ".")).expanduser().resolve()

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

    agent: Any = build_agent(
        workspace, can_prompt=sys.stdin.isatty(), model=model, context=context
    )
    base_agent: Agent = agent
    if trace is not None:
        agent = TracedAgent(agent, trace)

    def persist() -> None:
        if session_path is None:
            return
        save_session(
            session_path,
            base_agent.context,
            meta={"workspace": str(workspace), "model": "replay" if replay is not None else config.model},
        )

    try:
        if args.task:
            await render(agent, " ".join(args.task))
            persist()
            return

        print(
            f"{BOLD}agent harness{RESET} {DIM}· workspace {workspace} · "
            f"Ctrl-C 中断本轮{RESET}"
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
            try:
                await render(agent, prompt)
                persist()
            except KeyboardInterrupt:
                print(f"\n{DIM}已中断本轮{RESET}")
                persist()
            except Exception as exc:
                print(f"{RED}✗ {type(exc).__name__}: {exc}{RESET}")
    finally:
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
