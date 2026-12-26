"""agent 层：只做循环本身——回合编排、工具调度、停止条件、事件输出。

不直接 print、不感知 provider 格式、不管理历史细节，
这样 CLI / Web / SDK 可以复用同一个循环。
"""

from __future__ import annotations

from typing import AsyncIterator

from .context import Context
from .model import ModelClient, ModelError
from .protocol import (
    ErrorEvent,
    Event,
    Message,
    ModelDone,
    TextDelta,
    ToolCallEvent,
    ToolResultEvent,
    TurnEnd,
    TurnStart,
)
from .tools import ToolRegistry

DEFAULT_SYSTEM_PROMPT = (
    "你是一个通用 agent，通过工具完成用户的任务。\n"
    "原则：先用工具确认事实再下结论；每次只做必要的调用；"
    "任务完成后用简洁的中文说明你做了什么以及结果。"
)


class Agent:
    def __init__(
        self,
        model: ModelClient,
        tools: ToolRegistry,
        context: Context | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        max_turns: int = 24,
    ) -> None:
        self.model = model
        self.tools = tools
        self.context = context or Context(system_prompt)
        self.max_turns = max_turns

    async def run(self, user_input: str) -> AsyncIterator[Event]:
        """推进一轮用户请求，直到模型给出最终答复或触达停止条件。"""
        self.context.add(Message.user(user_input))
        try:
            async for event in self._turn_loop():
                yield event
        finally:
            self._close_open_turn()

    async def _turn_loop(self) -> AsyncIterator[Event]:
        usage: dict[str, int] = {}

        for turn in range(1, self.max_turns + 1):
            yield TurnStart(turn)

            if self.context.needs_compact():
                self.context.compact()

            response = None
            try:
                async for item in self.model.stream(self.context.messages, self.tools.specs()):
                    if isinstance(item, TextDelta):
                        yield item
                    elif isinstance(item, ModelDone):
                        response = item.response
            except ModelError as exc:
                yield ErrorEvent(f"模型调用失败：{exc}")
                yield TurnEnd(turn, "error", usage)
                return

            if response is None:
                yield ErrorEvent("模型没有返回有效响应")
                yield TurnEnd(turn, "error", usage)
                return

            usage = _merge_usage(usage, response.usage)
            self.context.add(Message.assistant(response.content, response.tool_calls))

            if not response.tool_calls:
                if response.finish_reason == "length":
                    # 被 max_tokens 截断：不能当成正常结束，否则用户会拿到半截答案
                    yield ErrorEvent("输出被 max_tokens 截断，本轮回答不完整")
                    yield TurnEnd(turn, "truncated", usage)
                    return
                yield TurnEnd(turn, "assistant", usage)
                return

            for call in response.tool_calls:
                yield ToolCallEvent(call)

            results = await self.tools.execute_many(response.tool_calls)
            for result in results:
                self.context.add(Message.tool(result))
                yield ToolResultEvent(result)

        yield TurnEnd(self.max_turns, "max_turns", usage)

    def _close_open_turn(self) -> None:
        """中断（Ctrl-C / 取消）后收尾历史。

        此时 user 或 tool 消息已经写入、assistant 还没生成，若直接开始下一轮，
        历史里会出现连续 user 消息或孤立 tool 消息，接口可能报错。补一条占位回复，
        让消息序列始终成对，同时让模型知道上一轮是被人为打断的。
        """
        if len(self.context.messages) <= 1:
            return
        if self.context.messages[-1].role in {"user", "tool"}:
            self.context.add(Message.assistant("[本轮被中断，未生成完整回复]"))


def _merge_usage(total: dict[str, int], delta: dict[str, int]) -> dict[str, int]:
    merged = dict(total)
    for key, value in (delta or {}).items():
        if isinstance(value, int):
            merged[key] = merged.get(key, 0) + value
    return merged
