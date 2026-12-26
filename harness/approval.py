"""审批层：把"等人点头"抽象成可插拔的异步钩子。

`ToolRegistry` 只认 `async (ToolCall) -> bool` 这个签名，谁回答它不关心：
- CLI 用终端 input（见 cli.py，交互体验必须就地读键盘）
- Web 用 ApprovalGate：请求交给前端渲染，等 POST 回来的结果

审批**策略**（哪些工具免审、哪些命令要标红）放在这里，
避免每个前端各写一份，改规则时漏改一处。
"""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from typing import Any, Callable, Literal

from .protocol import ToolCall

# 只读工具：只读文件系统或网络，任何权限模式下都直接放行
READ_ONLY_TOOLS = frozenset({"read_file", "list_dir", "glob", "grep", "web_fetch"})

# 无副作用工具：只读 + 纯状态类（todo 清单），不需要打断用户
SAFE_TOOLS = READ_ONLY_TOOLS | {"todo_write"}

# 会写文件的工具：accept_edits 模式下放行，bash 仍需确认
FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file"})

PermissionMode = Literal["read_only", "default", "accept_edits", "auto"]
PERMISSION_MODES: tuple[str, ...] = ("read_only", "default", "accept_edits", "auto")
DEFAULT_MODE = "default"

# allow：直接执行；ask：交给前端确认；deny：拒绝并把理由回灌给模型
Decision = Literal["allow", "ask", "deny"]

# 命中这些模式的 bash 命令在审批时标红，但仍然由用户决定
DANGEROUS_PATTERN = re.compile(
    r"rm\s+(-\w+\s+)*/|sudo\b|mkfs\b|dd\s+if=|>\s*/dev/sd|:\s*\(\s*\)\s*\{"
)


def normalize_mode(value: str | None) -> str:
    """非法或未设置的模式一律回落 default，避免拼错就意外变成全放行。"""
    return value if value in PERMISSION_MODES else DEFAULT_MODE


def decide(mode: str, call: ToolCall) -> Decision:
    """四档权限的唯一判定入口，CLI 与 Web 共用，改规则只改这里。"""
    mode = normalize_mode(mode)
    if mode == "auto":
        return "allow"
    if call.name in SAFE_TOOLS:
        return "allow"
    if mode == "read_only":
        return "deny"
    if mode == "accept_edits" and call.name in FILE_WRITE_TOOLS:
        return "allow"
    return "ask"


def deny_message(mode: str) -> str:
    """拒绝理由会作为工具结果回灌，模型据此换方案而不是原地重试。"""
    if normalize_mode(mode) == "read_only":
        return (
            "执行被拒绝：当前为只读模式，只能读取文件。"
            "请让用户切换到「需要确认」或「自动接受编辑」后再试。"
        )
    return "执行被拒绝：当前权限模式不允许该操作。"


def is_dangerous(call: ToolCall) -> bool:
    """只有 bash 会判危险：其它工具的参数无法静态看出副作用。"""
    if call.name != "bash":
        return False
    return bool(DANGEROUS_PATTERN.search(str(call.arguments.get("command", ""))))


@dataclass(frozen=True)
class ApprovalRequest:
    """交给前端渲染的一次确认请求。arguments 原样给出，由前端决定怎么展示。"""

    call_id: str
    name: str
    arguments: dict[str, Any]
    dangerous: bool = False


class ApprovalGate:
    """基于 Future 的审批：请求发出去，等前端 resolve() 回填。

    - 模式决定"放行 / 询问 / 拒绝"，询问之后的交互才由前端负责
    - 超时按拒绝处理：用户关掉页面后 run 不能永久挂住
    - abort() 在取消 run 时调用，一次性释放所有等待中的确认
    - remember=True 表示"本会话内该工具总是允许"
    """

    def __init__(
        self,
        on_request: Callable[[ApprovalRequest], Any] | None = None,
        timeout: float = 300.0,
        mode: str = DEFAULT_MODE,
        always_allow: frozenset[str] | set[str] | None = None,
    ) -> None:
        self.on_request = on_request
        self.timeout = timeout
        self.mode = normalize_mode(mode)
        # 显式传入集合时叠加在模式之上，便于测试与特殊入口
        self.always_allow = set(always_allow or ())
        self._remembered: set[str] = set()
        self._pending: dict[str, tuple[asyncio.Future[bool], str]] = {}

    async def __call__(self, call: ToolCall) -> bool | str:
        if call.name in self.always_allow or call.name in self._remembered:
            return True
        verdict = decide(self.mode, call)
        if verdict == "allow":
            return True
        if verdict == "deny":
            return deny_message(self.mode)
        if self.on_request is None:
            # 没有任何接管方，就没人能确认——按拒绝处理而不是悄悄放行
            return False

        request = ApprovalRequest(
            call_id=call.call_id,
            name=call.name,
            arguments=dict(call.arguments),
            dangerous=is_dangerous(call),
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[call.call_id] = (future, call.name)
        try:
            # on_request 允许同步或异步：异步实现能保证事件先发出去再等结果
            produced = self.on_request(request)
            if inspect.isawaitable(produced):
                await produced
            return await asyncio.wait_for(future, self.timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self._pending.pop(call.call_id, None)

    def resolve(self, call_id: str, approved: bool, remember: bool = False) -> bool:
        """前端回填结果。call_id 已失效（超时 / 已取消 / 已回答）时返回 False。"""
        item = self._pending.get(call_id)
        if item is None:
            return False
        future, name = item
        if future.done():
            return False
        if remember and approved:
            self._remembered.add(name)
        future.set_result(approved)
        return True

    def abort(self) -> int:
        """取消 run：所有等待中的确认一律按拒绝处理，返回被释放的条数。"""
        released = 0
        for future, _ in list(self._pending.values()):
            if not future.done():
                future.set_result(False)
                released += 1
        return released

    @property
    def pending(self) -> list[str]:
        return list(self._pending)


__all__ = [
    "ApprovalGate",
    "ApprovalRequest",
    "DEFAULT_MODE",
    "FILE_WRITE_TOOLS",
    "PERMISSION_MODES",
    "READ_ONLY_TOOLS",
    "SAFE_TOOLS",
    "decide",
    "deny_message",
    "is_dangerous",
    "normalize_mode",
]
