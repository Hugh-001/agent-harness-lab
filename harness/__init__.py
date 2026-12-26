"""agent harness 核心：协议、模型、工具、上下文、循环、trace。"""

from .agent import DEFAULT_SYSTEM_PROMPT, Agent
from .context import Context, ContextStats, estimate_tokens
from .model import ModelClient, ModelConfig, ModelError
from .protocol import (
    ErrorEvent,
    Event,
    Message,
    ModelDone,
    ModelResponse,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolResult,
    ToolResultEvent,
    ToolSpec,
    TurnEnd,
    TurnStart,
)
from .tools import ToolRegistry, build_spec, register_builtin
from .trace import ReplayModel, Trace, TracedAgent, TracedModel, new_trace_path
from .session import SessionError, load_session, new_session_path, save_session

__all__ = [
    "Agent",
    "DEFAULT_SYSTEM_PROMPT",
    "Context",
    "ContextStats",
    "ErrorEvent",
    "Event",
    "Message",
    "ModelClient",
    "ModelConfig",
    "ModelDone",
    "ModelError",
    "ModelResponse",
    "ReplayModel",
    "SessionError",
    "TextDelta",
    "ToolCall",
    "ToolCallEvent",
    "ToolRegistry",
    "ToolResult",
    "ToolResultEvent",
    "ToolSpec",
    "Trace",
    "TracedAgent",
    "TracedModel",
    "TurnEnd",
    "TurnStart",
    "build_spec",
    "estimate_tokens",
    "load_session",
    "new_session_path",
    "new_trace_path",
    "register_builtin",
    "save_session",
]
