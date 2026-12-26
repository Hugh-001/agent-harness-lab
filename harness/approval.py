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
from typing import Any, Callable

from .protocol import ToolCall

# 只读工具不需要打断用户
SAFE_TOOLS = frozenset({"read_file"})

# 命中这些模式的 bash 命令在审批时标红，但仍然由用户决定
DANGEROUS_PATTERN = re.compile(
    r"rm\s+(-\w+\s+)*/|sudo\b|mkfs\b|dd\s+if=|>\s*/dev/sd|:\s*\(\s*\)\s*\{"
)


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

    - 超时按拒绝处理：用户关掉页面后 run 不能永久挂住
    - abort() 在取消 run 时调用，一次性释放所有等待中的确认
    - remember=True 表示"本会话内该工具总是允许"
    """

    def __init__(
        self,
        on_request: Callable[[ApprovalRequest], Any] | None = None,
        timeout: float = 300.0,
        always_allow: frozenset[str] | set[str] = SAFE_TOOLS,
    ) -> None:
        self.on_request = on_request
        self.timeout = timeout
        self.always_allow = set(always_allow)
        self._remembered: set[str] = set()
        self._pending: dict[str, tuple[asyncio.Future[bool], str]] = {}

    async def __call__(self, call: ToolCall) -> bool:
        if call.name in self.always_allow or call.name in self._remembered:
            return True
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


__all__ = ["ApprovalGate", "ApprovalRequest", "SAFE_TOOLS", "is_dangerous"]
