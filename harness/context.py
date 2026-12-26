"""上下文层：历史容器、token 预算、压缩策略。

harness 的质量差异主要在这里，所以它是独立模块而不是 agent 里的几个 if。
v0 两级压缩：
1. 旧工具结果截断成摘要（保结构、丢细节）
2. 仍超预算则按"完整单元"从最早处丢弃（assistant + 它的全部 tool 结果一起丢，
   避免留下孤立的 tool 消息导致接口报错）
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .protocol import Message, ToolCall

_CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def estimate_tokens(text: str) -> int:
    """粗估 token：中日韩字符约 1 token/字，其余字符约 4 字符/token。"""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    return cjk + (len(text) - cjk) // 4 + 1


@dataclass
class ContextStats:
    messages: int
    tokens: int
    compactions: int


class Context:
    def __init__(
        self,
        system_prompt: str,
        max_tokens: int = 32_000,
        keep_recent: int = 8,
        tool_result_limit: int = 400,
    ) -> None:
        self.system_prompt = system_prompt
        self.max_tokens = max_tokens
        self.keep_recent = keep_recent
        self.tool_result_limit = tool_result_limit
        self.messages: list[Message] = [Message.system(system_prompt)]
        self.compactions = 0
        self.dropped_messages = 0

    # ---- 读写 ----------------------------------------------------------

    def add(self, message: Message) -> None:
        self.messages.append(message)

    def reset(self) -> None:
        self.messages = [Message.system(self.system_prompt)]
        self.compactions = 0
        self.dropped_messages = 0

    def stats(self) -> ContextStats:
        return ContextStats(len(self.messages), self.tokens(), self.compactions)

    # ---- 序列化 --------------------------------------------------------
    # 只存消息与预算参数，不存模型/工具——那些属于运行时装配，换环境不该被旧会话绑死。

    def to_dict(self) -> dict[str, Any]:
        return {
            "system_prompt": self.system_prompt,
            "max_tokens": self.max_tokens,
            "keep_recent": self.keep_recent,
            "tool_result_limit": self.tool_result_limit,
            "compactions": self.compactions,
            "dropped_messages": self.dropped_messages,
            "messages": [_message_to_dict(message) for message in self.messages],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Context":
        context = cls(
            system_prompt=data["system_prompt"],
            max_tokens=int(data.get("max_tokens", 32_000)),
            keep_recent=int(data.get("keep_recent", 8)),
            tool_result_limit=int(data.get("tool_result_limit", 400)),
        )
        context.messages = [_message_from_dict(item) for item in data.get("messages", [])]
        context.compactions = int(data.get("compactions", 0))
        context.dropped_messages = int(data.get("dropped_messages", 0))
        return context

    # ---- 预算 ----------------------------------------------------------

    @staticmethod
    def _message_tokens(message: Message) -> int:
        total = 4 + estimate_tokens(message.content)
        for call in message.tool_calls:
            total += estimate_tokens(call.name) + estimate_tokens(
                json.dumps(call.arguments, ensure_ascii=False)
            )
        return total

    def tokens(self) -> int:
        return sum(self._message_tokens(m) for m in self.messages)

    def needs_compact(self) -> bool:
        return self.tokens() > self.max_tokens and len(self.messages) > self.keep_recent + 1

    # ---- 压缩 ----------------------------------------------------------

    def compact(self) -> int:
        """压缩历史，返回被丢弃的消息条数（0 表示只做了结果截断）。"""
        if len(self.messages) <= self.keep_recent + 1:
            return 0
        head, tail = self.messages[0], self.messages[-self.keep_recent :]
        middle = self.messages[1 : -self.keep_recent]

        # 上一次压缩可能留下孤立的 tool 消息（其 assistant 已被丢弃），接口会拒绝
        while middle and middle[0].role == "tool":
            middle.pop(0)

        # 一级：截断旧的工具结果，保留消息结构
        for message in middle:
            if message.role == "tool" and len(message.content) > self.tool_result_limit:
                message.content = message.content[: self.tool_result_limit] + "\n…[工具结果已压缩]"

        self.messages = [head, *middle, *tail]
        if self.tokens() <= self.max_tokens:
            self.compactions += 1
            return 0

        # 二级：按完整单元从最早处丢弃
        units: list[list[Message]] = []
        for message in middle:
            if message.role == "tool" and units and units[-1][0].role == "assistant":
                units[-1].append(message)
            else:
                units.append([message])

        dropped = 0
        while units and self._tokens_of([head, *self._flatten(units), *tail]) > self.max_tokens:
            dropped += len(units.pop(0))

        kept = self._flatten(units)
        self.messages = [head]
        if dropped:
            self.messages.append(
                Message.user(f"[上下文压缩] 更早的 {dropped} 条消息已省略，请基于剩余上下文继续。")
            )
        self.messages.extend(kept)
        self.messages.extend(tail)

        # 三级：极端情况（单条请求本身就吃满预算）下连最近结果也截断，保证收敛
        if self._tokens_of(self.messages) > self.max_tokens:
            for message in self.messages[1:]:
                if message.role == "tool" and len(message.content) > self.tool_result_limit:
                    message.content = message.content[: self.tool_result_limit] + "\n…[工具结果已压缩]"

        self.compactions += 1
        self.dropped_messages += dropped
        return dropped

    @staticmethod
    def _flatten(units: list[list[Message]]) -> list[Message]:
        return [message for unit in units for message in unit]

    def _tokens_of(self, messages: list[Message]) -> int:
        return sum(self._message_tokens(m) for m in messages)


def _message_to_dict(message: Message) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "tool_calls": [
            {"call_id": call.call_id, "name": call.name, "arguments": call.arguments}
            for call in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
    }


def _message_from_dict(data: dict[str, Any]) -> Message:
    return Message(
        role=data["role"],
        content=data.get("content", ""),
        tool_calls=[ToolCall(**item) for item in data.get("tool_calls", [])],
        tool_call_id=data.get("tool_call_id"),
    )
