"""``ClaudeCodeDriver``: one fresh headless ``claude -p`` per model step (ADR-0001,
ADR-0003, ADR-0007, T4, T5, T7, TM3, TM9, S3, SEC1).

Each step runs in a **clean, throw-away setup** for its member:

* a new run directory ``<runs_root>/<member>/<run>/`` holding the Claude Code config
  dir (also used as ``HOME``), an empty working directory and, for runs with tools, a
  ``0600`` MCP config file. Nothing is inherited from the machine, which is what keeps
  the baseline context small (T7) and members apart (TM9). It is deleted afterwards;
* only the skills the step names are copied in (``spec.skills``);
* ``--tools ""`` removes every built-in tool (no Bash, no file writes, no web fetch);
  ``--strict-mcp-config`` loads no MCP server except the engine's, and only when the
  step has tools; ``--allowedTools`` lists exactly the step's engine tools;
* ``--max-turns`` and the model come from the step (T5, T7); ``--output-format json``
  returns usage and cost for accounting (T4);
* the member's token comes from the vault and is passed **only in the child's
  environment**, never in argv, files or logs (SEC1, TM3). The child environment is
  built from an allowlist, so ``ANTHROPIC_API_KEY`` and other parent variables never
  leak in.

Flag spellings, JSON field names and environment variable names follow the Claude
Code docs read for ADR-0001 but are **settings**, because they are verified live only
(spike S2). The parser tolerates missing fields.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast, runtime_checkable

from jsonschema import Draft202012Validator
from jsonschema import validate as validate_json_schema
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr

from snoozehire.config.paths import playbooks_dir
from snoozehire.contracts.connectors import ConnectorHealth, SecretRef, SecretStore
from snoozehire.contracts.driver import (
    ModelTier,
    ProcessResult,
    ProcessRunner,
    StepKind,
    StepResult,
    StepSpec,
    StepStatus,
    Usage,
)
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.mcp.access import ToolAccess, ToolGrant
from snoozehire.mcp.server import MCP_SERVER_NAME

from .prompt import render_prompt

__all__ = [
    "CANCELLED",
    "TOKEN_INVALID",
    "AsyncioProcessRunner",
    "CancellableRunner",
    "ClaudeCodeDriver",
    "ClaudeCodeSettings",
    "CliResult",
    "ProcessResult",
    "ProcessRunner",
    "build_argv",
    "extract_json_object",
    "parse_cli_output",
]

_log = logging.getLogger(__name__)

TOKEN_INVALID = "token_invalid"  # noqa: S105 - an error label, not a secret
"""Prefix of :attr:`StepResult.error` when the member's Claude token is missing or
rejected; the spine parks the job and alerts the member (TM3, E6)."""

CANCELLED = "cancelled"
"""Prefix of :attr:`StepResult.error` when the kill switch killed the run (H7)."""

_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_AUTH_HINTS = (
    "invalid api key",
    "authentication",
    "oauth token",
    "not logged in",
    "please run /login",
    "unauthorized",
    "401",
)

_DEFAULT_PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)

_DEFAULT_DISALLOWED = (
    "Bash",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "Read",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "Task",
)


class ClaudeCodeSettings(BaseModel):
    """How the driver launches Claude Code. Values marked [S2] are verified live only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: tuple[str, ...] = ("claude",)
    """The CLI and any prefix arguments (tests use ``(sys.executable, fake.py)``)."""
    runs_root: Path
    """Per-run directories live under ``<runs_root>/<member>/``."""
    skills_root: Path | None = None
    """Folder of skills (``<name>/SKILL.md``); a step copies in only those it names."""
    data_dir: Path | None = None
    """The engine's data folder: a skill not in ``skills_root`` is looked up among the
    step member's accepted playbooks (:func:`~snoozehire.config.paths.playbooks_dir`,
    X6); None: shared skills only."""
    model_for_tier: dict[ModelTier, str] = Field(
        default_factory=lambda: {
            ModelTier.CHEAP: "haiku",
            ModelTier.STANDARD: "sonnet",
            ModelTier.STRONG: "opus",
        }
    )
    token_secret: str = "claude/token"  # noqa: S105 - a vault name, not a secret
    """Vault name of the member's ``claude setup-token`` (TM3)."""
    token_env: str = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 - a variable name
    """[S2] Environment variable the CLI reads the token from."""
    config_dir_env: str = "CLAUDE_CONFIG_DIR"
    """[S2] Environment variable that relocates the CLI's config directory."""
    tool_prefix: str = f"mcp__{MCP_SERVER_NAME}__"
    """[S2] How Claude Code names MCP tools in ``--allowedTools``."""
    use_json_schema_flag: bool = True
    """[S2] Pass ``--json-schema`` for structured output; otherwise the schema goes in
    the system prompt and the JSON is parsed out of the result text."""
    system_prompt_mode: Literal["append", "replace"] = "append"
    disallowed_tools: tuple[str, ...] = _DEFAULT_DISALLOWED
    """Belt and braces next to ``--tools ""`` (hooks and lists can be bypassed alone)."""
    passthrough_env: tuple[str, ...] = _DEFAULT_PASSTHROUGH
    extra_env: dict[str, str] = Field(
        default_factory=lambda: {
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # A browser tool may wait for the member to solve a check in the visible
            # window (handoff, up to browser.handoff_wait_seconds); 10 minutes per call.
            "MCP_TOOL_TIMEOUT": "600000",
        }
    )
    extra_args: tuple[str, ...] = ()
    keep_run_dirs: bool = False
    """Keep run directories for debugging (they may hold untrusted page text)."""


# --------------------------------------------------------------------------- process


class AsyncioProcessRunner:
    """Runs the CLI with :func:`asyncio.create_subprocess_exec` (no shell)."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> ProcessResult:
        """Run ``argv`` with the prompt on stdin; kill it on timeout."""
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env),
            cwd=str(cwd),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin.encode("utf-8")), timeout_s)
        except TimeoutError:
            proc.kill()
            out, err = await proc.communicate()
            return ProcessResult(proc.returncode, _decode(out), _decode(err), timed_out=True)
        except asyncio.CancelledError:
            # The kill switch (H7) or a shutdown: the child must not keep running.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            raise
        return ProcessResult(proc.returncode, _decode(out), _decode(err))


@runtime_checkable
class CancellableRunner(Protocol):
    """A process runner that can kill every run it started itself (a worker
    supervisor, H7); a local runner is stopped by cancelling its task instead."""

    async def cancel_all(self) -> int:
        """Kill every run; returns how many were killed."""
        ...


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- argv


def build_argv(
    spec: StepSpec,
    settings: ClaudeCodeSettings,
    *,
    system_prompt: str,
    model: str,
    mcp_config: Path | None,
) -> list[str]:
    """Build the ``claude -p`` command line. Never contains a secret (SEC1)."""
    argv = [
        *settings.command,
        "-p",
        "--output-format",
        "json",
        "--max-turns",
        str(spec.max_turns),
        "--model",
        model,
        "--tools",
        "",
        "--strict-mcp-config",
    ]
    if settings.disallowed_tools:
        argv += ["--disallowedTools", ",".join(settings.disallowed_tools)]
    if mcp_config is not None and spec.tools:
        allowed = ",".join(f"{settings.tool_prefix}{name}" for name in spec.tools)
        argv += ["--mcp-config", str(mcp_config), "--allowedTools", allowed]
    flag = (
        "--system-prompt" if settings.system_prompt_mode == "replace" else "--append-system-prompt"
    )
    argv += [flag, system_prompt]
    if spec.output_schema is not None and settings.use_json_schema_flag:
        argv += ["--json-schema", json.dumps(spec.output_schema, separators=(",", ":"))]
    argv += list(settings.extra_args)
    return argv


# --------------------------------------------------------------------------- output


@dataclass(frozen=True, slots=True)
class CliResult:
    """The fields of the CLI's JSON result the engine uses (all optional)."""

    subtype: str
    is_error: bool
    text: str
    usage: Usage
    session_id: str | None
    structured: dict[str, JsonValue] | None


def _int(value: object) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def _float(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _result_object(stdout: str) -> dict[str, object] | None:
    candidates: list[object] = []
    text = stdout.strip()
    if not text:
        return None
    try:
        candidates.append(json.loads(text))
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            try:
                candidates.append(json.loads(line))
                break
            except json.JSONDecodeError:
                continue
    for item in candidates:
        if isinstance(item, list):
            seq = cast("list[object]", item)
            for entry in reversed(seq):
                if (
                    isinstance(entry, dict)
                    and cast("dict[str, object]", entry).get("type") == "result"
                ):
                    return cast("dict[str, object]", entry)
        elif isinstance(item, dict):
            return cast("dict[str, object]", item)
    return None


def parse_cli_output(stdout: str) -> CliResult | None:
    """Parse ``--output-format json`` output; None when there is no result object."""
    obj = _result_object(stdout)
    if obj is None:
        return None
    raw_usage = obj.get("usage")
    usage_obj = cast("dict[str, object]", raw_usage) if isinstance(raw_usage, dict) else {}
    usage = Usage(
        input_tokens=_int(usage_obj.get("input_tokens")),
        output_tokens=_int(usage_obj.get("output_tokens")),
        cache_read_input_tokens=_int(usage_obj.get("cache_read_input_tokens")),
        cache_creation_input_tokens=_int(usage_obj.get("cache_creation_input_tokens")),
        turns=_int(obj.get("num_turns")),
        cost_usd=_float(obj.get("total_cost_usd", obj.get("cost_usd"))),
        duration_ms=_int(obj.get("duration_ms")),
    )
    structured = obj.get("structured_output")
    session = obj.get("session_id")
    result_text = obj.get("result")
    return CliResult(
        subtype=str(obj.get("subtype") or ""),
        is_error=bool(obj.get("is_error", False)),
        text=result_text if isinstance(result_text, str) else "",
        usage=usage,
        session_id=session if isinstance(session, str) else None,
        structured=cast("dict[str, JsonValue]", structured)
        if isinstance(structured, dict)
        else None,
    )


_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


def extract_json_object(text: str) -> dict[str, JsonValue] | None:
    """Find the JSON object a model put in its final text: the whole text, the last
    fenced block, or the last decodable ``{...}`` span."""
    stripped = text.strip()
    candidates = [stripped, *reversed(_FENCE.findall(text))]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return cast("dict[str, JsonValue]", value)
    decoder = json.JSONDecoder()
    found: dict[str, JsonValue] | None = None
    pos = text.find("{")
    while pos >= 0:
        try:
            value, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(value, dict):
            found = cast("dict[str, JsonValue]", value)
        pos = text.find("{", end)
    return found


def _schema_problem(schema: dict[str, JsonValue], output: dict[str, JsonValue]) -> str | None:
    try:
        validate_json_schema(output, schema, cls=Draft202012Validator)
    except SchemaValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path) or "<root>"
        return f"output does not match schema at {where}: {exc.message}"
    return None


def _scrub(text: str, secret: SecretStr | None) -> str:
    out = text[-2000:]
    if secret is not None:
        value = secret.get_secret_value()
        if value:
            out = out.replace(value, "[redacted]")
    return out


def _looks_like_auth_failure(text: str) -> bool:
    lowered = text.lower()
    return any(hint in lowered for hint in _AUTH_HINTS)


# --------------------------------------------------------------------------- driver


class ClaudeCodeDriver:
    """A :class:`~snoozehire.contracts.driver.BrainDriver` running ``claude -p``."""

    def __init__(
        self,
        settings: ClaudeCodeSettings,
        secrets: SecretStore,
        *,
        tool_access: ToolAccess | None = None,
        runner: ProcessRunner | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = secrets
        self._tool_access = tool_access
        self._runner: ProcessRunner = runner or AsyncioProcessRunner()
        self._active: dict[str, set[asyncio.Task[ProcessResult]]] = {}

    async def cancel(self, member_id: str | None = None) -> int:
        """Kill the running ``claude`` processes of one member (every member when None):
        the kill switch (H7). Each killed step returns a ``cancelled`` error result.

        A runner that can kill its own runs (a member's worker supervisor) is always
        asked to, even when this process holds no task for the member: a run started
        before an engine restart keeps running in the worker, with its tokens revoked,
        until the supervisor kills it. Returns the larger of the local and remote
        counts (the same run is usually counted on both sides)."""
        members = list(self._active) if member_id is None else [member_id]
        tasks = [t for m in members for t in self._active.get(m, ()) if not t.done()]
        for task in tasks:
            task.cancel()
        remote = 0
        if isinstance(self._runner, CancellableRunner):
            try:  # a worker supervisor kills the remote process itself
                remote = await self._runner.cancel_all()
            except Exception:
                _log.exception("could not cancel the worker's runs")
        return max(len(tasks), remote)

    async def _launch(
        self,
        member_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> ProcessResult | None:
        """Run the process as a task :meth:`cancel` can kill; None when it was killed."""
        task = asyncio.ensure_future(
            self._runner.run(argv, env=env, cwd=cwd, stdin=stdin, timeout_s=timeout_s)
        )
        active = self._active.setdefault(member_id, set())
        active.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # the caller itself is being cancelled: let it unwind
            return None
        finally:
            active.discard(task)
            if not active:
                self._active.pop(member_id, None)

    @property
    def name(self) -> str:
        """Driver name for run reports."""
        return "claude_code"

    async def run(self, spec: StepSpec) -> StepResult:
        """Run ``spec`` in a fresh, clean Claude Code process."""
        result = await self._run(spec)
        return result.model_copy(update={"kind": spec.kind, "name": spec.name})

    async def check(self, member_id: str) -> ConnectorHealth:
        """Token health check for ``doctor`` (ON7, TM3): one tiny tool-less step."""
        spec = StepSpec(
            kind=StepKind.GENERIC,
            name="doctor.token_check",
            member_id=member_id,
            instructions="Reply with the single word OK.",
            model_tier=ModelTier.CHEAP,
            max_turns=1,
            timeout_s=120,
        )
        result = await self.run(spec)
        ok = result.succeeded
        detail = "token accepted" if ok else (result.error or result.status.value)
        return ConnectorHealth(name="claude_code", ok=ok, detail=detail)

    async def _token(self, member_id: str) -> SecretStr | None:
        try:
            return await self._secrets.get(
                SecretRef(member_id=member_id, name=self._settings.token_secret)
            )
        except SecretUnavailable:
            return None

    def _env(self, home: Path, config: Path, token: SecretStr) -> dict[str, str]:
        env = {k: os.environ[k] for k in self._settings.passthrough_env if k in os.environ}
        env.update(self._settings.extra_env)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env[self._settings.config_dir_env] = str(config)
        env[self._settings.token_env] = token.get_secret_value()
        return env

    def _install_skills(self, names: list[str], config: Path, member_id: str) -> str | None:
        if not names:
            return None
        root = self._settings.skills_root
        data_dir = self._settings.data_dir
        if root is None and data_dir is None:
            return "this step needs skills but no skills_root is configured"
        roots = [r for r in (root,) if r is not None]
        if data_dir is not None:
            roots.append(playbooks_dir(data_dir, member_id))  # accepted by the member (X6)
        target = config / "skills"
        for name in dict.fromkeys(names):
            if not _SKILL_NAME.fullmatch(name):
                return f"unknown skill {name!r}"
            source = next((r / name for r in roots if (r / name / "SKILL.md").is_file()), None)
            if source is None:
                return f"unknown skill {name!r}"
            shutil.copytree(source, target / name)
        return None

    def _write_mcp_config(self, run_dir: Path, grant: ToolGrant) -> Path:
        path = run_dir / "mcp.json"
        payload = {
            "mcpServers": {
                MCP_SERVER_NAME: {
                    "type": "http",
                    "url": grant.url,
                    "headers": {"Authorization": f"Bearer {grant.token.get_secret_value()}"},
                }
            }
        }
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return path

    async def _run(self, spec: StepSpec) -> StepResult:
        none = Usage()
        token = await self._token(spec.member_id)
        if token is None:
            return StepResult.failed(
                StepStatus.ERROR,
                f"{TOKEN_INVALID}: no Claude token stored for this member",
                usage=none,
            )
        access = self._tool_access
        if spec.tools and access is None:
            return StepResult.failed(
                StepStatus.ERROR,
                "this step needs engine tools but no tool access is configured",
                usage=none,
            )
        model = self._settings.model_for_tier.get(spec.model_tier)
        if model is None:
            return StepResult.failed(
                StepStatus.ERROR, f"no model for tier {spec.model_tier.value}", usage=none
            )

        run_dir = self._settings.runs_root / spec.member_id / uuid.uuid4().hex
        home, config, work = run_dir / "home", run_dir / "home" / ".claude", run_dir / "work"
        grant: ToolGrant | None = None
        try:
            for folder in (config, work):
                folder.mkdir(parents=True, exist_ok=False)
            problem = self._install_skills(spec.skills, config, spec.member_id)
            if problem is not None:
                return StepResult.failed(StepStatus.ERROR, problem, usage=none)
            mcp_path: Path | None = None
            if spec.tools and access is not None:
                try:
                    grant = access.grant(spec)
                except ValueError as exc:
                    return StepResult.failed(StepStatus.ERROR, str(exc), usage=none)
                mcp_path = self._write_mcp_config(run_dir, grant)
            schema_in_prompt = (
                spec.output_schema is not None and not self._settings.use_json_schema_flag
            )
            prompt = render_prompt(spec, schema_in_prompt=schema_in_prompt)
            argv = build_argv(
                spec, self._settings, system_prompt=prompt.system, model=model, mcp_config=mcp_path
            )
            process = await self._launch(
                spec.member_id,
                argv,
                env=self._env(home, config, token),
                cwd=work,
                stdin=prompt.user,
                timeout_s=spec.timeout_s,
            )
            # A worker supervisor reports a run it killed itself (``RemoteRunResult``):
            # the kill switch engaged in this or another engine process (H7).
            if process is None or getattr(process, "cancelled", False) is True:
                return StepResult.failed(
                    StepStatus.ERROR,
                    f"{CANCELLED}: the kill switch stopped this run (H7)",
                    usage=none,
                )
        finally:
            if grant is not None and access is not None:
                access.release(grant)
            if not self._settings.keep_run_dirs:
                shutil.rmtree(run_dir, ignore_errors=True)
        return self._interpret(spec, process, token)

    def _interpret(self, spec: StepSpec, process: ProcessResult, token: SecretStr) -> StepResult:
        if process.timed_out:
            return StepResult.failed(
                StepStatus.TIMEOUT, f"step exceeded {spec.timeout_s:g}s", usage=Usage()
            )
        parsed = parse_cli_output(process.stdout)
        if parsed is None:
            detail = _scrub(process.stderr or process.stdout, token) or "no output"
            status = TOKEN_INVALID if _looks_like_auth_failure(detail) else "cli_failed"
            return StepResult.failed(
                StepStatus.ERROR, f"{status}: exit {process.returncode}: {detail}", usage=Usage()
            )
        usage = parsed.usage
        base = StepResult(
            status=StepStatus.OK, text=parsed.text, usage=usage, session_id=parsed.session_id
        )
        if parsed.subtype == "error_max_turns" or usage.turns > spec.max_turns:
            return base.model_copy(
                update={
                    "status": StepStatus.MAX_TURNS,
                    "error": f"stopped at max_turns={spec.max_turns}",
                }
            )
        if parsed.is_error or (parsed.subtype not in {"", "success"}):
            detail = _scrub(parsed.text or parsed.subtype, token)
            prefix = (
                TOKEN_INVALID if _looks_like_auth_failure(detail) else parsed.subtype or "error"
            )
            return base.model_copy(
                update={"status": StepStatus.ERROR, "error": f"{prefix}: {detail}"}
            )
        if spec.max_output_tokens is not None and usage.output_tokens > spec.max_output_tokens:
            return base.model_copy(
                update={
                    "status": StepStatus.BUDGET_EXCEEDED,
                    "error": f"output tokens {usage.output_tokens} > {spec.max_output_tokens}",
                }
            )
        if spec.max_input_tokens is not None and usage.total_input_tokens > spec.max_input_tokens:
            return base.model_copy(
                update={
                    "status": StepStatus.BUDGET_EXCEEDED,
                    "error": f"input tokens {usage.total_input_tokens} > {spec.max_input_tokens}",
                }
            )
        if spec.output_schema is None:
            return base.model_copy(update={"output": parsed.structured})
        output = parsed.structured or extract_json_object(parsed.text)
        if output is None:
            return base.model_copy(
                update={
                    "status": StepStatus.INVALID_OUTPUT,
                    "error": "the step returned no JSON object",
                }
            )
        problem = _schema_problem(spec.output_schema, output)
        if problem is not None:
            return base.model_copy(
                update={"status": StepStatus.INVALID_OUTPUT, "error": problem, "output": output}
            )
        return base.model_copy(update={"output": output})
