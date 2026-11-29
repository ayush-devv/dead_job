"""Brain drivers: ClaudeCodeDriver and FakeDriver wiring (ADR-0001, T4, T7).

* :class:`ClaudeCodeDriver`: one fresh headless ``claude -p`` per step, clean per-run
  config, engine MCP tools only, member token in the child environment only.
* :class:`MeteredDriver`: charges each step to the application's T7 budget through the
  policy layer and clamps the step's limits to what is left.
* :func:`create_driver`: picks ``fake`` (scripted, no model) or ``claude_code``.

Owned by the spine module (docs/build/BUILD_BRIEF.md section 4).
"""

from .claude_code import (
    TOKEN_INVALID,
    AsyncioProcessRunner,
    ClaudeCodeDriver,
    ClaudeCodeSettings,
    CliResult,
    ProcessResult,
    ProcessRunner,
    build_argv,
    extract_json_object,
    parse_cli_output,
)
from .factory import (
    DRIVER_ENV,
    LIVE_TOKEN_ENV,
    DriverKind,
    create_driver,
    driver_kind_from_env,
    live_driver_for_tests,
)
from .metered import MeteredDriver
from .prompt import UNTRUSTED_RULE, RenderedPrompt, neutralise, render_prompt

__all__ = [
    "DRIVER_ENV",
    "LIVE_TOKEN_ENV",
    "TOKEN_INVALID",
    "UNTRUSTED_RULE",
    "AsyncioProcessRunner",
    "ClaudeCodeDriver",
    "ClaudeCodeSettings",
    "CliResult",
    "DriverKind",
    "MeteredDriver",
    "ProcessResult",
    "ProcessRunner",
    "RenderedPrompt",
    "build_argv",
    "create_driver",
    "driver_kind_from_env",
    "extract_json_object",
    "live_driver_for_tests",
    "neutralise",
    "parse_cli_output",
    "render_prompt",
]
