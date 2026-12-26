"""协议层：harness 内部唯一的契约。

model / tools / context / agent 之间只通过本模块的数据结构通信，
依赖方向单向向下：本模块不 import 其他模块，不做 IO，也不认识任何 provider。

provider 的具体编码（OpenAI 的 tool_calls JSON 字符串、Anthropic 的 tool_use block）
一律放在各自的客户端里，这样加第二家 provider 时不需要改协议、循环和工具。

注：文件名用 protocol.py 而不是 types.py，避免遮蔽标准库 types
（很多第三方库会 `import types`，同名文件会把它劫持）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Union

Role = Literal["system", "user", "assistant", "tool"]


@dataclass
class ToolCall:
    """模型发起的一次工具调用，arguments 已反序列化为对象。

    约定：如果模型给出的参数不是合法 JSON，解析方应将原文放进
    {"__raw_arguments__": "..."}，由 tools 层作为错误回灌给模型自我修正，
    而不是让进程崩掉。
    """

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSpec:
    """暴露给模型的工具声明（与 provider 无关的中间形态）。"""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolResult:
    """一次工具执行的结果，最终会作为 tool 消息回灌给模型。"""

    call_id: str
    name: str
    content: str
    is_error: bool = False
    duration_ms: int = 0


@dataclass
class ModelResponse:
    """一次模型调用的最终产物，provider 差异在这一层已经抹平。"""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class Message:
    """归一化消息。第二家 provider 只需要在自己的客户端里做编码，不动这里。"""

    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None

    @classmethod
    def system(cls, text: str) -> "Message":
        return cls(role="system", content=text)

    @classmethod
    def user(cls, text: str) -> "Message":
        return cls(role="user", content=text)

    @classmethod
    def assistant(cls, content: str, tool_calls: list[ToolCall] | None = None) -> "Message":
        return cls(role="assistant", content=content, tool_calls=tool_calls or [])

    @classmethod
    def tool(cls, result: ToolResult) -> "Message":
        return cls(role="tool", content=result.content, tool_call_id=result.call_id)


# ---- 流式增量 ----------------------------------------------------------


@dataclass(frozen=True)
class TextDelta:
    """模型输出的一个文本增量。"""

    text: str


@dataclass(frozen=True)
class ModelDone:
    """流结束，携带本轮完整响应。"""

    response: ModelResponse


ModelEvent = Union[TextDelta, ModelDone]


# ---- agent 对外事件 ----------------------------------------------------
# 循环 yield 事件而不是 print，CLI / Web / SDK 才能复用同一套循环。


@dataclass(frozen=True)
class TurnStart:
    turn: int


@dataclass(frozen=True)
class ToolCallEvent:
    call: ToolCall


@dataclass(frozen=True)
class ToolResultEvent:
    result: ToolResult


@dataclass(frozen=True)
class TurnEnd:
    turn: int
    reason: str  # assistant / max_turns / truncated / error
    usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ErrorEvent:
    message: str
    recoverable: bool = False


Event = Union[TurnStart, TextDelta, ToolCallEvent, ToolResultEvent, TurnEnd, ErrorEvent]
