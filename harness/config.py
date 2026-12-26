"""运行时配置：从环境变量装配模型与 system prompt。

CLI 和 Web 都必须拿到同一套配置和同一段 system prompt，
否则同一个会话换个入口行为就变了，所以放在 harness 里而不是各自的入口脚本。
"""

from __future__ import annotations

import os
from pathlib import Path

from .model import ModelConfig


def load_env(path: str | Path = ".env") -> None:
    """极简 .env 读取：不覆盖已存在的环境变量，避免额外依赖。"""
    target = Path(path)
    if not target.exists():
        return
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def build_model_config() -> ModelConfig:
    return ModelConfig(
        api_key=os.environ.get("OPENAI_API_KEY", ""),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com/v1"),
        model=os.environ.get("OPENAI_MODEL", "deepseek-chat"),
        include_usage=os.environ.get("AGENT_INCLUDE_USAGE", "1") != "0",
    )


def make_system_prompt(workspace: str | Path) -> str:
    base = (
        f"你是一个通用 agent，工作目录是 {Path(workspace).expanduser().resolve()}。"
        "通过工具完成用户任务，每次只做必要的调用，完成后用简洁中文说明结果。"
    )
    extra = load_instructions(workspace)
    if not extra:
        return base
    return (
        f"{base}\n\n以下是项目约定（AGENTS.md），请优先遵守；"
        f"与用户当前指令冲突时以用户为准：\n{extra}"
    )


# 项目记忆文件名：仓库根目录一份，用户级一份（跨项目偏好）
INSTRUCTION_FILE = "AGENTS.md"
USER_INSTRUCTION_FILE = Path.home() / ".agent-harness" / "AGENTS.md"
MAX_INSTRUCTION_CHARS = 8000
MAX_TOTAL_INSTRUCTION_CHARS = 12000


def load_instructions(workspace: str | Path) -> str:
    """读取项目级与用户级 AGENTS.md，拼成一段附加说明。

    文件不存在或读不出来就跳过——记忆是增强项，不能阻断启动。
    """
    root = Path(workspace).expanduser().resolve()
    blocks: list[str] = []
    for path in (root / INSTRUCTION_FILE, USER_INSTRUCTION_FILE):
        text = _read_instruction(path)
        if text:
            blocks.append(f"[{path}]\n{text}")
    merged = "\n\n".join(blocks).strip()
    if len(merged) > MAX_TOTAL_INSTRUCTION_CHARS:
        merged = merged[:MAX_TOTAL_INSTRUCTION_CHARS] + "\n…（AGENTS.md 已截断）"
    return merged


def _read_instruction(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(text) > MAX_INSTRUCTION_CHARS:
        text = text[:MAX_INSTRUCTION_CHARS] + "\n…（已截断）"
    return text


def summary_enabled() -> bool:
    """上下文超预算时要不要调模型做摘要。关掉就只做截断，省一次调用。"""
    return os.environ.get("AGENT_SUMMARIZE", "1") != "0"


def mcp_config_path() -> Path:
    """MCP server 配置路径：默认当前目录下的 mcp.json，可用 AGENT_MCP_CONFIG 覆盖。"""
    return Path(os.environ.get("AGENT_MCP_CONFIG", "mcp.json")).expanduser()


__all__ = [
    "build_model_config",
    "load_env",
    "load_instructions",
    "make_system_prompt",
    "mcp_config_path",
    "summary_enabled",
]
