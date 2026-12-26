"""MCP 接入：把外部 MCP server 的工具挂到统一注册表上。

只实现 stdio 传输与三个方法（initialize / tools/list / tools/call）——
协议本身很小，引一个 SDK 反而多一层版本耦合。

设计取舍：
- 工具名一律加 `mcp__<server>__<tool>` 前缀，避免与内置工具或不同 server 撞名
- 远端工具默认需要审批（不进 SAFE_TOOLS），审批卡片上能看到来源 server
- 单个 server 起不来不影响其他 server，也不阻塞 agent 启动
- 连接断开后调用返回错误，而不是把工具悄悄摘掉——模型需要知道"这个工具现在不可用"
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .protocol import ToolSpec
from .tools import ToolRegistry

PROTOCOL_VERSION = "2024-11-05"
NAMESPACE = "mcp"


class McpError(RuntimeError):
    """连接、协议或远端工具返回的错误。"""


@dataclass
class McpServerConfig:
    name: str
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)


def load_mcp_config(path: str | Path) -> list[McpServerConfig]:
    """读取 mcp.json。

    格式：{"servers": {"名字": {"command": ["cmd", "arg"], "env": {"K": "V"}}}}
    文件不存在直接返回空列表——没配 MCP 是常态，不是错误。
    """
    target = Path(path)
    if not target.exists():
        return []

    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise McpError(f"MCP 配置不是合法 JSON：{target}（{exc}）") from exc

    servers = payload.get("servers", payload)
    if not isinstance(servers, dict):
        raise McpError(f"MCP 配置格式不对，servers 应该是对象：{target}")

    configs: list[McpServerConfig] = []
    for name, item in servers.items():
        if not isinstance(item, dict) or not item.get("command"):
            raise McpError(f"MCP server `{name}` 缺少 command")
        command = item["command"]
        if isinstance(command, str):
            command = [command]
        configs.append(
            McpServerConfig(
                name=str(name),
                command=[str(part) for part in command],
                env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
            )
        )
    return configs


class McpClient:
    """一条 MCP 连接（一个子进程）。请求按 id 匹配，通知忽略。"""

    def __init__(
        self,
        name: str,
        command: list[str],
        env: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.name = name
        self.command = command
        self.env = env or {}
        self.timeout = timeout
        self.stderr_tail: list[str] = []

        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr_reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **self.env},
        )
        self._reader = asyncio.create_task(self._read_stdout())
        self._stderr_reader = asyncio.create_task(self._read_stderr())

        await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agent-harness", "version": "0.1"},
            },
        )
        await self._notify("notifications/initialized")

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list")
        tools = result.get("tools") if isinstance(result, dict) else None
        return list(tools or [])

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """返回 (文本, 是否失败)。非文本内容（图片等）用占位符表示。"""
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise McpError(f"{self.name}/{name} 返回格式异常：{result!r}")

        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            else:
                parts.append(f"[{item.get('type', 'unknown') if isinstance(item, dict) else 'unknown'}]")
        return "\n".join(parts), bool(result.get("isError"))

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3)
            except (asyncio.TimeoutError, ProcessLookupError):
                proc.kill()

        for task in (self._reader, self._stderr_reader):
            if task is not None and not task.done():
                task.cancel()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(McpError(f"{self.name} 连接已关闭"))
        self._pending.clear()

    # ---- 内部 ----------------------------------------------------------

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        proc = self._proc
        if proc is None or proc.returncode is not None or proc.stdin is None:
            raise McpError(f"{self.name} 未连接")

        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future

        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params

        try:
            proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._pending.pop(request_id, None)
            raise McpError(f"{self.name} 写入失败：{exc}") from exc

        try:
            return await asyncio.wait_for(future, self.timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise McpError(f"{self.name} 响应超时（{self.timeout:.0f}s）") from exc

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()

    async def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return

        while True:
            try:
                line = await proc.stdout.readline()
            except asyncio.CancelledError:
                raise
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                # 有些 server 会往 stdout 打日志，跳过而不是把连接搞死
                continue

            request_id = message.get("id")
            future = self._pending.pop(request_id, None) if isinstance(request_id, int) else None
            if future is None or future.done():
                continue  # 通知（没有 id）或已经超时的请求
            if "error" in message:
                error = message["error"]
                detail = error.get("message") if isinstance(error, dict) else str(error)
                future.set_exception(McpError(f"{self.name}: {detail}"))
            else:
                future.set_result(message.get("result"))

        for future in self._pending.values():
            if not future.done():
                future.set_exception(McpError(f"{self.name} 进程已退出：{self._stderr_summary()}"))
        self._pending.clear()

    async def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            self.stderr_tail.append(line.decode("utf-8", "replace").rstrip())
            del self.stderr_tail[:-20]

    def _stderr_summary(self) -> str:
        return " / ".join(self.stderr_tail[-3:]) or "（无 stderr 输出）"


class McpManager:
    """一组 MCP 连接的生命周期，进程内长期持有。"""

    def __init__(self, configs: list[McpServerConfig], timeout: float = 60.0) -> None:
        self.configs = configs
        self.timeout = timeout
        self.clients: list[McpClient] = []
        self.errors: list[str] = []

    async def start(self) -> list[str]:
        """逐个连接；失败的记录在 self.errors 里，不影响其他 server。"""
        for config in self.configs:
            client = McpClient(config.name, config.command, config.env, self.timeout)
            try:
                await client.start()
            except Exception as exc:  # 起不来只是少一组工具，不该拖垮 agent
                self.errors.append(f"{config.name}: {exc}")
                await client.close()
                continue
            self.clients.append(client)
        return self.errors

    async def register(self, registry: ToolRegistry) -> int:
        """把所有远端工具注册进 registry，返回注册数量。"""
        count = 0
        for client in self.clients:
            try:
                tools = await client.list_tools()
            except McpError as exc:
                self.errors.append(f"{client.name}: 拉取工具列表失败（{exc}）")
                continue

            for tool in tools:
                name = str(tool.get("name") or "").strip()
                if not name:
                    continue
                spec = ToolSpec(
                    name=f"{NAMESPACE}__{client.name}__{name}",
                    description=_describe(client.name, tool),
                    parameters=tool.get("inputSchema") or {"type": "object", "properties": {}},
                )
                registry.register_spec(spec, _make_caller(client, name), pass_arguments=True)
                count += 1
        return count

    async def close(self) -> None:
        for client in self.clients:
            await client.close()
        self.clients.clear()


def _describe(server: str, tool: dict[str, Any]) -> str:
    text = str(tool.get("description") or "").strip()
    return f"[MCP:{server}] {text}".strip()


def _make_caller(client: McpClient, remote_name: str):
    """把一次远端调用包成 registry 能直接执行的函数。

    远端返回 isError 时抛异常：registry 会统一转成 is_error 的工具结果，
    模型能看到失败原因而不是拿到一段"看起来成功"的文本。
    """

    async def call(arguments: dict[str, Any]) -> str:
        text, is_error = await client.call_tool(remote_name, arguments)
        if is_error:
            raise McpError(text or f"{client.name}/{remote_name} 执行失败")
        return text

    return call
