"""agent 层：只做循环本身——回合编排、工具调度、停止条件、事件输出。

不直接 print、不感知 provider 格式、不管理历史细节，
这样 CLI / Web / SDK 可以复用同一个循环。
"""

from __future__ import annotations

import json
from typing import AsyncIterator, Awaitable, Callable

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

SUMMARY_SYSTEM_PROMPT = (
    "你在帮一个 agent 压缩对话历史。把下面这段早期对话压成简洁摘要，只保留：\n"
    "1) 用户的目标与约束；\n"
    "2) 已经确认的事实（文件路径、命令输出里的结论、关键数值）；\n"
    "3) 已完成的动作与结论；\n"
    "4) 尚未完成的事项。\n"
    "不要编造，不要保留寒暄，用中文写，200 字以内。"
)

# 少于这么多条就不值得为摘要付一次模型调用，直接走截断
MIN_SUMMARY_MESSAGES = 4


class Agent:
    def __init__(
        self,
        model: ModelClient,
        tools: ToolRegistry,
        context: Context | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        max_turns: int = 24,
        summarize: bool = True,
        steering: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self.model = model
        self.tools = tools
        self.context = context or Context(system_prompt)
        self.max_turns = max_turns
        self.summarize = summarize
        # 运行中插话：每轮开始前问一次，有内容就并进历史
        self.steering = steering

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
            await self._apply_steering()

            if self.context.needs_compact():
                # 先用模型把早期段落压成摘要，压不动才走"截断 + 丢弃"
                usage = _merge_usage(usage, await self._summarize_history())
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

    async def _apply_steering(self) -> None:
        """把用户在运行中追加的指令并进历史。

        时机必须是"每轮开始"：上一轮的 tool 结果已经就位，
        在这里插 user 消息不会破坏 assistant.tool_calls 与 tool 的配对。
        """
        if self.steering is None:
            return
        text = await self.steering()
        if text and text.strip():
            self.context.add(Message.user(text.strip()))

    async def _summarize_history(self) -> dict[str, int]:
        """把早期对话压成摘要，返回这次摘要调用花掉的 token。

        摘要失败（网络、额度）不能影响主流程：直接返回空，让 compact() 用截断兜底。
        这次调用同样经过 model 层，所以会照常写进 trace——回放时顺序一致。
        """
        if not self.summarize:
            return {}
        prefix = self.context.prefix_for_summary()
        if len(prefix) < MIN_SUMMARY_MESSAGES:
            return {}

        request = [
            Message.system(SUMMARY_SYSTEM_PROMPT),
            Message.user(_render_history(prefix)),
        ]
        parts: list[str] = []
        usage: dict[str, int] = {}
        try:
            async for item in self.model.stream(request, []):
                if isinstance(item, TextDelta):
                    parts.append(item.text)
                elif isinstance(item, ModelDone):
                    usage = item.response.usage
        except ModelError:
            return {}

        summary = "".join(parts).strip()
        if not summary:
            return {}
        self.context.apply_summary(len(prefix), summary)
        return usage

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


def _render_history(messages: list[Message]) -> str:
    """把早期消息转成纯文本交给摘要模型，不带工具声明——它是来写摘要的，不是来干活的。"""
    blocks: list[str] = []
    for message in messages:
        if message.role == "tool":
            blocks.append(f"工具结果：{_clip(message.content, 300)}")
            continue
        if message.tool_calls:
            calls = "；".join(
                f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"
                for call in message.tool_calls
            )
            blocks.append(f"助手：{_clip(message.content, 200)}\n调用工具：{calls}")
            continue
        role = "用户" if message.role == "user" else "助手"
        blocks.append(f"{role}：{_clip(message.content, 400)}")
    return "\n\n".join(blocks)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"
