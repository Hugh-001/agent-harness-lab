"""Web 接口回归：SSE 事件顺序、审批回填、断线补发、取消、trace 分组。

假模型注入 + 真 uvicorn，不联网、不花 token。
"""

from __future__ import annotations

import asyncio
import json
import os

from .helpers import Report, ScriptedModel, running_server, temp_dir, tool_then_answer

# web.server 在 import 时就会建会话表，所以环境变量必须先设置
_state = temp_dir("harness-web-")
os.environ["AGENT_WEB_SESSIONS"] = str(_state / "sessions")
os.environ["AGENT_TRACE_DIR"] = str(_state / "traces")

import httpx  # noqa: E402

import web.server as srv  # noqa: E402


def _diff(types: list[str]) -> list[str]:
    expected = [
        "turn_start",
        "text",
        "tool_call",
        "approval_required",
        "tool_result",
        "turn_start",
        "text",
        "turn_end",
        "run_end",
    ]
    return [f"{index}:{got}" for index, (got, want) in enumerate(zip(types, expected)) if got != want] or (
        [] if types == expected else [f"长度 {len(types)} != {len(expected)}"]
    )


async def _run_first_round(report: Report, client: httpx.AsyncClient, base: str) -> str:
    created = (await client.post("/api/sessions")).json()
    session_id = created["id"]
    report.check("创建会话", bool(session_id), created)

    listed = (await client.get("/api/sessions")).json()
    report.check("会话列表包含新会话", any(item["id"] == session_id for item in listed), listed)

    posted = await client.post(f"/api/sessions/{session_id}/messages", json={"text": "跑个命令"})
    report.check("提交消息", posted.status_code == 200, posted.text)
    run_id = posted.json()["run_id"]

    busy = await client.post(f"/api/sessions/{session_id}/messages", json={"text": "再来一条"})
    report.check("同一会话并发提交被拒绝", busy.status_code == 409, busy.text)

    events: list[dict] = []
    approved = False
    async with client.stream("GET", f"/api/sessions/{session_id}/events") as response:
        report.check("SSE 状态码与内容类型", response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", ""))
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            events.append(payload)
            if payload["type"] == "approval_required" and not approved:
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    result = await other.post(
                        f"/api/runs/{run_id}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
                    report.check("审批回填成功", result.status_code == 200, result.text)
                    again = await other.post(
                        f"/api/runs/{run_id}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
                    report.check("重复审批返回 409", again.status_code == 409, again.text)
                approved = True
            if payload["type"] == "run_end":
                break

    types = [event["type"] for event in events]
    report.check("事件顺序正确", not _diff(types), types)

    seqs = [event["seq"] for event in events]
    report.check("seq 连续递增", seqs == list(range(1, len(seqs) + 1)), seqs)
    report.check("审批事件带危险标记字段", "dangerous" in events[3], events[3])
    report.check("工具结果来自真实 bash", "hi" in events[4]["content"], events[4]["content"])

    detail = (await client.get(f"/api/sessions/{session_id}")).json()
    roles = [message["role"] for message in detail["messages"]]
    report.check("会话历史角色成对完整", roles == ["system", "user", "assistant", "tool", "assistant"], roles)
    report.check("active_run 标记结束", detail["active_run"]["done"] is True, detail["active_run"])

    replay: list[int] = []
    async with client.stream("GET", f"/api/sessions/{session_id}/events?after=3") as response:
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                replay.append(json.loads(line[5:].strip())["seq"])
    report.check("after 只补发后续事件", replay == seqs[3:], replay)

    return session_id


async def _trace_cases(report: Report, client: httpx.AsyncClient, session_id: str) -> None:
    trace = (await client.get(f"/api/sessions/{session_id}/trace")).json()
    kinds = [record["kind"] for record in trace["runs"][0]["records"]]
    report.check(
        "trace 按 run 分组且记录完整",
        len(trace["runs"]) == 1 and kinds.count("model_response") == 2,
        kinds,
    )

    first_run_id = trace["runs"][0]["run_id"]
    filtered = (await client.get(f"/api/sessions/{session_id}/trace?run_id={first_run_id}")).json()
    report.check("run_id 过滤生效", len(filtered["runs"]) == 1, filtered)

    # 进程写到一半被杀会留下半行 JSON，接口不能因此 500
    with open(trace["path"], "a", encoding="utf-8") as handle:
        handle.write('{"kind": "event", "ts"')
    broken = await client.get(f"/api/sessions/{session_id}/trace")
    report.check(
        "trace 接口跳过坏行",
        broken.status_code == 200 and len(broken.json()["runs"]) == 1,
        broken.text,
    )


async def _cancel_case(report: Report, client: httpx.AsyncClient, session_id: str) -> None:
    # 这一轮故意很慢，保证取消时还在模型调用里
    srv.ModelClient = lambda config: ScriptedModel([{"text": "", "delay": 1.0}])
    started = (await client.post(f"/api/sessions/{session_id}/messages", json={"text": "再跑一次"})).json()
    cancelled = (await client.post(f"/api/runs/{started['run_id']}/cancel")).json()
    report.check("取消接口返回", cancelled["cancelled"] is True, cancelled)

    await asyncio.sleep(0.3)
    detail = (await client.get(f"/api/sessions/{session_id}")).json()
    last = detail["messages"][-1]
    report.check(
        "取消后历史补上占位回复",
        last["role"] == "assistant" and "中断" in last["content"],
        last,
    )
    report.check("取消后 run 结束", detail["active_run"]["done"] is True, detail["active_run"])

    trace = (await client.get(f"/api/sessions/{session_id}/trace")).json()
    report.check(
        "取消的那一轮单独成组",
        len(trace["runs"]) == 2,
        [run["run_id"] for run in trace["runs"]],
    )


async def _cases(report: Report) -> None:
    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())
    async with running_server(srv.app) as base:
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:
            session_id = await _run_first_round(report, client, base)
            await _trace_cases(report, client, session_id)
            await _cancel_case(report, client, session_id)


def run(report: Report) -> None:
    asyncio.run(_cases(report))
