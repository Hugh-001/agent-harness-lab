"""harness 层回归：schema、参数校验、审批、按资源加锁、压缩、会话、trace 回放。

改 harness 之后先跑这个——它不联网、不花 token。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path

from pydantic import BaseModel, Field

from harness import (
    Agent,
    AgentsMdExists,
    ApprovalGate,
    Context,
    ErrorEvent,
    Message,
    ReplayModel,
    SandboxConfig,
    SessionError,
    TextDelta,
    ToolCall,
    ToolRegistry,
    ToolResult,
    Trace,
    TracedAgent,
    TracedModel,
    TurnEnd,
    build_spec,
    decide,
    draft_agents_md,
    landlock_abi,
    load_instructions,
    load_session,
    make_system_prompt,
    normalize_mode,
    register_builtin,
    save_session,
    write_agents_md,
)
from harness import config as harness_config

from .helpers import Report, ScriptedModel, temp_dir


class GrepArgs(BaseModel):
    """在文件里搜索文本。"""

    pattern: str = Field(description="正则表达式")
    path: str = Field(default=".", description="搜索范围")


class AppendArgs(BaseModel):
    """向文件追加一行。"""

    path: str
    line: str


class NoteArgs(BaseModel):
    """记录一条笔记。"""

    text: str


def _grep(args: GrepArgs) -> str:
    return args.pattern


async def _tools_case(report: Report) -> None:
    spec = build_spec(_grep)
    report.check(
        "schema 来自 pydantic 且去掉了 title",
        spec.parameters["properties"]["pattern"]["description"] == "正则表达式"
        and "title" not in spec.parameters
        and spec.parameters["required"] == ["pattern"],
        spec.parameters,
    )

    registry = ToolRegistry()
    registry.register(_grep, name="grep")

    missing = await registry.execute(ToolCall("c1", "grep", {}))
    report.check(
        "缺必填参数时把校验错误回灌给模型",
        missing.is_error and "pattern" in missing.content,
        missing.content,
    )

    unknown = await registry.execute(ToolCall("c2", "nope", {}))
    report.check("未知工具直接报错", unknown.is_error and "nope" in unknown.content, unknown.content)

    async def deny(_call: ToolCall) -> bool:
        return False

    denied = ToolRegistry(approve=deny)
    denied.register(_grep, name="grep")
    blocked = await denied.execute(ToolCall("c3", "grep", {"pattern": "x"}))
    report.check("审批拒绝后不回灌执行结果", blocked.is_error and "拒绝" in blocked.content, blocked.content)


async def _lock_case(report: Report) -> None:
    """同一文件的并发写不能丢；不同文件必须能并行。

    追加工具先读后写，中间 sleep 一个窗口——没有锁就必然丢写，
    这正是之前工具串行/并行那个坑的复现条件。
    """
    root = temp_dir()

    async def append(args: AppendArgs) -> str:
        await asyncio.sleep(0.03)
        target = root / args.path
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        target.write_text(current + args.line + "\n", encoding="utf-8")
        return "ok"

    registry = ToolRegistry()
    registry.register(append, lock=lambda args: str((root / args.path).resolve()))

    await asyncio.gather(
        *[
            registry.execute(ToolCall(f"s{i}", "append", {"path": "same.txt", "line": str(i)}))
            for i in range(10)
        ]
    )
    lines = (root / "same.txt").read_text(encoding="utf-8").splitlines()
    report.check("同文件并发不丢写", len(lines) == 10, lines)

    started = time.monotonic()
    await asyncio.gather(
        *[
            registry.execute(ToolCall(f"p{i}", "append", {"path": f"f{i}.txt", "line": "x"}))
            for i in range(3)
        ]
    )
    elapsed = time.monotonic() - started
    # 三个文件各 0.03s：串行要 0.09s，并行应接近 0.03s
    report.check("不同文件之间并行", elapsed < 0.075, f"{elapsed:.3f}s")


async def _context_case(report: Report) -> None:
    context = Context(system_prompt="你是测试 agent", max_tokens=200, keep_recent=4, tool_result_limit=50)
    for index in range(12):
        context.add(Message.user(f"问题 {index} " + "x" * 40))
        context.add(Message.assistant("好的", [ToolCall(f"c{index}", "bash", {"command": "ls"})]))
        context.add(Message.tool(ToolResult(f"c{index}", "bash", f"HEAD{index}-" + "y" * 200 + f"-TAIL{index}")))

    before = context.tokens()
    context.compact()
    after = context.tokens()

    report.check("压缩后 token 下降", after < before, f"{before} -> {after}")
    report.check(
        "压缩后没有孤立 tool 消息",
        context.messages[0].role == "system"
        and all(
            message.role != "tool" or (index > 0 and context.messages[index - 1].role == "assistant")
            for index, message in enumerate(context.messages)
        ),
        [message.role for message in context.messages],
    )

    kept = [message.content for message in context.messages if message.role == "tool"]
    report.check(
        "工具结果保留头尾、省略中间",
        bool(kept)
        and all("中间省略" in text for text in kept)
        and any(text.startswith("HEAD") for text in kept)
        and any("-TAIL" in text.split("中间省略")[-1] for text in kept),
        kept[:2],
    )


async def _summary_case(report: Report) -> None:
    """超预算时先用模型摘要早期对话，而不是直接丢掉。"""
    steps = [
        {"text": "摘要：目标是统计代码行数；已确认 cli.py 有 302 行；下一步汇总输出。"},
        {"text": "根据摘要，任务完成了。"},
    ]
    # 预算压到很小：摘要写回后仍超预算，会继续走"丢弃"，用来验证摘要不会被自己删掉
    context = Context(system_prompt="你是测试 agent", max_tokens=60, keep_recent=4)
    for index in range(10):
        context.add(Message.user(f"问题 {index} " + "x" * 30))
        context.add(Message.assistant("好的", [ToolCall(f"c{index}", "bash", {"command": "ls"})]))
        context.add(Message.tool(ToolResult(f"c{index}", "bash", "y" * 120)))

    agent = Agent(model=ScriptedModel(steps), tools=ToolRegistry(), context=context, max_turns=2)
    events = [event async for event in agent.run("继续")]

    messages = context.messages
    report.check(
        "超预算时优先摘要",
        context.summaries == 1 and any("cli.py 有 302 行" in message.content for message in messages),
        [message.role for message in messages],
    )
    report.check("摘要替换了早期消息", len(messages) < 31, len(messages))
    report.check(
        "摘要后没有孤立 tool 消息",
        all(
            message.role != "tool" or (index > 0 and messages[index - 1].role == "assistant")
            for index, message in enumerate(messages)
        ),
        [message.role for message in messages],
    )
    report.check(
        "摘要后主流程照常结束",
        any(isinstance(event, TurnEnd) and event.reason == "assistant" for event in events),
    )


async def _session_case(report: Report) -> None:
    # 无 trace 时退化为直接存 context（纯 CLI 会话）
    path = temp_dir() / "session.json"
    context = Context(system_prompt="s")
    context.add(Message.user("你好"))
    context.add(Message.assistant("在", [ToolCall("c1", "bash", {"command": "ls"})]))
    save_session(path, {"title": "测试会话"}, context=context)

    loaded, meta = load_session(path)
    report.check(
        "会话往返保持消息与 tool_calls",
        len(loaded.messages) == 3
        and loaded.messages[2].tool_calls[0].name == "bash"
        and meta.get("title") == "测试会话",
        loaded.to_dict(),
    )

    broken = path.parent / "broken.json"
    broken.write_text('{"version": 99, "context": {}}', encoding="utf-8")
    try:
        load_session(broken)
        raised = False
    except SessionError:
        raised = True
    report.check("版本不兼容抛 SessionError", raised)


async def _trace_source_case(report: Report) -> None:
    """trace 是唯一事实来源：会话文件不含消息，历史从 trace 重建。"""
    directory = temp_dir()
    trace_path = directory / "session-trace.jsonl"
    trace = Trace(trace_path)

    trace.write("session", run_id="r1", model="x", system_prompt="你是测试 agent")
    steps = [
        {
            "text": "先记一条。",
            "tool_calls": [ToolCall("c1", "note", {"text": "x"})],
            "finish_reason": "tool_calls",
        },
        {"text": "完成。"},
    ]
    registry = ToolRegistry()
    registry.register(_note, name="note")
    context = Context("你是测试 agent")
    agent = TracedAgent(
        Agent(model=TracedModel(ScriptedModel(steps), trace), tools=registry, context=context),
        trace,
    )
    [event async for event in agent.run("做个测试")]
    trace.close()

    path = directory / "session.json"
    save_session(path, {"title": "只存元信息"}, context=context, trace=trace_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    report.check("会话文件不再内嵌消息", "context" not in payload and payload.get("trace"), payload)

    loaded, meta = load_session(path)
    roles = [message.role for message in loaded.messages]
    report.check(
        "历史从 trace 完整重建",
        roles == ["system", "user", "assistant", "tool", "assistant"],
        roles,
    )
    report.check(
        "重建后内容与工具结果不丢",
        loaded.messages[1].content == "做个测试"
        and loaded.messages[3].content == "收到 x"
        and loaded.messages[4].content == "完成。",
        [(message.role, message.content[:20]) for message in loaded.messages],
    )
    report.check("加载后能拿到 trace 路径", meta.get("trace_path") == str(trace_path), meta)

    # 老版本（v1）文件仍可直接读
    legacy = directory / "legacy.json"
    legacy.write_text(
        json.dumps(
            {
                "version": 1,
                "meta": {"title": "老会话"},
                "context": {"system_prompt": "s", "messages": [{"role": "system", "content": "s"}]},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    old, old_meta = load_session(legacy)
    report.check("v1 会话文件仍可读", old_meta.get("title") == "老会话" and len(old.messages) == 1)

    # 新建但还没跑过的会话：trace 文件尚不存在，靠快照兜底
    fresh_trace = directory / "not-yet.jsonl"
    fresh = directory / "fresh.json"
    save_session(fresh, {"title": "空会话"}, context=Context("s"), trace=fresh_trace)
    fresh_loaded, _ = load_session(fresh)
    report.check(
        "未跑过的会话也能加载",
        [message.role for message in fresh_loaded.messages] == ["system"],
        [message.role for message in fresh_loaded.messages],
    )


async def _trace_case(report: Report) -> None:
    """跑一遍假对话 → 落 trace → 用 trace 离线回放，事件序列必须一致。"""
    steps = [
        {
            "text": "先记一条笔记。",
            "tool_calls": [ToolCall("c1", "note", {"text": "hi"})],
            "finish_reason": "tool_calls",
        },
        {"text": "完成。", "usage": {"total_tokens": 9}},
    ]

    def build(model, context: Context) -> Agent:
        registry = ToolRegistry()
        registry.register(_note)
        return Agent(model=model, tools=registry, context=context, max_turns=4)

    trace_path = temp_dir() / "run.jsonl"
    trace = Trace(trace_path)
    first_agent = build(TracedModel(ScriptedModel(steps), trace), Context(system_prompt="s"))
    first = [event async for event in TracedAgent(first_agent, trace).run("记一下")]
    trace.close()

    kinds = trace_path.read_text(encoding="utf-8")
    report.check(
        "trace 落盘包含模型请求与响应",
        kinds.count('"kind": "model_response"') == 2 and '"kind": "model_request"' in kinds,
    )

    second_agent = build(ReplayModel(trace_path), Context(system_prompt="s"))
    second = [event async for event in second_agent.run("记一下")]

    def outline(events: list) -> list[str]:
        return [type(event).__name__ for event in events if not isinstance(event, TextDelta)]

    report.check("trace 回放事件序列一致", outline(first) == outline(second), (outline(first), outline(second)))

    # 历史比记录多一条 → 请求的消息数对不上，回放必须报错而不是用错位的响应
    drifted_context = Context(system_prompt="s")
    drifted_context.add(Message.assistant("记录里没有的一条历史"))
    drifted_events = [
        event async for event in build(ReplayModel(trace_path), drifted_context).run("记一下")
    ]
    errors = [event.message for event in drifted_events if isinstance(event, ErrorEvent)]
    report.check("回放错位能被检测到", any("错位" in message for message in errors), errors)


def _note(args: NoteArgs) -> str:
    return f"收到 {args.text}"


async def _gate_case(report: Report) -> None:
    seen = []
    gate = ApprovalGate(on_request=lambda request: seen.append(request), timeout=0.05)

    report.check("只读工具免审", await gate(ToolCall("c0", "read_file", {})) is True)

    pending = asyncio.create_task(gate(ToolCall("c1", "bash", {"command": "sudo ls"})))
    await asyncio.sleep(0.01)
    report.check(
        "危险命令被标记并挂起",
        gate.pending == ["c1"] and seen and seen[-1].dangerous is True,
        (gate.pending, seen),
    )
    report.check("前端回填后放行", gate.resolve("c1", True) is True and await pending is True)

    report.check("超时按拒绝处理", await gate(ToolCall("c2", "write_file", {"path": "x"})) is False)

    waiting = asyncio.create_task(gate(ToolCall("c3", "write_file", {"path": "y"})))
    await asyncio.sleep(0.01)
    gate.abort()
    report.check("abort 释放等待中的确认", await waiting is False)


async def _sandbox_case(report: Report) -> None:
    """bash 只能写工作目录和 /tmp，越界写/删必须被内核拒绝。"""
    if landlock_abi() <= 0:
        print("  SKIP 沙箱用例（当前内核对 landlock 支持不足）")
        return

    # workspace 放在家目录：/tmp 本身可写，拿它当 workspace 会掩盖越界写入
    root = Path(tempfile.mkdtemp(prefix="harness-sandbox-", dir=str(Path.home())))
    probe = Path.home() / "harness-sandbox-probe.txt"
    victim = Path.home() / "harness-sandbox-victim.txt"
    victim.write_text("keep", encoding="utf-8")

    registry = ToolRegistry()
    register_builtin(registry, root, sandbox=SandboxConfig(mode="on"))
    try:
        inside = await registry.execute(
            ToolCall("s1", "bash", {"command": "echo ok > inside.txt && cat inside.txt"})
        )
        report.check("沙箱内可写工作目录", "ok" in inside.content and not inside.is_error, inside.content)

        outside = await registry.execute(ToolCall("s2", "bash", {"command": f"echo bad > {probe}"}))
        report.check(
            "沙箱外写被内核拒绝",
            "Permission denied" in outside.content and not probe.exists(),
            outside.content,
        )

        removed = await registry.execute(ToolCall("s3", "bash", {"command": f"rm -f {victim} && echo removed"}))
        report.check("沙箱外删除被内核拒绝", victim.exists() and "removed" not in removed.content, removed.content)

        read = await registry.execute(ToolCall("s4", "bash", {"command": "cat /etc/hostname"}))
        report.check("沙箱内仍可读系统文件", "退出码：0" in read.content, read.content)

        tmp = await registry.execute(
            ToolCall(
                "s5",
                "bash",
                {"command": "echo t > /tmp/harness-sandbox-probe.txt && cat /tmp/harness-sandbox-probe.txt"},
            )
        )
        report.check("沙箱允许写 /tmp", "t" in tmp.content and not tmp.is_error, tmp.content)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        probe.unlink(missing_ok=True)
        victim.unlink(missing_ok=True)
        Path("/tmp/harness-sandbox-probe.txt").unlink(missing_ok=True)


async def _steering_case(report: Report) -> None:
    """运行中插话：每轮开始前注入，且必须排在工具结果之后。"""
    steps = [
        {
            "text": "先记一条笔记。",
            "tool_calls": [ToolCall("c1", "note", {"text": "x"})],
            "finish_reason": "tool_calls",
        },
        {"text": "按补充的指令收尾。"},
    ]
    queue = ["顺便把 tests 目录也看一下"]
    turns = {"count": 0}

    async def steering() -> str | None:
        # 第一次问（第 1 轮）还没插话，模拟"用户在第一轮跑起来之后才补充"
        turns["count"] += 1
        return queue.pop(0) if turns["count"] >= 2 and queue else None

    registry = ToolRegistry()
    registry.register(_note)
    context = Context("s")
    agent = Agent(
        model=ScriptedModel(steps),
        tools=registry,
        context=context,
        max_turns=3,
        steering=steering,
    )
    events = [event async for event in agent.run("开始")]

    contents = [(message.role, message.content) for message in context.messages]
    users = [text for role, text in contents if role == "user"]
    report.check("插话被注入历史", "顺便把 tests 目录也看一下" in users, users)

    tool_index = next(
        (index for index, (role, _) in enumerate(contents) if role == "tool"), -1
    )
    steering_index = next(
        (index for index, (_, text) in enumerate(contents) if text == "顺便把 tests 目录也看一下"),
        -1,
    )
    report.check(
        "插话排在工具结果之后，不破坏消息配对",
        tool_index >= 0
        and steering_index > tool_index
        and all(
            message.role != "tool"
            or (index > 0 and context.messages[index - 1].role == "assistant")
            for index, message in enumerate(context.messages)
        ),
        contents,
    )
    report.check("插话后主流程正常结束", any(isinstance(event, TurnEnd) for event in events))


async def _replay_run_case(report: Report) -> None:
    """按 run_id 回放单轮：能选中该轮的记录、拿到起点快照并跑通。"""
    path = temp_dir() / "runs.jsonl"
    trace = Trace(path)

    def build(model, context: Context) -> Agent:
        return Agent(model=model, tools=ToolRegistry(), context=context, max_turns=2)

    trace.write("session", run_id="r1", model="x", max_turns=2)
    first = TracedAgent(build(TracedModel(ScriptedModel([{"text": "第一轮完成"}]), trace), Context("s")), trace)
    [event async for event in first.run("第一轮任务")]

    trace.write("session", run_id="r2", model="x", max_turns=2)
    second = TracedAgent(
        build(TracedModel(ScriptedModel([{"text": "第二轮完成"}]), trace), Context("s")), trace
    )
    [event async for event in second.run("第二轮任务")]
    trace.close()

    replay = ReplayModel(path, "r2")
    report.check(
        "按 run_id 选中指定轮次",
        replay.user_text == "第二轮任务" and len(replay.initial_messages) == 2,
        (replay.user_text, replay.initial_messages),
    )

    context = Context.from_dict(
        {
            "system_prompt": "s",
            "messages": replay.initial_messages[:-1],
            "max_tokens": 10**7,
        }
    )
    agent = Agent(model=replay, tools=ToolRegistry(), context=context, max_turns=2, summarize=False)
    events = [event async for event in agent.run("第二轮任务")]
    report.check(
        "按 run 回放能跑通",
        any(isinstance(event, TextDelta) and "第二轮" in event.text for event in events),
        [type(event).__name__ for event in events],
    )

    try:
        ReplayModel(path, "nope")
        report.check("不存在的 run 报错", False, "没有抛异常")
    except ValueError:
        report.check("不存在的 run 报错", True)


async def _builtin_tools_case(report: Report) -> None:
    """新增内置工具：列举、查找、搜索、todo、抓网页与 diff 输出。"""
    root = temp_dir("harness-tools-")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\nhello world\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("hello\n", encoding="utf-8")

    registry = ToolRegistry()
    register_builtin(registry, root)

    listing = await registry.execute(ToolCall("t1", "list_dir", {"path": ".", "depth": 2}))
    report.check(
        "list_dir 递归列举并跳过依赖目录",
        "src/" in listing.content
        and "app.py" in listing.content
        and "README.md" in listing.content
        and "node_modules" not in listing.content,
        listing.content,
    )

    found = await registry.execute(ToolCall("t2", "glob", {"pattern": "**/*.py"}))
    report.check(
        "glob 命中目标文件且跳过 node_modules",
        "src/app.py" in found.content and "lib.js" not in found.content,
        found.content,
    )

    hits = await registry.execute(ToolCall("t3", "grep", {"pattern": "hello", "path": "."}))
    report.check(
        "grep 返回 路径:行号: 内容",
        "README.md:2: hello world" in hits.content and "lib.js" not in hits.content,
        hits.content,
    )

    bad_regex = await registry.execute(ToolCall("t4", "grep", {"pattern": "("}))
    report.check("非法正则作为错误信息回灌", "正则" in bad_regex.content, bad_regex.content)

    todos = await registry.execute(
        ToolCall(
            "t5",
            "todo_write",
            {
                "todos": [
                    {"content": "读代码", "status": "completed"},
                    {"content": "改代码", "status": "in_progress"},
                ]
            },
        )
    )
    report.check(
        "todo_write 渲染清单与进度",
        "[x] 1. 读代码" in todos.content
        and "[~] 2. 改代码" in todos.content
        and "1/2 完成" in todos.content,
        todos.content,
    )

    two_running = await registry.execute(
        ToolCall(
            "t6",
            "todo_write",
            {
                "todos": [
                    {"content": "a", "status": "in_progress"},
                    {"content": "b", "status": "in_progress"},
                ]
            },
        )
    )
    report.check("todo_write 拒绝多个进行中", "只能有一个" in two_running.content, two_running.content)

    edited = await registry.execute(
        ToolCall(
            "t7",
            "edit_file",
            {"path": "src/app.py", "old_string": "return 'hi'", "new_string": "return 'hello'"},
        )
    )
    report.check(
        "edit_file 返回 unified diff",
        "@@" in edited.content and "+    return 'hello'" in edited.content,
        edited.content,
    )

    written = await registry.execute(
        ToolCall("t8", "write_file", {"path": "notes.txt", "content": "第一行\n"})
    )
    report.check(
        "write_file 新文件也给出 diff",
        "notes.txt" in written.content and "+第一行" in written.content,
        written.content,
    )

    # web_fetch 不联网也要能挡住内网地址与非法协议
    blocked = await registry.execute(ToolCall("t9", "web_fetch", {"url": "http://127.0.0.1:8000/"}))
    report.check("web_fetch 拒绝内网地址", blocked.is_error and "内网" in blocked.content, blocked.content)

    scheme = await registry.execute(ToolCall("t10", "web_fetch", {"url": "file:///etc/passwd"}))
    report.check("web_fetch 拒绝非 http 协议", scheme.is_error and "http" in scheme.content, scheme.content)


async def _permission_case(report: Report) -> None:
    """四档权限模式：判定矩阵、只读回灌、接受编辑放行、命令仍需确认。"""
    cases = {
        ("read_only", "read_file"): "allow",
        ("read_only", "glob"): "allow",
        ("read_only", "web_fetch"): "allow",
        ("read_only", "write_file"): "deny",
        ("read_only", "bash"): "deny",
        ("default", "write_file"): "ask",
        ("default", "bash"): "ask",
        ("default", "todo_write"): "allow",
        ("accept_edits", "edit_file"): "allow",
        ("accept_edits", "bash"): "ask",
        ("auto", "bash"): "allow",
        ("default", "mcp__fs__read"): "ask",
    }
    wrong = [
        f"{mode}/{name} -> {decide(mode, ToolCall('c', name, {}))}（期望 {want}）"
        for (mode, name), want in cases.items()
        if decide(mode, ToolCall("c", name, {})) != want
    ]
    report.check("权限模式判定矩阵", not wrong, wrong)
    report.check(
        "非法模式回落到 default",
        normalize_mode("nope") == "default" and normalize_mode(None) == "default",
    )

    readonly = ToolRegistry(approve=ApprovalGate(mode="read_only"))
    register_builtin(readonly, temp_dir("harness-readonly-"))
    denied = await readonly.execute(ToolCall("p1", "write_file", {"path": "x.txt", "content": "x"}))
    report.check(
        "只读模式拒绝写文件并回灌理由",
        denied.is_error and "只读" in denied.content,
        denied.content,
    )

    root = temp_dir("harness-perm-")
    accept = ToolRegistry(approve=ApprovalGate(mode="accept_edits"))
    register_builtin(accept, root)
    allowed = await accept.execute(ToolCall("p2", "write_file", {"path": "a.txt", "content": "ok"}))
    report.check(
        "接受编辑模式下写文件不询问",
        not allowed.is_error and (root / "a.txt").exists(),
        allowed.content,
    )

    requested: list = []
    gate = ApprovalGate(
        on_request=lambda request: requested.append(request), timeout=0.05, mode="accept_edits"
    )
    edit_ok = await gate(ToolCall("p3", "edit_file", {"path": "a.txt"}))
    bash_result = await gate(ToolCall("p4", "bash", {"command": "ls"}))
    report.check(
        "接受编辑模式下命令仍需确认（超时按拒绝）",
        edit_ok is True and bash_result is False and [item.name for item in requested] == ["bash"],
        (edit_ok, bash_result, [item.name for item in requested]),
    )


def _scaffold_case(report: Report) -> None:
    """/init 初稿：识别命令、跳过依赖目录、已存在时不覆盖。"""
    root = temp_dir("harness-init-")
    (root / "README.md").write_text(
        "# Demo\n\n一个用于测试 AGENTS.md 初稿生成的小项目。\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "cli.py").write_text("", encoding="utf-8")
    (root / "node_modules").mkdir()

    draft = draft_agents_md(root)
    report.check(
        "初稿包含项目简介与命令",
        "一个用于测试 AGENTS.md 初稿生成的小项目" in draft
        and "python -m pytest" in draft
        and "python cli.py" in draft,
        draft,
    )
    report.check(
        "初稿目录树跳过依赖目录",
        "tests/" in draft and "node_modules" not in draft,
        draft,
    )

    path = write_agents_md(root)
    report.check("初稿写入 AGENTS.md", path.exists() and "## 常用命令" in path.read_text(encoding="utf-8"))

    try:
        write_agents_md(root)
        report.check("已存在时拒绝覆盖", False, "没有抛异常")
    except AgentsMdExists:
        report.check("已存在时拒绝覆盖", True)

    write_agents_md(root, overwrite=True)
    report.check("overwrite=True 可以覆盖", "## 常用命令" in path.read_text(encoding="utf-8"))

    node = temp_dir("harness-init-node-")
    (node / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest", "dev": "vite"}}), encoding="utf-8"
    )
    node_draft = draft_agents_md(node)
    report.check(
        "识别 npm 脚本",
        "npm install" in node_draft and "npm run test" in node_draft and "npm run dev" in node_draft,
        node_draft,
    )


def _instructions_case(report: Report) -> None:
    """AGENTS.md：项目级与用户级都注入，超长截断，没有就不加噪音。"""
    original = harness_config.USER_INSTRUCTION_FILE
    try:
        root = temp_dir("harness-memory-")
        (root / "AGENTS.md").write_text("测试命令：python -m tests.run\n", encoding="utf-8")
        harness_config.USER_INSTRUCTION_FILE = Path("/nonexistent/AGENTS.md")

        prompt = make_system_prompt(root)
        report.check(
            "项目级 AGENTS.md 注入系统提示词",
            "项目约定" in prompt and "python -m tests.run" in prompt,
            prompt,
        )

        (root / "AGENTS.md").write_text("x" * 9000, encoding="utf-8")
        loaded = load_instructions(root)
        report.check("AGENTS.md 超长被截断", len(loaded) < 9000 and "已截断" in loaded, len(loaded))

        empty = temp_dir("harness-nomem-")
        report.check("没有 AGENTS.md 时不加噪音", "项目约定" not in make_system_prompt(empty))

        user_file = temp_dir("harness-user-mem-") / "AGENTS.md"
        user_file.write_text("用户偏好：回答简短", encoding="utf-8")
        harness_config.USER_INSTRUCTION_FILE = user_file
        report.check("用户级 AGENTS.md 也生效", "回答简短" in make_system_prompt(empty))
    finally:
        harness_config.USER_INSTRUCTION_FILE = original


async def _cases(report: Report) -> None:
    await _tools_case(report)
    await _lock_case(report)
    await _context_case(report)
    await _summary_case(report)
    await _steering_case(report)
    await _session_case(report)
    await _trace_source_case(report)
    await _trace_case(report)
    await _replay_run_case(report)
    await _gate_case(report)
    await _builtin_tools_case(report)
    await _permission_case(report)
    _instructions_case(report)
    _scaffold_case(report)
    await _sandbox_case(report)


def run(report: Report) -> None:
    asyncio.run(_cases(report))
