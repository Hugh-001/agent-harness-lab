"""测试公共件：断言收集、临时目录、脚本化模型、临时 HTTP 服务。

全部离线：模型响应来自脚本，不访问网络、不消耗 token。
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import ModelDone, ModelError, ModelResponse, TextDelta  # noqa: E402


class Report:
    """收集断言结果。失败时把 detail 打出来，避免只知道"挂了"。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.items: list[tuple[str, bool, Any]] = []

    def check(self, title: str, condition: Any, detail: Any = "") -> bool:
        passed = bool(condition)
        self.items.append((title, passed, detail))
        print(f"  {'PASS' if passed else 'FAIL'} {title}")
        if not passed and detail:
            print(f"       {detail}")
        return passed

    @property
    def failures(self) -> list[tuple[str, bool, Any]]:
        return [item for item in self.items if not item[1]]


def temp_dir(prefix: str = "harness-tests-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


class ScriptedModel:
    """按脚本产出响应，用来模拟"回答 → 调工具 → 再回答"的多轮过程。

    steps 每项支持：text / tool_calls / finish_reason / usage / delay。
    delay 用来制造"还在跑"的状态，方便测试取消。
    """

    def __init__(self, steps: list[dict[str, Any]]) -> None:
        self.steps = list(steps)
        self.calls = 0

    async def stream(self, messages, tools) -> AsyncIterator[Any]:
        self.calls += 1
        if not self.steps:
            raise ModelError("脚本已用尽")
        step = self.steps.pop(0)
        if step.get("delay"):
            await asyncio.sleep(float(step["delay"]))
        text = step.get("text", "")
        if text:
            yield TextDelta(text)
        yield ModelDone(
            ModelResponse(
                content=text,
                tool_calls=list(step.get("tool_calls", [])),
                finish_reason=step.get("finish_reason", "stop"),
                usage=dict(step.get("usage", {})),
            )
        )


def tool_then_answer(command: str = "echo hi", delay: float = 0.0) -> list[dict[str, Any]]:
    """一段标准脚本：先说一句 → 调一次 bash → 给出最终答复。"""
    from harness import ToolCall

    return [
        {
            "text": "我先执行一条命令。",
            "tool_calls": [ToolCall("call_1", "bash", {"command": command})],
            "finish_reason": "tool_calls",
            "delay": delay,
        },
        {"text": "完成：输出 hi", "usage": {"total_tokens": 12}},
    ]


@contextlib.asynccontextmanager
async def running_server(app) -> AsyncIterator[str]:
    """在随机端口起一个真 uvicorn。

    SSE 的行为（分片、心跳、断开）只有在真实 HTTP 栈下才可信，
    ASGI 直连会把响应缓冲成一整块，测不出问题。
    """
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    if not server.started:
        raise RuntimeError("测试服务启动失败")

    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
