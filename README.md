# agent-harness-lab

通用 agent 的 harness 核心：一个可跑通、可替换模型、可扩展工具、可调优上下文的最小实现。

不做框架，只做骨架——循环、工具、上下文三件事的边界划清楚，上层接 CLI / Web / SDK 都不用改核心。

## 设计

依赖单向向下，`protocol.py` 是唯一契约，不认识任何 provider：

```
        agent.py          循环 · 停止条件 · 并行工具 · 事件输出
       /        \
 model.py     tools.py   provider 适配 | 声明·注册·审批·执行
       \        /
      protocol.py        消息 / 工具声明 / 工具结果 / 事件
            |
      context.py         历史 · token 预算 · 压缩

  trace.py               侧挂层：包装 model / agent，不改动核心
```

| 模块 | 唯一职责 | 不该出现的东西 |
|---|---|---|
| `harness/protocol.py` | 消息、工具声明、工具结果、模型响应、事件的纯数据定义 | IO、provider 字段、业务逻辑 |
| `harness/model.py` | openai SDK 调用、消息编码、`tool_calls` 增量拼接、异常归一化 | 循环控制、工具执行、上下文裁剪 |
| `harness/tools.py` | pydantic schema、注册表、审批、超时、截断、内置工具 | 模型调用 |
| `harness/approval.py` | 审批策略（免审白名单、危险命令）与 Future 版审批闸门 | provider 字段、渲染 |
| `harness/sandbox.py` | landlock 规则：bash 只能写工作目录与 `/tmp` | 沙箱实现细节 |
| `harness/mcp.py` | MCP 客户端（stdio）与工具注册 | 工具层细节 |
| `harness/context.py` | 历史容器、token 计量、摘要切分、三级压缩 | 循环逻辑 |
| `harness/agent.py` | 循环、停止条件、并行调度、中断收尾、yield 事件 | print、provider 格式 |
| `harness/trace.py` | JSONL 落盘、模型/事件包装、离线回放、从 trace 重建上下文 | 业务逻辑、网络调用 |
| `harness/session.py` | 会话元信息读写：trace 路径 + 原子替换 | 循环逻辑、网络调用、消息存储（归 trace） |
| `cli.py` | 事件渲染、审批交互、trace 开关、会话续跑、配置装配 | 业务逻辑 |
| `web/server.py` | HTTP/SSE 接口、会话管理、run 生命周期、审批转发 | 循环逻辑、工具实现 |

## 快速开始

需要 Python 3.10+。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

在 `.env` 里填 key（默认走 DeepSeek，其它 OpenAI 兼容服务改 `OPENAI_BASE_URL` / `OPENAI_MODEL`）：

```bash
OPENAI_API_KEY=sk-xxx
```

运行：

```bash
.venv/bin/python cli.py                        # 交互模式
.venv/bin/python cli.py "统计当前目录的代码行数"  # 单次任务
.venv/bin/python cli.py --mode accept_edits    # 写文件自动放行，命令仍需确认
.venv/bin/python cli.py --init                 # 扫描工作目录生成 AGENTS.md 初稿
```

交互模式里输入 `/mode read_only` 可以随时切换权限档位，输入 `/init` 生成 AGENTS.md 初稿。

## 事件流

`Agent.run()` 不打印任何东西，只 `yield` 事件。CLI 的渲染层、将来的 Web UI 和 SDK 共用同一个循环。

| 事件 | 含义 |
|---|---|
| `TurnStart` | 新的一轮开始（一次模型调用 + 其触发的工具） |
| `TextDelta` | 模型输出的文本增量 |
| `ToolCallEvent` | 即将执行的工具调用 |
| `ToolResultEvent` | 工具结果（`is_error` 标记失败） |
| `ErrorEvent` | 可展示的错误（模型失败、输出被截断等） |
| `TurnEnd` | 本轮结束，`reason` 为 `assistant` / `max_turns` / `truncated` / `error` |

调用模板：

```python
async for event in agent.run("任务"):
    ...
```

## 工具

工具参数用 pydantic 模型定义，一份定义同时提供 JSON schema、运行时校验和 IDE 补全：

```python
class GrepArgs(BaseModel):
    """在文件里搜索文本。"""          # 类 docstring -> 工具描述

    pattern: str = Field(description="正则表达式")        # Field -> 参数描述
    path: str = Field(default=".", description="搜索范围")


@registry.register
def grep(args: GrepArgs) -> str:
    ...
```

模型转发的参数会先经过 `model_validate`：字段缺失、类型不符、超出 `ge`/`le` 范围都会在**执行前**被拦住，失败原因作为工具结果回灌，模型能看到具体哪个字段错了并自行修正。

### 并发控制

同一轮里的多个工具调用默认并发执行（与 OpenAI `parallel_tool_calls`、Claude 多 `tool_use` 的行为一致）。冲突靠锁 key 收敛，而不是全局串行：

```python
@registry.register(lock=lambda args: path_key(args.path))   # 同文件串行，不同文件并行
def write_file(args: WriteFileArgs) -> str: ...
```

内置策略：

| 工具 | 锁 key | 效果 |
|---|---|---|
| `read_file` / `list_dir` / `glob` / `grep` / `web_fetch` / `todo_write` | 无 | 完全并行 |
| `write_file` / `edit_file` | 解析后的绝对路径 | 同文件排队，不同文件并行 |
| `bash` | `"shell"` | 命令之间串行（副作用无法静态判定） |

内置九个工具：

| 工具 | 作用 | 约束 |
|---|---|---|
| `bash` | 执行 shell 命令，返回退出码与输出 | 默认 landlock 沙箱，超时 600s 内 |
| `read_file` | 读文本文件，带行号 | 限制在 workspace 内 |
| `write_file` | 创建或覆盖文件 | 限制在 workspace 内，返回 unified diff |
| `edit_file` | 精确替换一段文本 | `old_string` 必须唯一，返回 unified diff |
| `list_dir` | 列目录（目录带 `/`、文件带字节数） | 跳过 `.git`、`node_modules`、`.venv` 等，深度 ≤ 3 |
| `glob` | 按通配符找文件，按 mtime 倒序 | 跳过依赖目录，默认上限 200 |
| `grep` | 正则搜索内容，返回 `路径:行号: 内容` | 跳过二进制与 >1MB 文件，最多扫 2000 个文件 |
| `todo_write` | 维护多步任务清单（全量覆盖） | 同时最多一个 `in_progress` |
| `web_fetch` | 抓网页转纯文本（不执行 JS） | 只允许 http/https，拒绝内网地址 |

`list_dir` / `glob` / `grep` 让模型不必再用 `bash` 拼 `find` / `grep`：输出受控、不会被依赖目录淹没，也不会因为一条命令写错就整轮失败。`todo_write` 是纯函数——清单就是那条工具结果，历史里自然带着，没有额外的状态要持久化。

`edit_file` 和 `write_file` 现在返回 unified diff，界面按行着色显示增删，模型也能看到自己到底改了什么。

`web_fetch` 做三件最基础的防护：只允许 `http`/`https`、解析后拒绝回环与私网地址（挡最常见的 SSRF）、内容截断到 `max_chars`。它**不执行 JS**，也不提供搜索——需要搜索引擎或登录态时，用 MCP 接一个现成的服务更合适。

### 审批

`ToolRegistry(approve=...)` 是异步钩子，返回 `True` 放行、`False` 用通用文案拒绝、返回**字符串**则以该理由拒绝。拒绝不会中断循环，而是把理由作为工具结果回灌给模型，让模型自己换方案。

谁来回填这个钩子由前端决定，harness 只提供两种现成实现：

| 入口 | 实现 | 交互 |
|---|---|---|
| CLI | `cli.Approver` | 终端逐条 `y/n/a` |
| Web | `harness.approval.ApprovalGate` | 把请求作为 SSE 事件发给浏览器，等 `POST` 回填；超时默认拒绝 |

两边共享同一套判定（`harness/approval.py` 的 `decide()`）：`bash` 命中 `rm -rf /`、`sudo`、`mkfs`、`dd if=` 等模式时标红危险，但最终仍由用户决定。CLI 交互不能复用 Future 版本（必须就地读键盘），策略却能复用，改规则只改一处。

### 权限模式

四档模式，参考 Claude Code / Codex CLI 的分层。模式决定"放行 / 询问 / 拒绝"，只有询问才真正打断用户：

| 模式 | 只读工具 | 写文件 | `bash` / MCP / 未知工具 |
|---|---|---|---|
| `read_only` | 放行 | 拒绝 | 拒绝 |
| `default`（默认） | 放行 | 询问 | 询问 |
| `accept_edits` | 放行 | 放行 | 询问 |
| `auto` | 放行 | 放行 | 放行 |

- 只读工具：`read_file`、`list_dir`、`glob`、`grep`、`web_fetch`；`todo_write` 无副作用，同样免审。
- 拒绝时回灌的理由会说明"当前是只读模式，请切换模式后再试"，模型据此换方案而不是原地重试。
- 入口：CLI `--mode`、交互里 `/mode accept_edits`、Web 顶栏下拉；也可用 `AGENT_PERMISSION_MODE` 设默认值。
- 非法模式一律回落 `default`——拼错不该意外变成全放行。
- 每轮的模式写进 trace 的 `session` 记录和会话元信息：刷新页面选择不丢，回放也能看出当时是什么档位。

CLI 的行为：

| 场景 | 行为 |
|---|---|
| 只读工具 | 直接放行 |
| `read_only` 模式下的写与执行 | 直接拒绝并回灌理由 |
| 交互终端里需要确认的工具 | 逐条确认，`y` 允许 / `n` 拒绝 / `a` 本会话内该工具总是允许 |
| 非交互（脚本、CI、管道） | 无法确认的一律拒绝，除非 `--mode auto` 或 `AGENT_AUTO_APPROVE=1` |

## 项目记忆（AGENTS.md）

启动时读取两份 `AGENTS.md` 拼进 system prompt：

| 位置 | 用途 |
|---|---|
| `<workspace>/AGENTS.md` | 这个仓库的约定：怎么跑测试、目录结构、代码风格 |
| `~/.agent-harness/AGENTS.md` | 跨项目偏好：回答语言、提交习惯 |

单文件上限 8000 字符、合计 12000 字符，超出截断并标注；文件不存在就不加这段，不会给 prompt 塞噪音。CLI 与 Web 都走 `make_system_prompt()`，行为一致。

Web 的会话在**新建时**读取，改完 AGENTS.md 需要新建会话才会生效（历史会话的 system prompt 已经写进 trace，不回改）。

不知道从哪写起时，CLI 的 `/init`、`--init` 或 Web 侧边栏底部的「生成 AGENTS.md 初稿」会扫描工作目录，给出一份骨架：

| 自动识别 | 来源 |
|---|---|
| 项目简介 | README 第一段正文 |
| 常用命令 | `package.json` 的 scripts、`pyproject.toml` / `requirements.txt`、`tests/`、`cli.py`、`go.mod`、`Cargo.toml`、`Makefile` |
| 目录结构 | 顶层目录与文件（跳过 `node_modules`、`.git`、`.venv` 等） |
| 关键配置 | 上面这些配置文件里实际存在的项 |

初稿不调用模型：确定性生成、离线、可测试。已存在时默认不覆盖（Web 会二次确认，CLI 交互模式问 `y/N`，非交互模式直接跳过）。

## bash 沙箱

`bash` 默认在 **landlock** 沙箱里执行：只能写工作目录和 `/tmp`，读与执行不受限。改 `/etc`、删家目录、`curl | sh` 写系统路径都会被内核直接拒绝（`Permission denied`），不依赖模型自觉，也不依赖你点了几次"允许"。

```
AGENT_SANDBOX=auto   # 默认：能隔离就隔离
AGENT_SANDBOX=on     # 必须有沙箱，不支持就拒绝执行 bash
AGENT_SANDBOX=off    # 明确不隔离
```

为什么是 landlock 而不是 mount namespace / bwrap：普通用户的 user namespace 里不允许把父命名空间的挂载 bind 到新位置，构造"只读根"会直接 `EINVAL`（本机 WSL2 实测），bwrap 同样受这个限制。landlock 是内核 LSM，不需要 root、不需要 namespace，按路径直接放行/拒绝写操作。

实现上分两个文件：`harness/sandbox.py` 负责规则与判据，`harness/sandbox_exec.py` 是子进程入口——先给自己挂上规则，再 `execvp` 换成真正的命令。不用 `preexec_fn`：fork 之后只允许 async-signal-safe 调用，在里面打系统调用属于踩线。

| 行为 | 结果 |
|---|---|
| 写工作目录、`/tmp`、`/dev/shm` | 允许 |
| 写 `~/xxx`、`/etc/*`、`/usr/*` | 拒绝（内核层） |
| 删除工作目录外的文件 | 拒绝 |
| 读任意文件、执行系统命令 | 允许（否则 `ls`、`python` 都跑不了） |
| landlock 不可用（旧内核 / macOS） | `auto` 照常执行并在结果里明确提示"未隔离"；`on` 直接拒绝 |

沙箱上线时故意留了这句提示：本该隔离却没隔离，必须让模型和用户都看见，而不是静默裸跑。

## MCP 接入

项目根目录放一个 `mcp.json`，启动时自动拉起 MCP server，把它们的工具挂到统一注册表：

```json
{
  "servers": {
    "filesystem": {
      "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/path/to/project"],
      "env": {"TOKEN": "..."}
    }
  }
}
```

| 行为 | 说明 |
|---|---|
| 传输 | stdio（JSON-RPC 2.0，按行分帧），只实现 `initialize` / `tools/list` / `tools/call` |
| 工具命名 | `mcp__<server>__<tool>`，不同 server 的同名工具不会互相覆盖 |
| 审批 | 远端工具默认需要确认，卡片上能看到 `[MCP:<server>]` 来源 |
| 失败 | 远端 `isError` 转成 `is_error` 的工具结果；连接断开后调用返回错误，而不是悄悄摘掉工具 |
| 生命周期 | 连接跟着进程（Web 在 lifespan 里建/关），不随单轮 run 重建 |
| 回放 | `--replay` 时不加载 MCP：工具清单要和记录时完全一致，否则 trace 立刻错位 |

不引 MCP SDK：协议只有三步握手加两个方法，自己实现不到百行，省掉一层版本耦合。远端工具的 schema 直接来自对端的 `inputSchema`，走 `ToolRegistry.register_spec` 注册，不经过 pydantic（校验由对端负责）。

`AGENT_MCP_CONFIG` 可以指向别的配置文件；没有 `mcp.json` 就是纯内置工具，不报错。单个 server 起不来只少一组工具，服务照常可用。

## 上下文压缩

超预算时先**摘要**，压不下去才**丢弃**——顺序决定模型会不会失忆：

1. **摘要**：`Agent` 把"system 与最近 8 条之外"的早期对话交给模型，压成"目标 / 已确认事实 / 已完成 / 未完成"四段，替换成一条 `[上下文摘要]`。这次调用会照常写进 trace，回放时顺序一致；失败（网络、额度）只是少一次优化，不打断本轮。
2. **截断**：旧的工具结果保留头尾、省略中间——只留开头会恰好切掉命令输出的末尾，而报错和结论通常在那里。
3. **丢弃**：仍超预算则按"完整单元"从最早处丢（assistant 与它的全部 tool 结果一起丢，避免孤立 tool 消息），并插入 `[上下文压缩]` 标记。
4. **兜底**：极端情况（单条请求本身吃满预算）下连最近的工具结果也截断，保证收敛。

切分点始终对齐"完整单元"：开头不会是孤立 `tool` 消息，结尾不会把带工具调用的 assistant 和它的结果拆开。

不想为摘要多付一次模型调用时，`AGENT_SUMMARIZE=0` 直接走截断。

token 计量优先用 `tiktoken`（`pip install tiktoken`，可选）：装了就是精确值，没装或取不到编码表自动退回字符估算，不影响运行。

## 中断处理

Ctrl-C 打断后，`Agent` 会补一条 `[本轮被中断，未生成完整回复]` 的 assistant 消息，保证历史里不会出现连续 user 消息或孤立 tool 消息，下一轮请求不会因此被接口拒绝。

## Trace 与回放

`--trace` 会把整场运行写成 JSONL，一行一条记录，写完即 flush，进程被打断也不会丢：

```bash
.venv/bin/python cli.py --trace "统计当前目录的代码行数"
# trace: traces/20261226-184209-260abc.jsonl
```

记录类型：

| kind | 内容 |
|---|---|
| `session` | workspace、模型名、system prompt、max_turns |
| `user` | 用户输入 |
| `model_request` | 发给模型的消息、当时的工具清单、消息条数 |
| `model_response` | 完整回复、tool_calls、finish_reason、usage、耗时 |
| `event` | `TurnStart` / `ToolCallEvent` / `ToolResultEvent` / `TurnEnd` |
| `model_error` / `interrupted` | 调用失败或人为中断 |

`TextDelta` 不落盘——完整文本已在 `model_response` 里，逐 token 记录只会让文件膨胀几十倍。

有了 trace 就能离线复跑，不花 token、不联网：

```bash
AGENT_AUTO_APPROVE=1 .venv/bin/python cli.py --replay traces/20261226-184209-260abc.jsonl "统计当前目录的代码行数"
```

回放时模型响应来自记录，**工具会真实执行**——所以它验证的正是"同样的对话，工具行为是否仍然一致"。如果本次运行的请求序列与记录分叉（比如工具结果变了导致模型看到的消息条数不同），回放会直接报 `回放错位`，而不是悄悄用错位的响应。

## 会话续跑

`--session` 指定一个会话文件：不存在就新建，存在就恢复历史，每轮结束后写回。

```bash
.venv/bin/python cli.py --session sessions/main.json "记住：项目代号是 Starling"
# 收到。

.venv/bin/python cli.py --session sessions/main.json "项目代号是什么？"
# 已恢复会话：3 条消息
# Starling。
```

### trace 是唯一事实来源

会话文件（v2）只存元信息——标题、workspace、模型、时间戳、trace 路径，**不存消息**。历史从 trace 重建，界面、回放、续跑读的是同一份数据，不会出现"页面显示的和回放读到的对不上"。

重建不逐事件重放，而是取最后一次 `model_request` 的完整消息快照（它已经吸收了压缩、摘要、插话的结果），再补上这次请求之后的 `model_response` 与工具结果。快照比重放事件更忠实，也不受压缩打乱。如果 run 在工具执行中途被杀，重建时会给缺失的调用补一条"本轮被中断"的占位 tool 消息——否则 `assistant(tool_calls)` 后面缺 `tool`，接口会直接拒绝。

只有两种情况仍把消息写进会话文件：不带 `--trace` 的纯 CLI 会话（没有 trace 可依），以及"新建但还没跑过"的空会话（trace 尚未生成，存一份快照兜底）。v1 老文件继续可读。

写入用临时文件 + `os.replace` 原子替换，写到一半被打断也不会损坏已有会话。文件损坏或版本不兼容时抛 `SessionError`，不会静默丢历史。

代价是历史绑在 trace 文件上：删掉 `traces/` 就等于删掉历史。换来的是回放、fork 这类能力有唯一可信的底座。

## Web UI

面向本地单用户：一个 FastAPI 服务 + 一个 React 页面，跑的是同一套 `Agent` 循环，没有第二份 agent 逻辑。

```bash
# 后端
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn web.server:app --port 8000

# 前端（开发时用 vite，/api 代理到 8000）
cd web/frontend && npm install && npm run dev   # http://localhost:5173
```

只想要一个地址时先打包，FastAPI 会直接托管 `web/frontend/dist`：

```bash
cd web/frontend && npm run build && cd -
.venv/bin/uvicorn web.server:app --port 8000     # http://127.0.0.1:8000
```

界面能力：流式输出（逐 token 追加）、Markdown 渲染与代码高亮、工具卡片（参数 / 结果 / 耗时 / 失败标红，写文件显示 diff，todo 显示清单）、审批按钮（允许 / 拒绝 / 本会话总是允许）、权限模式切换（只读 / 需确认 / 接受编辑 / 全放行，随消息提交）、运行轮数与 token 统计、会话搜索与重命名与删除、会话导出 Markdown、生成 AGENTS.md 初稿、运行中插话（补充指令插入当前任务）、明亮与黑暗主题（跟随系统，可手动切换并记忆）、会话列表与历史回放、运行轨迹面板（右侧可折叠）、空状态示例任务。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/sessions` | 会话列表，`?q=` 按标题与对话内容搜索 |
| `POST` | `/api/sessions` | 新建会话 |
| `GET` | `/api/sessions/{id}` | 历史消息 + 统计 + 是否有在跑的 run + 待确认的调用 + 最近一次权限模式 |
| `PATCH` | `/api/sessions/{id}` | 重命名（`title`，1-60 字符） |
| `DELETE` | `/api/sessions/{id}` | 删除会话，同时删掉对应 trace；运行中返回 `409` |
| `GET` | `/api/sessions/{id}/export` | 导出为 Markdown 附件（对话、工具调用与结果） |
| `POST` | `/api/sessions/{id}/messages` | 提交一轮输入，立即返回 `run_id`（不阻塞）；可带 `permission_mode` 覆盖本轮模式 |
| `POST` | `/api/sessions/{id}/replay` | 在新会话里重放指定轮次（模型响应来自 trace） |
| `POST` | `/api/sessions/{id}/fork` | 从某一轮之前分叉，改写输入后用真实模型重跑 |
| `GET` | `/api/sessions/{id}/events` | SSE 事件流，`?after=<seq>` 从指定序号补发 |
| `POST` | `/api/runs/{id}/approval` | 回填审批结果 |
| `POST` | `/api/runs/{id}/cancel` | 取消本轮 |
| `POST` | `/api/runs/{id}/interject` | 运行中补充指令，排队到下一轮开始前注入 |
| `GET` | `/api/sessions/{id}/trace` | 按 run 分组的 trace 记录，`?run_id=` 可只看单轮 |
| `POST` | `/api/workspace/agents-md` | 生成 AGENTS.md 初稿；已存在返回 `409`，带 `overwrite: true` 才覆盖 |

三条约束决定了这套接口的形状：

1. **一个会话同时只允许一个 run**：并发提交返回 `409`，避免两条历史交错写进同一个 `Context`。
2. **run 独立于 HTTP 连接**：`POST /messages` 只负责启动，事件写进内存缓冲并落 trace；浏览器断线、刷新都不影响执行，重连时凭 `seq` 补齐。`EventSource` 本身只支持 `GET`，所以提交和订阅拆成两个请求——顺带白拿了浏览器的自动重连。
3. **心跳与事件分离**：空闲时每 15 秒发 SSE 注释帧（`sse-starlette` 的 `ping`），不占用事件序号。

审批事件 (`approval_required`) 只是普通事件的一条：`ApprovalGate` 先把它发出去，再 `await` 一个 Future；前端 `POST` 回填后 `Future` 被唤醒，工具才真正执行。超时（默认 300 秒）按拒绝处理，用户关掉页面不会把 run 永久挂住。

### 运行中插话

任务跑起来之后还能补充指令，不用取消重来：`POST /api/runs/{id}/interject` 把话排进队列，`Agent` 在**下一轮开始前**取走并写进历史，界面上的气泡带「插话」标记。

时机是这里唯一的技术点。插在工具执行中间会破坏 `assistant(tool_calls) → tool` 的配对，接口会直接报错。放在"每轮开始"最安全：上一轮的 tool 结果已经就位，新消息排在它后面，序列天然合法。

插话同样走事件流（`interject`），所以刷新页面、断线重连之后仍能还原；run 结束后再插话返回 `409`，提示直接发新消息。

### 轨迹面板

右上角面板按钮打开，右侧出现这一轮的完整时间线：

| 记录 | 面板上显示什么 |
|---|---|
| `运行开始` | 模型名、`max_turns` |
| `模型请求` | 消息条数、当时携带的工具清单；展开能看到发给模型的完整消息 |
| `模型响应` | 耗时、`finish_reason`、token 数、工具调用个数 |
| `调用 bash` / `结果` | 参数、退出码与输出、耗时、失败标红 |
| `第 N 轮开始` / `结束` | 轮次与结束原因 |

点任意一行展开原始 JSON——排查"模型为什么这么答"时，看的是 `模型请求` 里当时到底发了哪些消息，而不是猜。一个会话跑过多轮时，右上角下拉可以切换查看。

面板头部的回环箭头是「重放这一轮」：`POST /api/sessions/{id}/replay` 会在**新会话**里用 `ReplayModel` 重跑该轮，模型响应全部来自 trace（不花钱、不联网），工具真实执行并通过审批。开新会话是刻意的——回放结果要和原记录并排比对，不能污染原历史。

回放的上下文同样来自 trace：取该轮第一次 `模型请求` 的消息快照重建 `Context`（去掉末尾那条 user，交给 `Agent.run` 追加，避免重复），并把 `max_tokens` 给足、关掉摘要——多出一次模型调用就会和记录错位，直接触发 ReplayModel 的校验。

面板头部的分支图标是「从这一轮之前分叉」：弹窗预填该轮原始输入，可以改，确认后在新会话里用**真实模型**重跑。分叉点和回放用的是同一份快照（截到该轮开始），所以不会切在 `tool` 消息上，工具结果与 `tool_calls` 的配对天然成立。原会话原封不动，两个结果可以并排比较。

数据直接读 `traces/session-<id>.jsonl`，没有第二份结构：后端按 `session` 记录切分 run（CLI 写的老 trace 没有 `run_id`，用序号兜底），运行中读到写了一半的行会跳过而不是报 500。面板打开且 run 正在跑时每 2 秒补一次，所以能看到已经发生的模型调用——但逐 token 文本不落盘，文本只在 `模型响应` 里。

`web/frontend` 是 Vite + React + TypeScript + Tailwind v4 + shadcn/ui，事件到界面的折叠逻辑集中在 `src/lib/events.ts`，是纯函数，排查渲染顺序问题时可以直接单测。

### 回答渲染

助手回复按 Markdown 渲染：GFM 表格、有序/无序列表、引用、行内代码；代码块按语言高亮，头部带语言标签和复制按钮，明暗主题各用一套配色。

| 行为 | 说明 |
|---|---|
| 语言支持 | `python` `typescript` `tsx` `javascript` `jsx` `bash` `json` `yaml` `sql` `css` `markdown` `diff`——只注册这些，`PrismLight` 按需打包 |
| 未知语言 | 退化成纯文本代码块，不报错也不猜 |
| 行内 vs 块级 | 有 `language-xxx` 标记或内容跨行就按块级处理，否则按行内代码 |
| 原始 HTML | 不渲染（`react-markdown` 默认跳过），避免工具输出里混进可执行标记 |

流式过程中未闭合的代码围栏会先按代码块渲染，视觉上会有一次小跳变——比"流式时纯文本、结束后整段换成 Markdown"的闪动要好。

## 测试

```bash
.venv/bin/pip install -r requirements-dev.txt   # 只需要 httpx
.venv/bin/python -m tests.run
```

不联网、不花 token：模型响应由脚本提供（`tests/helpers.py` 的 `ScriptedModel`），工具、HTTP、SSE 全是真实执行，`web/server.py` 也跑在真 uvicorn 上——SSE 的分片和心跳在 ASGI 直连下测不出来。

| 文件 | 覆盖 |
|---|---|
| `tests/test_harness.py` | schema 生成、参数校验回灌、审批拒绝、按资源加锁（同文件不丢写 / 不同文件并行）、压缩后无孤立 tool 消息、会话往返、trace 落盘与回放错位检测、`ApprovalGate` 超时与 abort、九个内置工具的边界（跳过依赖目录 / 正则错误 / todo 校验 / diff 输出 / SSRF 拦截）、四档权限判定矩阵、AGENTS.md 注入与截断、`/init` 初稿生成（命令识别 / 目录过滤 / 不覆盖已有） |
| `tests/test_web.py` | 会话 CRUD、并发提交 409、SSE 事件顺序与 seq 连续、审批回填与重复回填 409、`after` 补发、取消后历史收尾、trace 按 run 分组与坏行容错、按 run 覆盖权限模式（只读拒绝写操作、非法模式 400、trace 记录模式）、会话搜索 / 重命名 / 导出 Markdown / 删除（含 trace 清理与运行中 409） |

加用例就是在对应文件的 `_cases` 里写 `report.check(标题, 条件, detail)`：成功打 PASS，失败会把 detail 打出来，退出码非 0。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OPENAI_API_KEY` | 无 | 必填 |
| `OPENAI_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容端点 |
| `OPENAI_MODEL` | `deepseek-chat` | 模型名 |
| `AGENT_WORKSPACE` | `.` | 工具可操作的根目录 |
| `AGENT_MAX_TOKENS` | `32000` | 上下文预算 |
| `AGENT_MAX_TURNS` | `24` | 单次请求最多几轮 |
| `AGENT_AUTO_APPROVE` | 未设置 | 设为 `1` 时默认模式升级为 `auto`（等价全放行，适合脚本） |
| `AGENT_PERMISSION_MODE` | `default` | 权限模式默认值：`read_only` / `default` / `accept_edits` / `auto` |
| `AGENT_INCLUDE_USAGE` | `1` | 设为 `0` 时不发送 `stream_options`（部分网关不认） |
| `AGENT_TRACE_DIR` | `traces` | trace 输出目录；设置后即使不加 `--trace` 也会落盘 |
| `AGENT_SESSION` | 无 | 默认会话文件路径，等价于 `--session` |
| `AGENT_WEB_SESSIONS` | `sessions` | Web 会话快照目录 |
| `AGENT_WEB_PORT` | `8000` | `python -m web.server` 时的监听端口 |
| `AGENT_APPROVAL_TIMEOUT` | `300` | Web 审批超时秒数，超时按拒绝处理 |
| `AGENT_SUMMARIZE` | `1` | 设为 `0` 时上下文超预算直接截断，不调用模型做摘要 |
| `AGENT_SANDBOX` | `auto` | bash 隔离策略：`on` 必须有沙箱、`auto` 能用就用、`off` 不隔离 |
| `AGENT_MCP_CONFIG` | `mcp.json` | MCP server 配置路径，文件不存在就只用内置工具 |

## 已知限制

- **`bash` 与文件工具不互斥**：`bash` 之间会串行，但它与 `write_file` 打同一文件时没有锁保护——shell 的副作用无法静态判定，彻底解决需要文件变更检测。
- **token 估算可能不准**：装了 `tiktoken` 就是精确计数；没装时中日韩字符按 1 token/字、其余按 4 字符/token 估算，误差可能 20% 以上，压缩时机会偏早或偏晚。
- **嵌套参数模型未被充分验证**：pydantic 遇到嵌套模型会生成 `$defs` + `$ref`，部分 OpenAI 兼容网关对 `$ref` 支持不完整。
- **轨迹面板是轮询而非增量**：run 进行中每 2 秒整份重读 trace 文件，会话很长时（几 MB）会明显变慢；真要长跑，需要加"只读新行"的偏移量。
- **前端产物偏大**：约 531 KB（gzip 165 KB），主要是语法高亮与 Markdown 解析。本地从磁盘加载无感，要放到公网得按需拆包（代码块组件可懒加载）。
- **沙箱只挡写，不挡读**：`bash` 仍能读 `~/.ssh`、`~/.aws` 这类文件，也能联网把内容发出去。landlock 的 `READ_FILE` 一旦纳入管控就得自己维护"允许读哪些目录"的白名单（`/usr`、`/lib`、`/proc`…），漏一个就到处报错，所以这版只做写隔离。真要在不可信任务上跑，还得配合网络隔离与凭据分离。
- **沙箱依赖内核**：Linux 需要 landlock（5.13+，本机 WSL2 6.6 实测 ABI 3）；macOS 没有这个机制，`auto` 会降级为不隔离并提示，需要隔离得换平台或上容器。
- **回放会真实执行工具**：只有模型响应来自 trace，`bash`、写文件这些副作用是真的。审批会逐条拦，但回放一条包含危险命令的旧记录时，别顺手全部允许。
- **历史依赖 trace 文件**：会话文件只存元信息，消息从 `traces/` 重建。删掉 trace 就等于删掉历史，`sessions/*.json` 里没有备份（这是"唯一事实来源"的代价，换来的是界面、回放、重建读的是同一份数据）。
- **`web_fetch` 只抓首屏**：不执行 JS，SPA 站点可能只拿到空壳；没有搜索能力，需要搜索引擎或登录态请走 MCP。
- **`grep` 有扫描上限**：跳过 >1MB 与二进制文件，最多扫 2000 个文件；超大仓库里可能漏结果，需要全量搜索时用 `bash` 调 ripgrep 更合适。
- **`list_dir` / `glob` 跳过依赖目录**：`.git`、`node_modules`、`.venv` 等不参与列举与查找，想看这些目录得显式给路径。
- **AGENTS.md 改动需要新建会话**：system prompt 在会话创建时固定并写进 trace，旧会话不会热更新。
- **权限模式只约束工具调用**：`auto` 模式不再拦截任何工具，沙箱是最后一道防线（且只挡写）。
- **会话搜索是内存全量扫描**：本地单用户够用；会话上千条或要按工具输出搜索时，该换成倒排索引。
- **导出只含对话**：Markdown 里有消息、工具参数与结果，但不含 trace 的原始 `model_request` / `usage` 记录；要审计模型输入请直接读 trace。
- **`/init` 初稿不调用模型**：命令识别靠文件名与配置文件，识别不到就留占位，架构性总结需要自己补。

## 下一步

1. 把真实 trace 收成 fixture：现在的用例用脚本模型覆盖协议与接口，还缺"真实模型那次的输入输出"这一层
2. skill：本质是"系统提示词 + 一组工具"的组合包，等工具生态稳定后再抽
3. 子代理：独立上下文 + 独立工具集，把"翻代码"这类探索交给子任务，主会话只拿结论
4. 会话管理：重命名、删除、搜索、导出 Markdown；现在只能新建和打开
5. 轨迹面板增强：增量读取（只读新行）与"点结果跳到对应卡片"（靠 `call_id` 对齐）
6. 读隔离与网络出站管控：landlock 也能管 `READ_FILE`，配合白名单与网络命名空间，才能跑不可信任务
7. MCP 增强：HTTP/SSE 传输、服务端推送的工具变更通知、resources 与 prompts 两类能力
