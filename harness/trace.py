"""trace 层：把一次运行写成 JSONL，兼顾调试与离线回放。

三个部件，都不侵入核心：
- Trace          追加写 JSONL，每行一条记录，写完即 flush
- TracedModel    包在模型外层，记录每次请求与响应
- TracedAgent    包在循环外层，记录用户输入与事件
- ReplayModel    读回 model_response 记录，离线重跑同一场对话

事件序列 + 模型响应足以完整重建一场对话，所以回放不需要联网。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

from .agent import Agent
from .context import Context
from .model import ModelError
from .protocol import (
    Message,
    ModelDone,
    ModelEvent,
    ModelResponse,
    TextDelta,
    ToolCall,
    ToolResult,
    ToolSpec,
)


def encode(value: Any) -> Any:
    """把 dataclass / 列表 / 字典递归转成可 JSON 化的结构。"""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: encode(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    return value


def new_trace_path(directory: str | Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(directory) / f"{stamp}-{uuid.uuid4().hex[:6]}.jsonl"


def _read_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            # 进程被杀可能留下半行，跳过而不是整份作废
            continue
    return records


def load_context(path: str | Path, *, system_prompt: str = "", max_tokens: int = 32000) -> Context:
    """从 trace 重建会话历史。

    trace 是唯一事实来源。做法不是逐事件重放，而是取最后一次 model_request
    的完整消息快照——它已经吸收了压缩、摘要与插话的结果——再补上这次请求
    之后发生的 assistant 回复与工具结果。快照比重放事件更忠实。
    """
    records = _read_records(Path(path))

    base_prompt = system_prompt
    for record in records:
        if record.get("kind") == "session" and record.get("system_prompt"):
            base_prompt = str(record["system_prompt"])

    last_request = -1
    for index, record in enumerate(records):
        if record.get("kind") == "model_request":
            last_request = index

    if last_request >= 0:
        messages = _decode_messages(records[last_request].get("messages") or [])
        tail = records[last_request + 1 :]
    else:
        messages = [Message.system(base_prompt)]
        tail = records

    for record in tail:
        kind = record.get("kind")
        if kind == "model_response":
            response = _decode_response(record)
            messages.append(Message.assistant(response.content, response.tool_calls))
        elif kind == "event":
            event = record.get("event")
            if isinstance(event, dict) and isinstance(event.get("result"), dict):
                messages.append(Message.tool(_decode_result(event["result"])))

    if messages and messages[0].role == "system":
        base_prompt = messages[0].content
    _close_dangling(messages)

    context = Context(system_prompt=base_prompt, max_tokens=max_tokens)
    context.messages = messages
    return context


def _decode_messages(items: list[Any]) -> list[Message]:
    messages: list[Message] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        messages.append(
            Message(
                role=item.get("role", "user"),
                content=str(item.get("content") or ""),
                tool_calls=_decode_calls(item.get("tool_calls")),
                tool_call_id=item.get("tool_call_id"),
            )
        )
    return messages


def _decode_calls(items: Any) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        calls.append(
            ToolCall(
                call_id=str(item.get("call_id") or ""),
                name=str(item.get("name") or ""),
                arguments=item.get("arguments") or {},
            )
        )
    return calls


def _decode_response(record: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        content=str(record.get("content") or ""),
        tool_calls=_decode_calls(record.get("tool_calls")),
        finish_reason=str(record.get("finish_reason") or ""),
        usage=record.get("usage") or {},
    )


def _decode_result(payload: dict[str, Any]) -> ToolResult:
    return ToolResult(
        call_id=str(payload.get("call_id") or ""),
        name=str(payload.get("name") or ""),
        content=str(payload.get("content") or ""),
        is_error=bool(payload.get("is_error")),
        duration_ms=int(payload.get("duration_ms") or 0),
    )


def _close_dangling(messages: list[Message]) -> None:
    """给没有结果的工具调用补一条占位消息。

    run 在工具执行中途被杀时，trace 里只有 assistant(tool_calls) 没有 tool 结果，
    这种历史发给接口会被拒（tool 消息必须紧跟 tool_calls）。
    """
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role != "assistant" or not message.tool_calls:
            index += 1
            continue

        cursor = index + 1
        answered: set[str] = set()
        while cursor < len(messages) and messages[cursor].role == "tool":
            answered.add(messages[cursor].tool_call_id or "")
            cursor += 1

        missing = [call.call_id for call in message.tool_calls if call.call_id not in answered]
        for offset, call_id in enumerate(missing):
            messages.insert(
                cursor + offset,
                Message(
                    role="tool",
                    content="[本轮被中断，没有取到工具结果]",
                    tool_call_id=call_id,
                ),
            )
        index = cursor + len(missing)


def _select_run(records: list[dict[str, Any]], run_id: str, path: Path) -> list[dict[str, Any]]:
    """取出指定 run 的记录。

    以 session 记录为分界；CLI 写的老 trace 没有 run_id，用序号兜底，
    与 /trace 接口的分组规则保持一致。
    """
    groups: list[list[dict[str, Any]]] = []
    for record in records:
        if record.get("kind") == "session" or not groups:
            groups.append([])
        groups[-1].append(record)

    for index, group in enumerate(groups):
        head = group[0]
        name = head.get("run_id") if head.get("kind") == "session" else None
        if (name or f"run-{index + 1}") == run_id:
            return group
    raise ValueError(f"trace 里没有这一轮：{run_id}（{path}）")


class Trace:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8")
        self._terminate_partial_line()

    def _terminate_partial_line(self) -> None:
        """上次进程被杀可能留下半行。

        同一个 trace 文件会被下一次运行继续追加，半行不封口的话新记录会接在后面，
        两条一起损坏——补一个换行，各坏各的。
        """
        size = self.path.stat().st_size
        if size == 0:
            return
        with self.path.open("rb") as handle:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                self._handle.write("\n")
                self._handle.flush()

    def write(self, kind: str, **data: Any) -> None:
        record = {"ts": round(time.time(), 3), "kind": kind}
        record.update(encode(data))
        self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        # 每行都 flush：进程被 Ctrl-C 打断或崩溃时，trace 仍然可用
        self._handle.flush()

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()


class TracedModel:
    """记录模型请求与响应。请求记录同时用于回放时的错位检测。"""

    def __init__(self, inner: Any, trace: Trace) -> None:
        self.inner = inner
        self.trace = trace

    async def stream(self, messages: list[Message], tools: list[ToolSpec]) -> AsyncIterator[ModelEvent]:
        started = time.monotonic()
        self.trace.write(
            "model_request",
            message_count=len(messages),
            messages=messages,
            tool_names=[tool.name for tool in tools],
        )
        try:
            async for item in self.inner.stream(messages, tools):
                if isinstance(item, ModelDone):
                    self.trace.write(
                        "model_response",
                        duration_ms=int((time.monotonic() - started) * 1000),
                        **encode(item.response),
                    )
                yield item
        except Exception as exc:
            self.trace.write(
                "model_error",
                duration_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )
            raise


class TracedAgent:
    """记录用户输入与事件。

    TextDelta 不单独落盘——完整文本已经记在 model_response 里，
    逐 token 记录只会让文件膨胀几十倍。
    """

    def __init__(self, agent: Agent, trace: Trace) -> None:
        self.agent = agent
        self.trace = trace

    async def run(self, prompt: str) -> AsyncIterator[Any]:
        self.trace.write("user", text=prompt)
        try:
            async for event in self.agent.run(prompt):
                if not isinstance(event, TextDelta):
                    self.trace.write("event", event_type=type(event).__name__, **encode(event))
                yield event
        except BaseException as exc:  # 中断也要留下痕迹
            self.trace.write("interrupted", error=f"{type(exc).__name__}: {exc}")
            raise


class ReplayModel:
    """按 trace 里的 model_response 顺序回放，不访问网络。

    如果本次运行的请求序列与记录不一致（消息条数不同），说明运行已经分叉，
    直接报错而不是继续用错位的响应——这正是回归测试想抓到的东西。

    传入 run_id 时只回放该轮，并额外暴露这一轮的用户输入与起始消息快照，
    供 Web 端在"新会话里重放这一轮"时重建上下文。
    """

    def __init__(self, path: str | Path, run_id: str | None = None) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self._steps: list[tuple[int, dict[str, Any]]] = []
        self._index = 0
        self.initial_messages: list[dict[str, Any]] = []
        self.user_text = ""

        records = _read_records(self.path)
        if run_id is not None:
            records = _select_run(records, run_id, self.path)

        pending_count: int | None = None
        for record in records:
            if record.get("kind") == "model_request":
                pending_count = int(record.get("message_count", 0))
                if not self.initial_messages:
                    self.initial_messages = list(record.get("messages") or [])
            elif record.get("kind") == "model_response" and pending_count is not None:
                self._steps.append((pending_count, record))
                pending_count = None
            elif record.get("kind") == "user" and not self.user_text:
                self.user_text = str(record.get("text") or "")

        if not self._steps:
            raise ValueError(f"trace 里没有可回放的模型响应：{self.path}")

    async def stream(self, messages: list[Message], tools: list[ToolSpec]) -> AsyncIterator[ModelEvent]:
        if self._index >= len(self._steps):
            raise ModelError("回放记录已用尽：本次运行比记录多出一次模型调用")
        expected, record = self._steps[self._index]
        if len(messages) != expected:
            raise ModelError(
                f"回放错位：第 {self._index + 1} 次请求的消息数为 {len(messages)}，"
                f"记录为 {expected}，本次运行已经与 trace 分叉"
            )
        self._index += 1

        response = ModelResponse(
            content=record.get("content", ""),
            tool_calls=[ToolCall(**item) for item in record.get("tool_calls", [])],
            finish_reason=record.get("finish_reason", ""),
            usage=record.get("usage", {}),
        )
        if response.content:
            yield TextDelta(response.content)
        yield ModelDone(response)
