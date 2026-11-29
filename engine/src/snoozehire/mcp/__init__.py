"""Engine MCP tool server with per-job tokens and the tool registry (S3, TM9, ADR-0003).

* :class:`JobTokenService`: per-job bearer tokens (member, opportunity, tools, expiry).
* :class:`HandlerRegistry`: modules register handlers; calls are authorised, validated
  against the tool's input model and audited.
* :class:`EngineToolServer`: MCP over local streamable HTTP with a bearer gate.
* :class:`ActiveRuns`: lets handlers reach the calling run's job and gated session.

Owned by the spine module (docs/build/BUILD_BRIEF.md section 4).
"""

from .access import EngineToolAccess, StagedRun, ToolAccess, ToolGrant
from .handlers import GetJobHandler, ParkJobHandler, register_spine_tools
from .registry import HandlerRegistry, ToolInputInvalid, ToolNotRegistered
from .runs import ActiveRun, ActiveRuns, RunRecord
from .server import DEFAULT_MCP_PATH, MCP_SERVER_NAME, EngineToolServer, bearer_from_headers
from .tokens import DEFAULT_TOKEN_TTL, MAX_TOKEN_TTL, IssuedToken, JobTokenService

__all__ = [
    "DEFAULT_MCP_PATH",
    "DEFAULT_TOKEN_TTL",
    "MAX_TOKEN_TTL",
    "MCP_SERVER_NAME",
    "ActiveRun",
    "ActiveRuns",
    "EngineToolAccess",
    "EngineToolServer",
    "GetJobHandler",
    "HandlerRegistry",
    "IssuedToken",
    "JobTokenService",
    "ParkJobHandler",
    "RunRecord",
    "StagedRun",
    "ToolAccess",
    "ToolGrant",
    "ToolInputInvalid",
    "ToolNotRegistered",
    "bearer_from_headers",
    "register_spine_tools",
]
