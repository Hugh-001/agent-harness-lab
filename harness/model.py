"""模型层：基于 openai 官方 SDK 的流式调用与响应归一化。

DeepSeek / Qwen / Moonshot / 本地 vLLM 都提供 OpenAI 兼容接口，
所以这里用 AsyncOpenAI + base_url 覆盖大部分生态。

本层职责：
1. 把协议层结构编码成 OpenAI 请求（消息、工具声明）
2. 流式解析，把分散的 tool_calls 增量拼回完整调用
3. 把 SDK 异常统一成 ModelError，上层只需要处理一种错误

重试交给 SDK（max_retries），只有"尚未吐出任何内容"时它才安全；
流已经开始后再失败，只能把错误抛给上层。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any, AsyncIterator

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from .protocol import Message, ModelDone, ModelEvent, ModelResponse, TextDelta, ToolCall, ToolSpec


class ModelError(RuntimeError):
    """模型调用失败。status 为 HTTP 状态码，0 表示连接层错误。"""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class ModelConfig:
    api_key: str
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    temperature: float = 0.0
    max_tokens: int = 8192
    timeout: float = 300.0
    max_retries: int = 2
    # 部分 OpenAI 兼容网关不支持 stream_options，报 400 时关掉即可
    include_usage: bool = True


def to_openai_messages(messages: list[Message]) -> list[ChatCompletionMessageParam]:
    """协议层消息 -> OpenAI 消息。所有 provider 特有字段只在这里出现。"""
    result: list[ChatCompletionMessageParam] = []
    for message in messages:
        if message.role == "tool":
            result.append(
                {
                    "role": "tool",
                    "content": message.content,
                    "tool_call_id": message.tool_call_id or "",
                }
            )
        elif message.role == "assistant" and message.tool_calls:
            result.append(
                {
                    "role": "assistant",
                    "content": message.content or None,
                    "tool_calls": [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments, ensure_ascii=False),
                            },
                        }
                        for call in message.tool_calls
                    ],
                }
            )
        else:
            result.append({"role": message.role, "content": message.content})
    return result


def to_openai_tools(tools: list[ToolSpec]) -> list[ChatCompletionToolParam]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


def _load_arguments(raw: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"__raw_arguments__": raw}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _usage_dict(usage: Any) -> dict[str, int]:
    if usage is None:
        return {}
    return {
        key: value
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(value := getattr(usage, key, None), int)
    }


class ModelClient:
    def __init__(self, config: ModelConfig) -> None:
        self.config = config
        self._client = AsyncOpenAI(
            api_key=config.api_key or "missing",
            base_url=config.base_url,
            timeout=config.timeout,
            max_retries=config.max_retries,
        )

    async def stream(self, messages: list[Message], tools: list[ToolSpec]) -> AsyncIterator[ModelEvent]:
        """产出文本增量，最后以 ModelDone 收尾。"""
        params: dict[str, Any] = {
            "model": self.config.model,
            "messages": to_openai_messages(messages),
            "stream": True,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if tools:
            params["tools"] = to_openai_tools(tools)
            params["tool_choice"] = "auto"
        if self.config.include_usage:
            params["stream_options"] = {"include_usage": True}

        content: list[str] = []
        tool_slots: dict[int, dict[str, str]] = {}
        finish_reason = ""
        usage: dict[str, int] = {}

        try:
            stream = await self._client.chat.completions.create(**params)
            try:
                async for chunk in stream:
                    if chunk.usage:
                        usage = _usage_dict(chunk.usage)
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta

                    if delta is not None and delta.content:
                        content.append(delta.content)
                        yield TextDelta(delta.content)

                    for tc in (delta.tool_calls or []) if delta is not None else []:
                        # 流式下 name/arguments 会分片到达，按 index 累积
                        slot = tool_slots.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function is not None:
                            if tc.function.name:
                                slot["name"] = tc.function.name
                            if tc.function.arguments:
                                slot["args"] += tc.function.arguments

                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
            finally:
                # 上层提前退出（Ctrl-C / 取消）时释放连接，否则 httpx 会留下悬空响应。
                # 不同 SDK 版本的 close 有同步/异步两种实现，这里都兼容。
                closing = stream.close()
                if inspect.isawaitable(closing):
                    await closing
        except APIStatusError as exc:
            raise ModelError(f"HTTP {exc.status_code}: {exc.message}", exc.status_code) from exc
        except (APIConnectionError, APITimeoutError) as exc:
            raise ModelError(f"连接失败：{exc}") from exc
        except OpenAIError as exc:
            raise ModelError(f"{type(exc).__name__}: {exc}") from exc

        tool_calls = [
            ToolCall(
                call_id=slot["id"] or f"call_{index}",
                name=slot["name"],
                arguments=_load_arguments(slot["args"]),
            )
            for index, slot in sorted(tool_slots.items())
        ]
        yield ModelDone(
            ModelResponse(
                content="".join(content),
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage=usage,
            )
        )
