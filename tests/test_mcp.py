"""MCP 接入：握手、列工具、调用、错误回灌、命名空间与审批集成。

用 tests/mcp_server.py 这个离线夹具当对端，不联网、不依赖 MCP SDK。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from harness import (
    Agent,
    Context,
    McpClient,
    McpError,
    McpManager,
    McpServerConfig,
    ToolCall,
    ToolRegistry,
    ToolResultEvent,
    load_mcp_config,
)

from .helpers import Report, ScriptedModel, temp_dir

FIXTURE = Path(__file__).with_name("mcp_server.py")


def _config(name: str = "fixture") -> McpServerConfig:
    return McpServerConfig(name=name, command=[sys.executable, str(FIXTURE)])


async def _client_case(report: Report) -> None:
    client = McpClient("fixture", [sys.executable, str(FIXTURE)])
    await client.start()
    try:
        tools = await client.list_tools()
        report.check("握手后能列出工具", [item["name"] for item in tools] == ["echo", "fail"], tools)

        text, is_error = await client.call_tool("echo", {"text": "你好"})
        report.check("调用返回文本", text == "echo: 你好" and not is_error, text)

        text, is_error = await client.call_tool("fail", {})
        report.check("isError 如实带回", is_error and "总是失败" in text, text)
    finally:
        await client.close()

    try:
        await client.call_tool("echo", {"text": "x"})
        report.check("断开后调用报错", False, "没有抛异常")
    except McpError as exc:
        report.check("断开后调用报错", "未连接" in str(exc) or "关闭" in str(exc), str(exc))


async def _registry_case(report: Report) -> None:
    manager = McpManager([_config()])
    errors = await manager.start()
    report.check("MCP server 连接成功", not errors, errors)

    registry = ToolRegistry()
    count = await manager.register(registry)
    names = [spec.name for spec in registry.specs()]
    report.check(
        "工具名带 server 命名空间",
        count == 2 and "mcp__fixture__echo" in names and "mcp__fixture__fail" in names,
        names,
    )
    report.check("描述里标出来源 server", any("[MCP:fixture]" in spec.description for spec in registry.specs()))

    ok = await registry.execute(ToolCall("c1", "mcp__fixture__echo", {"text": "hi"}))
    report.check("通过注册表调用远端工具", ok.content == "echo: hi" and not ok.is_error, ok.content)

    failed = await registry.execute(ToolCall("c2", "mcp__fixture__fail", {}))
    report.check("远端失败转成 is_error", failed.is_error and "总是失败" in failed.content, failed.content)

    asked: list[str] = []

    async def approve(call: ToolCall) -> bool:
        asked.append(call.name)
        return False

    guarded = ToolRegistry(approve=approve)
    await manager.register(guarded)
    denied = await guarded.execute(ToolCall("c3", "mcp__fixture__echo", {"text": "x"}))
    report.check(
        "远端工具默认需要审批",
        asked == ["mcp__fixture__echo"] and denied.is_error,
        (asked, denied.content),
    )

    await manager.close()
    dead = await registry.execute(ToolCall("c4", "mcp__fixture__echo", {"text": "x"}))
    report.check("连接断开后调用返回错误", dead.is_error, dead.content)


async def _config_case(report: Report) -> None:
    root = temp_dir()
    path = root / "mcp.json"
    path.write_text(
        json.dumps(
            {"servers": {"demo": {"command": ["python3", "-u", "x.py"], "env": {"TOKEN": "1"}}}}
        ),
        encoding="utf-8",
    )
    configs = load_mcp_config(path)
    report.check(
        "读取 mcp.json",
        len(configs) == 1
        and configs[0].name == "demo"
        and configs[0].command == ["python3", "-u", "x.py"]
        and configs[0].env["TOKEN"] == "1",
        configs,
    )

    report.check("没有配置文件时返回空列表", load_mcp_config(root / "none.json") == [])

    broken = root / "broken.json"
    broken.write_text("{", encoding="utf-8")
    try:
        load_mcp_config(broken)
        report.check("坏配置报 McpError", False, "没有抛异常")
    except McpError:
        report.check("坏配置报 McpError", True)

    ghost = McpManager([McpServerConfig(name="ghost", command=["/nonexistent/mcp-server"])])
    errors = await ghost.start()
    report.check("起不来的 server 不影响启动", len(errors) == 1, errors)
    await ghost.close()


async def _agent_case(report: Report) -> None:
    """模型发起 MCP 工具调用时，能走完整个 agent 循环。"""
    manager = McpManager([_config()])
    await manager.start()
    registry = ToolRegistry()
    await manager.register(registry)

    steps = [
        {
            "text": "调用远端工具。",
            "tool_calls": [ToolCall("c1", "mcp__fixture__echo", {"text": "hi"})],
            "finish_reason": "tool_calls",
        },
        {"text": "远端返回 echo: hi"},
    ]
    agent = Agent(model=ScriptedModel(steps), tools=registry, context=Context("s"), max_turns=3)
    events = [event async for event in agent.run("试试 MCP")]
    results = [event.result.content for event in events if isinstance(event, ToolResultEvent)]
    report.check("agent 循环能执行远端工具", bool(results) and "echo: hi" in results[0], results)
    await manager.close()


async def _cases(report: Report) -> None:
    await _client_case(report)
    await _registry_case(report)
    await _config_case(report)
    await _agent_case(report)


def run(report: Report) -> None:
    asyncio.run(_cases(report))
