"""工具层：声明生成、注册表、执行、内置工具。

工具参数用 pydantic BaseModel 定义，一份定义同时提供三样东西：
1. 给模型的 JSON schema（model_json_schema）
2. 执行前的运行时校验（字段缺失、类型不符、取值范围）
3. IDE 里的参数补全

四段职责刻意分开放：
- schema 生成：从 Args 模型推导，不手写 JSON
- 注册表：模型能看见哪些工具
- 执行器：审批、超时、异常归一化、输出截断、校验失败回灌
- 并发控制：按锁 key 串行冲突操作，未声明锁的工具完全并行
- 内置工具：bash / 文件读写改
"""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import time
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field, ValidationError

from .protocol import ToolCall, ToolResult, ToolSpec
from .sandbox import SandboxConfig


def _args_model(fn: Callable[..., Any]) -> type[BaseModel] | None:
    """从函数签名里找出唯一的 Args 模型。"""
    params = list(inspect.signature(fn).parameters.values())
    if len(params) != 1:
        return None
    hint = typing.get_type_hints(fn).get(params[0].name)
    if isinstance(hint, type) and issubclass(hint, BaseModel):
        return hint
    return None


def _strip_titles(schema: Any) -> Any:
    """去掉 pydantic 自动加的 title，减少无意义的 token 占用。"""
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_strip_titles(item) for item in schema]
    return schema


def build_spec(fn: Callable[..., Any], name: str | None = None) -> ToolSpec:
    """从 Args 模型和函数 docstring 生成工具声明。"""
    model = _args_model(fn)
    if model is not None:
        # 模型类的 docstring 就是工具描述，Field 的 description 就是参数描述
        description = (inspect.getdoc(model) or inspect.getdoc(fn) or "").strip()
        parameters = _strip_titles(model.model_json_schema())
    else:
        description = (inspect.getdoc(fn) or "").strip()
        parameters = {"type": "object", "properties": {}}
    return ToolSpec(name=name or fn.__name__, description=description, parameters=parameters)


@dataclass
class Tool:
    spec: ToolSpec
    fn: Callable[..., Any]
    model: type[BaseModel] | None
    is_async: bool
    lock_key: Callable[[Any], str] | None = None
    # 外部工具（MCP）的 schema 不来自 pydantic，直接把原始 arguments 字典传进去
    pass_arguments: bool = False


class ToolRegistry:
    def __init__(
        self,
        approve: Callable[[ToolCall], Awaitable[bool]] | None = None,
        timeout: float = 300.0,
        max_output: int = 20_000,
    ) -> None:
        self._tools: dict[str, Tool] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._approve = approve
        self.timeout = timeout
        self.max_output = max_output

    def register(
        self,
        fn: Callable[..., Any] | None = None,
        name: str | None = None,
        lock: Callable[[Any], str] | None = None,
    ) -> Any:
        """可作装饰器：`@registry.register` 或 `@registry.register(lock=...)`。

        lock 是锁 key 生成函数，接收已校验的 Args 模型。同 key 串行、不同 key 并发，
        不声明则完全并行——只读工具就该什么都不加。
        """
        if fn is None:
            return lambda target: self.register(target, name=name, lock=lock)

        spec = build_spec(fn, name)
        self._tools[spec.name] = Tool(
            spec=spec,
            fn=fn,
            model=_args_model(fn),
            is_async=inspect.iscoroutinefunction(fn),
            lock_key=lock,
        )
        return fn

    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    def register_spec(
        self,
        spec: ToolSpec,
        fn: Callable[..., Any],
        lock: Callable[[Any], str] | None = None,
        pass_arguments: bool = False,
    ) -> None:
        """注册一个现成的 ToolSpec。

        给 MCP 这类"schema 由外部提供"的工具用：它们的 inputSchema 已经是 JSON Schema，
        套不进 pydantic 的 Args 模型，所以执行时把 arguments 字典原样交给 fn。
        """
        self._tools[spec.name] = Tool(
            spec=spec,
            fn=fn,
            model=None,
            is_async=inspect.iscoroutinefunction(fn),
            lock_key=lock,
            pass_arguments=pass_arguments,
        )

    def __len__(self) -> int:
        return len(self._tools)

    async def execute(self, call: ToolCall) -> ToolResult:
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResult(call.call_id, call.name, f"未知工具：{call.name}", is_error=True)
        if "__raw_arguments__" in call.arguments:
            return ToolResult(
                call.call_id,
                call.name,
                "参数不是合法 JSON，请重新生成本次工具调用："
                + str(call.arguments["__raw_arguments__"])[:300],
                is_error=True,
            )
        if self._approve is not None and not await self._approve(call):
            return ToolResult(call.call_id, call.name, "用户拒绝执行该工具调用", is_error=True)

        args: tuple[Any, ...] = ()
        if tool.model is not None:
            try:
                args = (tool.model.model_validate(call.arguments),)
            except ValidationError as exc:
                # 校验失败作为工具结果回灌，模型能看到具体哪个字段错了并自我修正
                return ToolResult(
                    call.call_id, call.name, f"参数校验失败：{_format_errors(exc)}", is_error=True
                )
        elif tool.pass_arguments:
            # 外部工具的 schema 由对端负责校验，这里只保证类型是字典
            args = (dict(call.arguments),)

        started = time.monotonic()
        # 只对声明了锁的工具做串行化：不同 key 仍然并发，同 key 才排队。
        # 超时从真正开始执行算起，排队等待不计入，避免误报超时。
        key = tool.lock_key(args[0]) if (tool.lock_key is not None and args) else None
        try:
            if key is None:
                raw = await self._invoke(tool, args)
            else:
                async with self._lock_for(key):
                    raw = await self._invoke(tool, args)
        except asyncio.TimeoutError:
            return ToolResult(
                call.call_id, call.name, f"工具执行超时（{self.timeout:.0f}s）", is_error=True,
                duration_ms=_elapsed_ms(started),
            )
        except Exception as exc:
            return ToolResult(
                call.call_id, call.name, f"{type(exc).__name__}: {exc}", is_error=True,
                duration_ms=_elapsed_ms(started),
            )

        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
        if len(text) > self.max_output:
            text = text[: self.max_output] + f"\n…[输出已截断，原始长度 {len(text)} 字符]"
        return ToolResult(call.call_id, call.name, text, duration_ms=_elapsed_ms(started))

    async def _invoke(self, tool: Tool, args: tuple[Any, ...]) -> Any:
        if tool.is_async:
            return await asyncio.wait_for(tool.fn(*args), self.timeout)
        return await asyncio.wait_for(asyncio.to_thread(tool.fn, *args), self.timeout)

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def execute_many(self, calls: list[ToolCall]) -> list[ToolResult]:
        """同一轮内的工具调用并发执行，结果顺序与调用顺序一致。"""
        return list(await asyncio.gather(*(self.execute(call) for call in calls)))


def _format_errors(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:6]:
        location = ".".join(str(item) for item in err["loc"]) or "参数"
        parts.append(f"{location}: {err['msg']}")
    return "；".join(parts)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# ---------------------------------------------------------------- 内置工具


class BashArgs(BaseModel):
    """在工作目录执行 shell 命令，返回退出码与输出。

    默认在 landlock 沙箱内运行：只能写工作目录和 /tmp，读和执行不受限。
    """

    command: str = Field(description="要执行的 shell 命令")
    timeout: int = Field(default=120, ge=1, le=600, description="超时秒数，默认 120")


class ReadFileArgs(BaseModel):
    """读取文本文件，返回带行号的内容。"""

    path: str = Field(description="相对于 workspace 的文件路径")
    start_line: int = Field(default=1, ge=1, description="起始行号，从 1 开始")
    max_lines: int = Field(default=400, ge=1, le=2000, description="最多返回多少行")


class WriteFileArgs(BaseModel):
    """创建或覆盖写入文件，父目录不存在会自动创建。"""

    path: str = Field(description="相对于 workspace 的文件路径")
    content: str = Field(description="要写入的完整内容")


class EditFileArgs(BaseModel):
    """精确替换文件中的一段文本，old_string 必须在文件中唯一出现。"""

    path: str = Field(description="相对于 workspace 的文件路径")
    old_string: str = Field(description="要被替换的原文，必须唯一匹配")
    new_string: str = Field(description="替换后的文本")


def register_builtin(
    registry: ToolRegistry,
    workspace: str | Path,
    sandbox: "SandboxConfig | None" = None,
) -> None:
    """注册 v0 内置工具：bash + 文件读写改。全部限制在 workspace 内。

    bash 默认套 landlock 沙箱（`AGENT_SANDBOX=on/auto/off`）；
    文件工具靠 resolve() 做路径校验，不需要沙箱。
    """
    root = Path(workspace).expanduser().resolve()
    sandbox = sandbox or SandboxConfig.from_env()

    def resolve(path: str) -> Path:
        target = Path(path).expanduser()
        target = target.resolve() if target.is_absolute() else (root / target).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"路径越界，只能操作 {root} 内的文件：{path}")
        return target

    def path_key(path: str) -> str:
        # 越界路径不在这里拦，交给执行阶段报错；锁只需要一个稳定的 key
        try:
            return str(resolve(path))
        except ValueError:
            return path

    @registry.register(lock=lambda args: "shell")
    def bash(args: BashArgs) -> str:
        argv, note = sandbox.wrap(args.command, root)
        proc = subprocess.run(
            argv,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=args.timeout,
        )
        parts = [f"退出码：{proc.returncode}"]
        if proc.stdout:
            parts.append(f"stdout:\n{proc.stdout.rstrip()}")
        if proc.stderr:
            parts.append(f"stderr:\n{proc.stderr.rstrip()}")
        if not proc.stdout and not proc.stderr:
            parts.append("（无输出）")
        # 本该隔离却没隔离时必须说清楚，不能让模型和用户以为跑在沙箱里
        if note:
            parts.append(note)
        return "\n".join(parts)

    @registry.register
    def read_file(args: ReadFileArgs) -> str:
        target = resolve(args.path)
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = args.start_line - 1
        chunk = lines[start : start + args.max_lines]
        body = "\n".join(f"{start + i + 1:>5}\t{line}" for i, line in enumerate(chunk))
        if start + len(chunk) < len(lines):
            body += f"\n…[共 {len(lines)} 行，已截断]"
        return body or "（空文件）"

    @registry.register(lock=lambda args: path_key(args.path))
    def write_file(args: WriteFileArgs) -> str:
        target = resolve(args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.content, encoding="utf-8")
        return f"已写入 {target.relative_to(root)}，{len(args.content)} 字符"

    @registry.register(lock=lambda args: path_key(args.path))
    def edit_file(args: EditFileArgs) -> str:
        target = resolve(args.path)
        text = target.read_text(encoding="utf-8")
        count = text.count(args.old_string)
        if count == 0:
            return f"未找到匹配内容，文件未修改：{args.path}"
        if count > 1:
            return f"old_string 出现 {count} 次，不唯一，请提供更多上下文后再试"
        target.write_text(text.replace(args.old_string, args.new_string, 1), encoding="utf-8")
        return f"已替换 {target.relative_to(root)} 中的 1 处内容"
