"""会话持久化：trace 是唯一事实来源，会话文件只存元信息。

以前消息会同时写进 session.json 和 trace.jsonl 两份，容易出现"界面看到的"
和"回放读到的"不一致。现在只要有 trace，就只记 trace 路径；加载时从 trace
重建历史。没有 trace 的纯 CLI 会话才退化为直接存 context。

写入仍用临时文件 + 原子替换，写到一半被 Ctrl-C 打断不会损坏旧文件。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .context import Context
from .trace import load_context

VERSION = 2
LEGACY_VERSION = 1


class SessionError(RuntimeError):
    """会话文件损坏或版本不兼容。"""


def new_session_path(directory: str | Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(directory) / f"{stamp}-{uuid.uuid4().hex[:6]}.json"


def save_session(
    path: str | Path,
    meta: dict[str, Any] | None = None,
    *,
    context: Context | None = None,
    trace: str | Path | None = None,
) -> Path:
    """写会话文件。

    给了 trace 就只记路径，消息交给 trace；没给 trace 才退化为存 context
    （CLI 不带 --trace 时就是这种）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    created_at = time.time()
    if path.exists():
        # 续写同一个会话时保留首次创建时间
        try:
            created_at = float(json.loads(path.read_text(encoding="utf-8"))["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    payload: dict[str, Any] = {
        "version": VERSION,
        "created_at": created_at,
        "updated_at": time.time(),
        "meta": meta or {},
    }
    if trace is not None:
        resolved = Path(trace).expanduser().resolve()
        payload["trace"] = str(resolved)
        # 新会话还没跑过，trace 尚不存在：先存一份快照兜底，
        # 否则"创建后立刻重启"会遇到既没有 trace 也没有 context 的文件
        if context is not None and not resolved.exists():
            payload["context"] = context.to_dict()
    elif context is not None:
        payload["context"] = context.to_dict()
    else:
        raise ValueError("save_session 需要 trace 或 context 之一")

    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_session(path: str | Path) -> tuple[Context, dict[str, Any]]:
    """读会话：优先从 trace 重建，没有 trace 才读内嵌 context。

    返回的 meta 里会带上 trace_path，方便调用方继续追加 trace。
    """
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SessionError(f"会话文件不是合法 JSON：{path}（{exc}）") from exc

    version = payload.get("version")
    if version not in (LEGACY_VERSION, VERSION):
        raise SessionError(f"会话文件版本不兼容：{path}（v{version}）")

    meta = dict(payload.get("meta") or {})
    trace_path = payload.get("trace")
    if trace_path:
        resolved = Path(trace_path).expanduser()
        if not resolved.is_absolute():
            resolved = (path.parent / resolved).resolve()
        if resolved.exists():
            context = load_context(resolved)
            meta["trace_path"] = str(resolved)
            return context, meta

    if "context" not in payload:
        raise SessionError(f"会话文件既没有可用的 trace，也没有 context：{path}")
    return Context.from_dict(payload["context"]), meta
