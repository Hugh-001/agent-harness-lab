"""agent harness 核心：协议、模型、工具、上下文、循环、trace。"""

from .agent import DEFAULT_SYSTEM_PROMPT, Agent
from .approval import SAFE_TOOLS, ApprovalGate, ApprovalRequest, is_dangerous
from .config import build_model_config, load_env, make_system_prompt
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
    "ApprovalGate",
    "ApprovalRequest",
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
    "SAFE_TOOLS",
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
    "build_model_config",
    "build_spec",
    "estimate_tokens",
    "is_dangerous",
    "load_env",
    "load_session",
    "make_system_prompt",
    "new_session_path",
    "new_trace_path",
    "register_builtin",
    "save_session",
]
