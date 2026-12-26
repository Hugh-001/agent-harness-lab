"""会话持久化：把 Context 存成 JSON，支持跨进程续跑。

一个会话 = 元信息 + 完整消息历史。写入用临时文件 + 原子替换，
即使写到一半被 Ctrl-C 打断，旧文件也不会损坏。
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

VERSION = 1


class SessionError(RuntimeError):
    """会话文件损坏或版本不兼容。"""


def new_session_path(directory: str | Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(directory) / f"{stamp}-{uuid.uuid4().hex[:6]}.json"


def save_session(
    path: str | Path,
    context: Context,
    meta: dict[str, Any] | None = None,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    created_at = time.time()
    if path.exists():
        # 续写同一个会话时保留首次创建时间
        try:
            created_at = float(json.loads(path.read_text(encoding="utf-8"))["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    payload = {
        "version": VERSION,
        "created_at": created_at,
        "updated_at": time.time(),
        "meta": meta or {},
        "context": context.to_dict(),
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_session(path: str | Path) -> tuple[Context, dict[str, Any]]:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SessionError(f"会话文件不是合法 JSON：{path}（{exc}）") from exc

    if payload.get("version") != VERSION:
        raise SessionError(f"会话文件版本不兼容：{path}（v{payload.get('version')}）")
    if "context" not in payload:
        raise SessionError(f"会话文件缺少 context 字段：{path}")
    return Context.from_dict(payload["context"]), payload.get("meta") or {}
