#!/usr/bin/env python3
"""Web 层：把同一个 Agent 循环接到浏览器上，不做第二套 agent 逻辑。

只负责三件事：
1. 会话管理：内存里跑 Context，磁盘上用 harness.session 落盘
2. run 生命周期：一个会话同时只允许一个 run，事件先进缓冲再广播
3. 审批转发：ApprovalGate 把确认请求变成事件，浏览器的 POST 决定结果

断线重连靠事件缓冲：每条事件带递增 seq，重连时 ?after=<seq> 补齐；
心跳由 sse-starlette 的 ping 发注释帧，不占用事件序号。

启动（在仓库根目录）：
    .venv/bin/uvicorn web.server:app --port 8000
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from harness import (
    Agent,
    ApprovalGate,
    ApprovalRequest,
    Context,
    ErrorEvent,
    McpManager,
    ModelClient,
    TextDelta,
    ToolCallEvent,
    ToolRegistry,
    ToolResultEvent,
    Trace,
    TracedAgent,
    TracedModel,
    TurnEnd,
    TurnStart,
    build_model_config,
    load_env,
    load_mcp_config,
    load_session,
    make_system_prompt,
    mcp_config_path,
    new_session_path,
    register_builtin,
    save_session,
    summary_enabled,
)

ROOT = Path(__file__).resolve().parent.parent
load_env(ROOT / ".env")

WORKSPACE = Path(os.environ.get("AGENT_WORKSPACE", ROOT)).expanduser().resolve()
SESSIONS_DIR = Path(os.environ.get("AGENT_WEB_SESSIONS", ROOT / "sessions")).expanduser()
TRACES_DIR = Path(os.environ.get("AGENT_TRACE_DIR", ROOT / "traces")).expanduser()
MAX_TURNS = int(os.environ.get("AGENT_MAX_TURNS", "24"))
MAX_TOKENS = int(os.environ.get("AGENT_MAX_TOKENS", "32000"))
APPROVAL_TIMEOUT = float(os.environ.get("AGENT_APPROVAL_TIMEOUT", "300"))


# ---------------------------------------------------------------- 事件编码


def _encode_event(event: Any) -> dict[str, Any]:
    """harness 事件 -> 前端可消费的扁平结构。

    刻意不用 dataclass 自动序列化：字段名要稳定给前端用，
    改内部结构时不应该连带改协议（和 protocol.py 的取舍一致）。
    """
    if isinstance(event, TurnStart):
        return {"type": "turn_start", "turn": event.turn}
    if isinstance(event, TextDelta):
        return {"type": "text", "text": event.text}
    if isinstance(event, ToolCallEvent):
        return {
            "type": "tool_call",
            "call_id": event.call.call_id,
            "name": event.call.name,
            "arguments": event.call.arguments,
        }
    if isinstance(event, ToolResultEvent):
        return {
            "type": "tool_result",
            "call_id": event.result.call_id,
            "name": event.result.name,
            "content": event.result.content,
            "is_error": event.result.is_error,
            "duration_ms": event.result.duration_ms,
        }
    if isinstance(event, ErrorEvent):
        return {"type": "error", "message": event.message, "recoverable": event.recoverable}
    if isinstance(event, TurnEnd):
        return {
            "type": "turn_end",
            "turn": event.turn,
            "reason": event.reason,
            "usage": event.usage,
        }
    return {"type": "unknown", "raw": repr(event)}


# ---------------------------------------------------------------- run 状态


@dataclass
class RunState:
    """一次 run 的事件缓冲。浏览器可以在任意时刻接上，不需要 run 还活着。"""

    id: str
    session_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False
    reason: str = ""
    gate: ApprovalGate | None = None
    task: asyncio.Task[None] | None = None
    _cond: asyncio.Condition = field(default_factory=asyncio.Condition, repr=False)

    @property
    def last_seq(self) -> int:
        return len(self.events)

    async def publish(self, payload: dict[str, Any]) -> None:
        async with self._cond:
            payload = {"seq": len(self.events) + 1, "ts": round(time.time(), 3), **payload}
            self.events.append(payload)
            self._cond.notify_all()

    async def finish(self, reason: str) -> None:
        async with self._cond:
            self.done = True
            self.reason = reason
            self._cond.notify_all()

    async def stream(self, after: int) -> AsyncIterator[dict[str, Any]]:
        """从 seq=after 之后开始补发，然后转直播。"""
        cursor = max(after, 0)
        while True:
            async with self._cond:
                while cursor >= len(self.events) and not self.done:
                    await self._cond.wait()
                batch = self.events[cursor:]
                finished = self.done and not batch
            for payload in batch:
                cursor += 1
                yield payload
            if finished:
                return


@dataclass
class SessionRuntime:
    id: str
    context: Context
    path: Path
    updated_at: float
    title: str = ""
    run: RunState | None = None

    @property
    def running(self) -> bool:
        return self.run is not None and not self.run.done

    @property
    def trace_path(self) -> Path:
        return TRACES_DIR / f"session-{self.id}.jsonl"


class SessionStore:
    """单进程内存表 + 磁盘快照。本地单用户，不做多实例同步。"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.sessions: dict[str, SessionRuntime] = {}
        self._load()

    def _load(self) -> None:
        for path in sorted(self.directory.glob("*.json")):
            try:
                context, meta = load_session(path)
            except Exception as exc:  # 坏文件不该拖垮整个服务
                print(f"[web] 跳过无法读取的会话 {path.name}: {exc}")
                continue
            self.sessions[path.stem] = SessionRuntime(
                id=path.stem,
                context=context,
                path=path,
                updated_at=path.stat().st_mtime,
                title=str(meta.get("title") or ""),
            )

    def create(self) -> SessionRuntime:
        path = new_session_path(self.directory)
        context = Context(system_prompt=make_system_prompt(WORKSPACE), max_tokens=MAX_TOKENS)
        session = SessionRuntime(id=path.stem, context=context, path=path, updated_at=time.time())
        self.sessions[session.id] = session
        self.save(session)
        return session

    def save(self, session: SessionRuntime) -> None:
        session.updated_at = time.time()
        save_session(
            session.path,
            session.context,
            {"title": session.title, "workspace": str(WORKSPACE)},
        )

    def get(self, session_id: str) -> SessionRuntime:
        session = self.sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
        return session

    def find_run(self, run_id: str) -> RunState:
        for session in self.sessions.values():
            if session.run is not None and session.run.id == run_id:
                return session.run
        raise HTTPException(status_code=404, detail=f"运行不存在：{run_id}")


store = SessionStore(SESSIONS_DIR)


def _derive_title(session: SessionRuntime, text: str) -> None:
    """标题取第一条用户消息，够区分会话就行。"""
    if session.title:
        return
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    session.title = first_line[:40]


# ---------------------------------------------------------------- run 执行


async def _pump(session: SessionRuntime, run: RunState, prompt: str) -> None:
    """跑完一整轮对话，把事件写进 run 的缓冲。

    这个 task 独立于 HTTP 连接：浏览器断线不影响执行，
    重连后凭 seq 补齐即可。
    """
    config = build_model_config()
    trace = Trace(session.trace_path)
    trace.write(
        "session",
        run_id=run.id,
        workspace=str(WORKSPACE),
        model=config.model,
        max_turns=MAX_TURNS,
        system_prompt=session.context.system_prompt,
    )

    async def on_request(request: ApprovalRequest) -> None:
        # 先发事件再等结果：前端必须看到卡片才能回答
        await run.publish(
            {
                "type": "approval_required",
                "call_id": request.call_id,
                "name": request.name,
                "arguments": request.arguments,
                "dangerous": request.dangerous,
            }
        )

    gate = ApprovalGate(on_request=on_request, timeout=APPROVAL_TIMEOUT)
    run.gate = gate

    registry = ToolRegistry(approve=gate)
    register_builtin(registry, WORKSPACE)
    # MCP 连接是进程级的（见 lifespan），这里只是把工具挂到本轮的注册表上
    if mcp_manager is not None:
        try:
            await mcp_manager.register(registry)
        except Exception as exc:
            await run.publish({"type": "error", "message": f"MCP 工具注册失败：{exc}"})
    agent = Agent(
        model=TracedModel(ModelClient(config), trace),
        tools=registry,
        context=session.context,
        max_turns=MAX_TURNS,
        summarize=summary_enabled(),
    )
    traced = TracedAgent(agent, trace)

    reason = "completed"
    stream = traced.run(prompt)
    try:
        async for event in stream:
            await run.publish(_encode_event(event))
    except asyncio.CancelledError:
        reason = "cancelled"
    except Exception as exc:
        reason = "error"
        await run.publish({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
    finally:
        # 显式关闭生成器，立刻执行 Agent 的中断收尾（补占位 assistant 消息）
        try:
            await stream.aclose()
        except Exception:
            pass
        gate.abort()
        trace.close()
        store.save(session)
        await run.publish({"type": "run_end", "reason": reason})
        await run.finish(reason)


# ---------------------------------------------------------------- HTTP API


class MessageIn(BaseModel):
    text: str = Field(min_length=1, description="用户这一轮输入")


class ApprovalIn(BaseModel):
    call_id: str
    approved: bool
    remember: bool = False


mcp_manager: McpManager | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """MCP 连接跟着进程走：启动时拉起、退出时清理，不随单轮 run 重建。"""
    global mcp_manager
    mcp_manager = McpManager(load_mcp_config(mcp_config_path()))
    for problem in await mcp_manager.start():
        # 单个 server 起不来只是少一组工具，服务继续可用
        print(f"[mcp] {problem}")
    try:
        yield
    finally:
        await mcp_manager.close()


app = FastAPI(title="agent harness web", version="1.0", lifespan=lifespan)


@app.get("/api/sessions")
async def list_sessions() -> list[dict[str, Any]]:
    items = sorted(store.sessions.values(), key=lambda item: item.updated_at, reverse=True)
    return [
        {
            "id": item.id,
            "title": item.title or "新会话",
            "updated_at": item.updated_at,
            "messages": len(item.context.messages) - 1,
            "running": item.running,
        }
        for item in items
    ]


@app.post("/api/sessions")
async def create_session() -> dict[str, Any]:
    session = store.create()
    return {"id": session.id, "title": "新会话", "updated_at": session.updated_at}


@app.get("/api/sessions/{session_id}")
async def get_session(session_id: str) -> dict[str, Any]:
    session = store.get(session_id)
    active = session.run
    return {
        "id": session.id,
        "title": session.title or "新会话",
        "updated_at": session.updated_at,
        "stats": asdict(session.context.stats()),
        "messages": session.context.to_dict()["messages"],
        "active_run": (
            {"id": active.id, "last_seq": active.last_seq, "done": active.done}
            if active is not None
            else None
        ),
    }


@app.post("/api/sessions/{session_id}/messages")
async def post_message(session_id: str, body: MessageIn) -> dict[str, Any]:
    session = store.get(session_id)
    if session.running:
        raise HTTPException(status_code=409, detail="该会话已有任务在执行，请等待或先取消")
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="消息不能为空")

    # 用户消息由 Agent.run() 写进 Context，这里不要再加一次
    _derive_title(session, text)
    store.save(session)

    run = RunState(id=uuid.uuid4().hex[:12], session_id=session_id)
    session.run = run
    run.task = asyncio.create_task(_pump(session, run, text))
    return {"run_id": run.id, "session_id": session_id}


@app.get("/api/sessions/{session_id}/events")
async def stream_events(session_id: str, request: Request, after: int = 0) -> EventSourceResponse:
    session = store.get(session_id)
    # EventSource 自动重连时会把上次的 id 放在 Last-Event-ID 里
    last_event_id = request.headers.get("last-event-id", "")
    if last_event_id.isdigit():
        after = int(last_event_id)

    run = session.run
    if run is None:
        raise HTTPException(status_code=404, detail="该会话还没有运行记录")

    async def generator() -> AsyncIterator[dict[str, str]]:
        async for payload in run.stream(after):
            yield {"id": str(payload["seq"]), "data": json.dumps(payload, ensure_ascii=False)}

    return EventSourceResponse(generator(), ping=15, headers={"Cache-Control": "no-cache"})


@app.post("/api/runs/{run_id}/approval")
async def resolve_approval(run_id: str, body: ApprovalIn) -> dict[str, Any]:
    run = store.find_run(run_id)
    if run.gate is None:
        raise HTTPException(status_code=404, detail="该运行还没有待确认的工具调用")
    if not run.gate.resolve(body.call_id, body.approved, body.remember):
        raise HTTPException(status_code=409, detail="该确认已失效（超时、已取消或已回答）")
    return {"ok": True}


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict[str, Any]:
    run = store.find_run(run_id)
    if run.done:
        return {"cancelled": False}
    if run.gate is not None:
        run.gate.abort()
    if run.task is not None:
        run.task.cancel()
    return {"cancelled": True}


def _group_trace(path: Path) -> list[dict[str, Any]]:
    """把 JSONL 按 run 切成组。

    同一文件里 run 是串行追加的，遇到 session 记录就是新 run 的起点；
    CLI 写的老 trace 没有 run_id，用序号兜底。
    运行中调用可能读到还没写完的半行，跳过而不是让接口 500。
    """
    runs: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue

        if record.get("kind") == "session":
            runs.append(
                {
                    "run_id": record.get("run_id") or f"run-{len(runs) + 1}",
                    "started_at": record.get("ts"),
                    "model": record.get("model"),
                    "records": [record],
                }
            )
            continue

        if not runs:
            runs.append(
                {
                    "run_id": f"run-{len(runs) + 1}",
                    "started_at": record.get("ts"),
                    "model": None,
                    "records": [],
                }
            )
        runs[-1]["records"].append(record)
    return runs


@app.get("/api/sessions/{session_id}/trace")
async def get_trace(session_id: str, run_id: str | None = None) -> dict[str, Any]:
    session = store.get(session_id)
    path = session.trace_path
    if not path.exists():
        # 还没跑过不算错误，前端拿空列表渲染引导文案
        return {"path": str(path), "runs": []}
    runs = _group_trace(path)
    if run_id is not None:
        runs = [item for item in runs if item["run_id"] == run_id]
    return {"path": str(path), "runs": runs}


# 生产模式下由 FastAPI 直接托管打包好的前端；开发时走 vite 代理
_DIST = Path(__file__).resolve().parent / "frontend" / "dist"
if _DIST.exists():
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("AGENT_WEB_PORT", "8000")))
