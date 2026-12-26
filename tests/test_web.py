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

from harness import ToolCall  # noqa: E402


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


async def _interject_case(report: Report, client: httpx.AsyncClient, base: str) -> None:
    """运行中补充指令：排队 → 下一轮注入 → 广播事件；结束后拒绝。"""
    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer(delay=0.2))
    session_id = (await client.post("/api/sessions")).json()["id"]
    started = (await client.post(f"/api/sessions/{session_id}/messages", json={"text": "先跑个命令"})).json()
    run_id = started["run_id"]

    queued = await client.post(f"/api/runs/{run_id}/interject", json={"text": "顺便看看 tests 目录"})
    report.check(
        "运行中插话被接受",
        queued.status_code == 200 and queued.json()["queued"] == 1,
        queued.text,
    )

    events: list[dict] = []
    async with client.stream("GET", f"/api/sessions/{session_id}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            events.append(payload)
            if payload["type"] == "approval_required":
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    await other.post(
                        f"/api/runs/{run_id}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
            if payload["type"] == "run_end":
                break

    types = [event["type"] for event in events]
    report.check("插话作为事件广播", "interject" in types, types)

    detail = (await client.get(f"/api/sessions/{session_id}")).json()
    users = [message["content"] for message in detail["messages"] if message["role"] == "user"]
    report.check("插话进入会话历史", "顺便看看 tests 目录" in users, users)

    late = await client.post(f"/api/runs/{run_id}/interject", json={"text": "太晚了"})
    report.check("结束后插话被拒绝", late.status_code == 409, late.text)


async def _replay_case(report: Report, client: httpx.AsyncClient, base: str) -> None:
    """在新会话里重放某一轮：事件完整、不错位、历史对齐。"""
    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())
    session_id = (await client.post("/api/sessions")).json()["id"]
    started = (await client.post(f"/api/sessions/{session_id}/messages", json={"text": "跑个命令"})).json()
    run_id = started["run_id"]

    events: list[dict] = []
    async with client.stream("GET", f"/api/sessions/{session_id}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            events.append(payload)
            if payload["type"] == "approval_required":
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    await other.post(
                        f"/api/runs/{run_id}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
            if payload["type"] == "run_end":
                break

    reply = await client.post(f"/api/sessions/{session_id}/replay", json={"run_id": run_id})
    body = reply.json()
    report.check(
        "回放接口返回新会话",
        reply.status_code == 200 and body["session_id"] != session_id,
        reply.text,
    )

    # 订阅晚于审批事件时，前端只能靠这个字段把"等待确认"的卡片补回来
    pending: list[str] = []
    for _ in range(60):
        detail = (await client.get(f"/api/sessions/{body['session_id']}")).json()
        pending = detail.get("pending_approvals") or []
        if pending or detail["active_run"]["done"]:
            break
        await asyncio.sleep(0.05)
    report.check("等待确认的调用能通过接口补回", pending == ["call_1"], pending)

    replayed: list[dict] = []
    async with client.stream("GET", f"/api/sessions/{body['session_id']}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            replayed.append(payload)
            if payload["type"] == "approval_required":
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    await other.post(
                        f"/api/runs/{body['run_id']}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
            if payload["type"] == "run_end":
                break

    errors = [event["message"] for event in replayed if event["type"] == "error"]
    report.check("回放没有错位", not errors, errors)
    report.check(
        "回放跑到结束",
        bool(replayed) and replayed[-1]["type"] == "run_end" and replayed[-1]["reason"] == "completed",
        replayed[-1] if replayed else None,
    )

    detail = (await client.get(f"/api/sessions/{body['session_id']}")).json()
    contents = [message["content"] for message in detail["messages"] if message["role"] == "user"]
    report.check("回放会话保留了同一条用户输入", contents == ["跑个命令"], contents)

    # 重启服务时历史只能从 trace 重建（会话文件里没有消息）
    restored = srv.SessionStore(srv.SESSIONS_DIR)
    same = restored.sessions.get(session_id)
    report.check(
        "重启后能从 trace 重建会话",
        same is not None
        and [message.role for message in same.context.messages]
        == [message["role"] for message in (await client.get(f"/api/sessions/{session_id}")).json()["messages"]],
        None if same is None else [message.role for message in same.context.messages],
    )


async def _fork_case(report: Report, client: httpx.AsyncClient, base: str) -> None:
    """从某一轮之前分叉：历史截断、输入改写、用真实模型重跑。"""
    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())
    session_id = (await client.post("/api/sessions")).json()["id"]
    started = (await client.post(f"/api/sessions/{session_id}/messages", json={"text": "跑个命令"})).json()
    run_id = started["run_id"]

    async with client.stream("GET", f"/api/sessions/{session_id}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            if payload["type"] == "approval_required":
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    await other.post(
                        f"/api/runs/{run_id}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
            if payload["type"] == "run_end":
                break

    forked = await client.post(
        f"/api/sessions/{session_id}/fork",
        json={"run_id": run_id, "text": "换成改写后的任务"},
    )
    body = forked.json()
    report.check(
        "分叉接口返回新会话",
        forked.status_code == 200 and body["session_id"] != session_id,
        forked.text,
    )

    async with client.stream("GET", f"/api/sessions/{body['session_id']}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            if payload["type"] == "approval_required":
                async with httpx.AsyncClient(base_url=base, timeout=30) as other:
                    await other.post(
                        f"/api/runs/{body['run_id']}/approval",
                        json={"call_id": payload["call_id"], "approved": True},
                    )
            if payload["type"] == "run_end":
                break

    detail = (await client.get(f"/api/sessions/{body['session_id']}")).json()
    users = [message["content"] for message in detail["messages"] if message["role"] == "user"]
    report.check("分叉使用改写后的输入", users == ["换成改写后的任务"], users)
    report.check(
        "分叉历史不含原会话的输入",
        all("跑个命令" not in (message["content"] or "") for message in detail["messages"]),
        [message["content"][:20] for message in detail["messages"]],
    )
    report.check(
        "分叉跑出了自己的工具调用",
        sum(1 for message in detail["messages"] if message["role"] == "tool") == 1,
        [message["role"] for message in detail["messages"]],
    )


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


async def _permission_mode_case(report: Report, client: httpx.AsyncClient) -> None:
    """权限模式按 run 生效：只读直接拒绝写操作，不走审批。"""
    srv.ModelClient = lambda config: ScriptedModel(
        [
            {
                "text": "",
                "tool_calls": [
                    ToolCall("c1", "write_file", {"path": "blocked-by-mode.txt", "content": "x"})
                ],
                "finish_reason": "tool_calls",
            },
            {"text": "当前是只读模式，写入被拒绝。"},
        ]
    )
    session_id = (await client.post("/api/sessions")).json()["id"]
    started = await client.post(
        f"/api/sessions/{session_id}/messages",
        json={"text": "写个文件", "permission_mode": "read_only"},
    )
    body = started.json()
    report.check(
        "按 run 指定权限模式被接受",
        started.status_code == 200 and body["permission_mode"] == "read_only",
        started.text,
    )

    events: list[dict] = []
    async with client.stream("GET", f"/api/sessions/{session_id}/events") as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[5:].strip())
            events.append(payload)
            if payload["type"] == "run_end":
                break

    types = [event["type"] for event in events]
    results = [event for event in events if event["type"] == "tool_result"]
    report.check(
        "只读模式下写操作被拒绝且不触发审批",
        "approval_required" not in types and bool(results) and results[0]["is_error"],
        types,
    )
    report.check(
        "拒绝理由回灌到工具结果",
        bool(results) and "只读" in results[0]["content"],
        results[:1],
    )
    report.check(
        "文件确实没有被写入",
        not (srv.WORKSPACE / "blocked-by-mode.txt").exists(),
    )

    detail = (await client.get(f"/api/sessions/{session_id}")).json()
    report.check(
        "会话记住最近一次权限模式",
        detail.get("permission_mode") == "read_only",
        detail.get("permission_mode"),
    )

    bad = await client.post(
        f"/api/sessions/{session_id}/messages", json={"text": "x", "permission_mode": "nope"}
    )
    report.check("未知权限模式返回 400", bad.status_code == 400, bad.text)

    trace = (await client.get(f"/api/sessions/{session_id}/trace")).json()
    session_records = [
        record for record in trace["runs"][0]["records"] if record["kind"] == "session"
    ]
    report.check(
        "trace 记录本轮权限模式",
        bool(session_records) and session_records[0].get("permission_mode") == "read_only",
        session_records,
    )

    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())


async def _session_manage_case(report: Report, client: httpx.AsyncClient, session_id: str) -> None:
    """搜索、重命名、导出、删除，以及运行中禁止删除。"""
    found = (await client.get("/api/sessions", params={"q": "跑个命令"})).json()
    report.check(
        "按内容搜索命中会话",
        any(item["id"] == session_id for item in found),
        [item["id"] for item in found],
    )
    missing = (await client.get("/api/sessions", params={"q": "搜不到的关键词"})).json()
    report.check("搜索无结果时返回空列表", missing == [], missing)

    renamed = await client.patch(f"/api/sessions/{session_id}", json={"title": "改名后的会话"})
    report.check(
        "重命名成功",
        renamed.status_code == 200 and renamed.json()["title"] == "改名后的会话",
        renamed.text,
    )
    detail = (await client.get(f"/api/sessions/{session_id}")).json()
    report.check("重命名写入会话", detail["title"] == "改名后的会话", detail["title"])

    blank = await client.patch(f"/api/sessions/{session_id}", json={"title": "   "})
    report.check("空标题被拒绝", blank.status_code in {400, 422}, blank.text)

    exported = await client.get(f"/api/sessions/{session_id}/export")
    markdown = exported.text
    report.check(
        "导出 Markdown 含对话与工具调用",
        exported.status_code == 200
        and "text/markdown" in exported.headers.get("content-type", "")
        and "# 改名后的会话" in markdown
        and "## 用户" in markdown
        and "### 工具调用 `bash`" in markdown
        and "**结果 · `bash`**" in markdown,
        markdown[:200],
    )
    report.check(
        "导出带下载头",
        "attachment" in exported.headers.get("content-disposition", ""),
        exported.headers.get("content-disposition"),
    )

    # 删除要有历史可删：先跑一轮，确认 trace 存在，再删
    srv.ModelClient = lambda config: ScriptedModel([{"text": "完成"}])
    throwaway = (await client.post("/api/sessions")).json()["id"]
    await client.post(f"/api/sessions/{throwaway}/messages", json={"text": "随便说一句"})
    async with client.stream("GET", f"/api/sessions/{throwaway}/events") as response:
        async for line in response.aiter_lines():
            if line.startswith("data:") and '"run_end"' in line:
                break
    trace_file = srv.TRACES_DIR / f"session-{throwaway}.jsonl"
    report.check("删除前 trace 已存在", trace_file.exists())

    deleted = await client.delete(f"/api/sessions/{throwaway}")
    report.check("删除会话", deleted.status_code == 200 and deleted.json()["deleted"], deleted.text)
    gone = await client.get(f"/api/sessions/{throwaway}")
    report.check("删除后查不到", gone.status_code == 404, gone.text)
    report.check("删除会一并清掉 trace", not trace_file.exists())

    # 运行中的会话不能删
    srv.ModelClient = lambda config: ScriptedModel([{"text": "", "delay": 1.0}])
    busy = (await client.post("/api/sessions")).json()["id"]
    started = (await client.post(f"/api/sessions/{busy}/messages", json={"text": "慢任务"})).json()
    blocked = await client.delete(f"/api/sessions/{busy}")
    report.check("运行中的会话不能删除", blocked.status_code == 409, blocked.text)
    await client.post(f"/api/runs/{started['run_id']}/cancel")

    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())


async def _cases(report: Report) -> None:
    srv.ModelClient = lambda config: ScriptedModel(tool_then_answer())
    async with running_server(srv.app) as base:
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:
            session_id = await _run_first_round(report, client, base)
            await _interject_case(report, client, base)
            await _replay_case(report, client, base)
            await _fork_case(report, client, base)
            await _trace_cases(report, client, session_id)
            await _session_manage_case(report, client, session_id)
            await _permission_mode_case(report, client)
            await _cancel_case(report, client, session_id)


def run(report: Report) -> None:
    asyncio.run(_cases(report))
