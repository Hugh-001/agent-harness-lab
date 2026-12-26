#!/usr/bin/env python3
"""测试用的最小 MCP server（stdio），离线、不依赖任何 SDK。

实现握手、tools/list、tools/call 三个方法，暴露两个工具：
- echo：原样带回文本
- fail：总是返回 isError
"""

from __future__ import annotations

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "原样返回传入的文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要回显的文本"}},
            "required": ["text"],
        },
    },
    {
        "name": "fail",
        "description": "总是失败，用来验证错误回灌",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _reply(request_id: object, result: dict) -> None:
    payload = {"jsonrpc": "2.0", "id": request_id, "result": result}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = message.get("method")
        if "id" not in message:
            continue  # 通知不需要回应

        if method == "initialize":
            _reply(
                message["id"],
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "0"},
                },
            )
        elif method == "tools/list":
            _reply(message["id"], {"tools": TOOLS})
        elif method == "tools/call":
            params = message.get("params") or {}
            if params.get("name") == "echo":
                text = str((params.get("arguments") or {}).get("text", ""))
                _reply(
                    message["id"],
                    {"content": [{"type": "text", "text": f"echo: {text}"}], "isError": False},
                )
            else:
                _reply(
                    message["id"],
                    {"content": [{"type": "text", "text": "这个工具总是失败"}], "isError": True},
                )
        else:
            payload = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": f"未知方法：{method}"},
            }
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
