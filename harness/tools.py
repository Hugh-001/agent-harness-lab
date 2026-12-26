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
- 内置工具：bash / 文件读写改 / 目录与搜索 / todo / 抓网页
"""

from __future__ import annotations

import asyncio
import difflib
import html
import inspect
import ipaddress
import json
import re
import socket
import subprocess
import time
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator
from urllib.parse import urlparse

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
        approve: Callable[[ToolCall], Awaitable[bool | str]] | None = None,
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
        if self._approve is not None:
            # 钩子返回 True 放行、False 通用拒绝、字符串则是具体拒绝理由
            verdict = await self._approve(call)
            if verdict is not True:
                reason = verdict if isinstance(verdict, str) else "用户拒绝执行该工具调用"
                return ToolResult(call.call_id, call.name, reason, is_error=True)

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


class ListDirArgs(BaseModel):
    """列出目录内容：目录名带 /，文件带字节数，自动跳过依赖与缓存目录。"""

    path: str = Field(default=".", description="相对于 workspace 的目录")
    depth: int = Field(default=1, ge=1, le=3, description="递归深度，1 表示只看当前层")
    limit: int = Field(default=200, ge=1, le=1000, description="最多返回多少条")


class GlobArgs(BaseModel):
    """按通配符查找文件，返回相对路径，按修改时间从新到旧。"""

    pattern: str = Field(description="glob 模式，如 **/*.py 或 src/*.ts")
    path: str = Field(default=".", description="搜索起点目录，相对于 workspace")
    limit: int = Field(default=200, ge=1, le=1000, description="最多返回多少个文件")


class GrepArgs(BaseModel):
    """在文件内容里按正则搜索，返回 路径:行号: 内容。"""

    pattern: str = Field(description="Python 正则表达式")
    path: str = Field(default=".", description="搜索起点目录，相对于 workspace")
    glob: str | None = Field(default=None, description="只搜匹配该 glob 的文件，如 *.py")
    max_results: int = Field(default=50, ge=1, le=500, description="最多返回多少条命中")
    context: int = Field(default=0, ge=0, le=5, description="每条命中附带前后几行")


class TodoWriteArgs(BaseModel):
    """维护本次任务的待办清单（全量覆盖），用它跟踪多步任务的进度。

    每项形如 {"content": "任务描述", "status": "pending|in_progress|completed"}，
    同一时刻最多一个 in_progress。
    """

    todos: list[dict[str, Any]] = Field(description="完整清单，不是增量")


class WebFetchArgs(BaseModel):
    """抓取一个网页并转成纯文本（不执行 JS），用于查资料。"""

    url: str = Field(description="http 或 https 链接")
    max_chars: int = Field(default=8000, ge=500, le=40000, description="最多返回多少字符")


# 依赖与缓存目录不参与列举、查找和搜索，否则结果会被 node_modules 淹没
SKIP_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", "dist", ".next", ".mypy_cache", ".ruff_cache"}
)

# 单个文件参与 grep 的上限，避免误扫大数据文件
MAX_SCAN_BYTES = 1_000_000

# grep 一次最多扫描多少个文件，防止在超大仓库里卡住
MAX_SCAN_FILES = 2000

# diff 回填给模型的长度上限
MAX_DIFF_CHARS = 4000


def _skipped(path: Path, base: Path) -> bool:
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        parts = path.parts
    return any(part in SKIP_DIRS for part in parts)


def _unified_diff(path: str, before: str, after: str) -> str:
    """生成 unified diff 回填给模型，也让界面能直接看到改了什么。"""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
            n=3,
        )
    )
    if not lines:
        return ""
    text = "\n".join(lines)
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + f"\n…[diff 已截断，原始长度 {len(text)} 字符]"
    return text


def _ensure_public_url(url: str) -> None:
    """只允许 http/https，且解析后不能落在内网/回环地址上（最基础的 SSRF 防护）。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("只支持 http/https 链接")
    host = parsed.hostname
    if not host:
        raise ValueError("链接缺少主机名")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ValueError(f"无法解析主机 {host}：{exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"拒绝访问内网地址：{ip}")


def _html_to_text(raw: str) -> str:
    """极简 HTML 转文本：去掉脚本样式与标签，不引 readability 这类重依赖。"""
    raw = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def register_builtin(
    registry: ToolRegistry,
    workspace: str | Path,
    sandbox: "SandboxConfig | None" = None,
) -> None:
    """注册全部内置工具，全部限制在 workspace 内（web_fetch 除外）。

    bash 默认套 landlock 沙箱（`AGENT_SANDBOX=on/auto/off`）；
    文件与搜索工具靠 resolve() 做路径校验，不需要沙箱。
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

    def display(path: Path) -> str:
        return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)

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

    @registry.register
    def list_dir(args: ListDirArgs) -> str:
        base = resolve(args.path)
        if not base.exists():
            return f"目录不存在：{args.path}"
        if not base.is_dir():
            return f"不是目录：{args.path}"

        rows: list[str] = []
        queue: list[tuple[Path, int]] = [(base, 0)]
        while queue and len(rows) < args.limit:
            current, level = queue.pop(0)
            try:
                entries = sorted(current.iterdir(), key=lambda p: (p.is_file(), p.name))
            except OSError as exc:
                rows.append(f"{'  ' * level}[无法读取] {exc}")
                continue
            for entry in entries:
                if len(rows) >= args.limit:
                    break
                name = entry.name
                if entry.is_dir():
                    if name in SKIP_DIRS:
                        continue
                    rows.append(f"{'  ' * level}{name}/")
                    if level + 1 < args.depth:
                        queue.append((entry, level + 1))
                else:
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        size = 0
                    rows.append(f"{'  ' * level}{name}  {size}")
        if not rows:
            return "（空目录）"
        if len(rows) >= args.limit:
            rows.append(f"…[已达上限 {args.limit} 条，可能还有更多]")
        return "\n".join(rows)

    @registry.register
    def glob(args: GlobArgs) -> str:
        base = resolve(args.path)
        if not base.is_dir():
            return f"不是目录：{args.path}"
        try:
            matches = [
                item
                for item in base.glob(args.pattern)
                if item.is_file() and not _skipped(item, base)
            ]
        except (ValueError, OSError) as exc:
            return f"glob 模式无效：{exc}"
        try:
            matches.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        except OSError:
            matches.sort()
        rows = [display(item) for item in matches[: args.limit]]
        if not rows:
            return "（没有匹配的文件）"
        if len(matches) > args.limit:
            rows.append(f"…[共 {len(matches)} 个匹配，只显示前 {args.limit} 个]")
        return "\n".join(rows)

    @registry.register
    def grep(args: GrepArgs) -> str:
        try:
            pattern = re.compile(args.pattern)
        except re.error as exc:
            return f"正则表达式无效：{exc}"
        base = resolve(args.path)
        if base.is_file():
            files: Iterator[Path] = iter([base])
            scan_root = base.parent
        elif base.is_dir():
            files = base.rglob(args.glob or "*")
            scan_root = base
        else:
            return f"路径不存在：{args.path}"

        hits: list[str] = []
        scanned = 0
        for path in files:
            if not path.is_file() or _skipped(path, scan_root):
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                hits.append(f"…[已扫描 {MAX_SCAN_FILES} 个文件，提前停止]")
                break
            try:
                if path.stat().st_size > MAX_SCAN_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "\x00" in text[:1024]:
                continue
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not pattern.search(line):
                    continue
                start = max(0, index - args.context)
                end = min(len(lines), index + args.context + 1)
                for offset in range(start, end):
                    marker = ":" if offset == index else "-"
                    hits.append(f"{display(path)}{marker}{offset + 1}{marker} {lines[offset]}")
                if len(hits) >= args.max_results:
                    break
            if len(hits) >= args.max_results:
                break
        if not hits:
            return "（没有匹配）"
        suffix = f"\n…[已达上限 {args.max_results} 条]" if len(hits) >= args.max_results else ""
        return "\n".join(hits) + suffix

    @registry.register
    def todo_write(args: TodoWriteArgs) -> str:
        if not args.todos:
            return "清单为空，未写入"
        marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
        rows: list[str] = []
        running = 0
        for index, item in enumerate(args.todos, 1):
            if not isinstance(item, dict):
                return f'第 {index} 项格式不对，应为 {{"content": "...", "status": "pending"}}'
            content = str(item.get("content") or "").strip()
            status = str(item.get("status") or "pending").strip()
            if not content:
                return f"第 {index} 项缺少 content"
            if status not in marks:
                return f"第 {index} 项 status 非法：{status}（只能是 pending / in_progress / completed）"
            if status == "in_progress":
                running += 1
            rows.append(f"{marks[status]} {index}. {content}")
        if running > 1:
            return f"同时只能有一个 in_progress，当前有 {running} 个，请调整后重写"
        done = sum(1 for item in args.todos if str(item.get("status")) == "completed")
        rows.append(f"\n进度：{done}/{len(args.todos)} 完成")
        return "\n".join(rows)

    @registry.register
    async def web_fetch(args: WebFetchArgs) -> str:
        # DNS 解析是阻塞调用，放线程里做，别卡住事件循环
        await asyncio.to_thread(_ensure_public_url, args.url)
        try:
            import httpx
        except ImportError:  # pragma: no cover - 依赖缺失时给出可操作提示
            return "缺少 httpx 依赖，请先执行 pip install -r requirements.txt"
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            response = await client.get(args.url, headers={"User-Agent": "agent-harness/1.0"})
        if response.status_code >= 400:
            return f"抓取失败：HTTP {response.status_code}"
        if int(response.headers.get("content-length") or 0) > 2_000_000:
            return "抓取失败：页面超过 2MB，请换更小的链接"
        content_type = response.headers.get("content-type", "")
        text = _html_to_text(response.text) if "html" in content_type else response.text
        if not text.strip():
            return "（页面没有可读文本，可能需要浏览器渲染）"
        if len(text) > args.max_chars:
            text = text[: args.max_chars] + f"\n…[已截断，原始长度 {len(text)} 字符]"
        return f"URL：{args.url}\nHTTP {response.status_code}\n\n{text.strip()}"

    @registry.register(lock=lambda args: path_key(args.path))
    def write_file(args: WriteFileArgs) -> str:
        target = resolve(args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        before = ""
        if target.exists():
            before = target.read_text(encoding="utf-8", errors="replace")
        target.write_text(args.content, encoding="utf-8")
        head = f"已写入 {display(target)}，{len(args.content)} 字符"
        diff = _unified_diff(display(target), before, args.content)
        return f"{head}\n{diff}" if diff else f"{head}（内容无变化）"

    @registry.register(lock=lambda args: path_key(args.path))
    def edit_file(args: EditFileArgs) -> str:
        target = resolve(args.path)
        text = target.read_text(encoding="utf-8")
        count = text.count(args.old_string)
        if count == 0:
            return f"未找到匹配内容，文件未修改：{args.path}"
        if count > 1:
            return f"old_string 出现 {count} 次，不唯一，请提供更多上下文后再试"
        after = text.replace(args.old_string, args.new_string, 1)
        target.write_text(after, encoding="utf-8")
        return f"已替换 {display(target)} 中的 1 处内容\n{_unified_diff(display(target), text, after)}"
