"""The worker's run supervisor: runs ``claude -p`` for the engine (ADR-0001, ADR-0007,
ADR-0011, TM3, TM9, SEC1, S3, H7).

This module uses **only the standard library**: the worker image copies this one file
and runs it with the system Python, without installing the engine package.

* It listens on the worker's address on its member network only; the engine is the
  only other container there. Every request but ``/healthz`` needs the member's
  supervisor token (``Authorization: Bearer``), compared in constant time.
* ``POST /v1/runs`` runs one fresh Claude Code process. The supervisor never runs an
  arbitrary command: ``argv[0]`` must be ``claude`` and is replaced by the pinned
  binary, only an allowlist of flags is accepted, permission bypass is refused, the
  run must be tool-less except for the engine's MCP tools (``--tools ""``,
  ``--strict-mcp-config``, and an ``--mcp-config`` naming only ``http`` servers, never
  a ``stdio`` command), and the working directory and every path variable must lie
  inside this member's runs directory (shared with the engine at the same path).
* The member's Claude token arrives in the request's ``env`` for that one run. It goes
  only into the child's environment: it is never written to disk or logged, and it is
  redacted from the output returned to the engine (SEC1).
* ``POST /v1/runs/cancel-all`` kills every running process (kill switch, H7) and
  ``POST /v1/runs/<id>/cancel`` kills one. A run past its timeout is killed.

Run it with ``python3 supervisor.py``; configuration comes from ``SNOOZEHIRE_*``
environment variables (see :func:`config_from_env`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import signal
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

__all__ = [
    "HttpError",
    "RunRequest",
    "Supervisor",
    "SupervisorConfig",
    "ValidatedRun",
    "config_from_env",
    "main",
    "parse_run_request",
    "serve",
    "validate_run",
]

LOG = logging.getLogger("snoozehire.supervisor")

DEFAULT_PORT = 7070
TOOL_PREFIX = "mcp__snoozehire__"
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MODEL = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,100}$")
_ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 - a variable name, not a secret
"""[S2] The variable the Claude Code CLI reads a ``setup-token`` from."""

_PATH_ENV = frozenset({"HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR"})
"""Must point inside the runs directory (the driver sets ``USERPROFILE`` for Windows)."""
_TMP_ENV = frozenset({"TMPDIR", "TMP", "TEMP"})
"""Kept only when they point inside the runs directory; otherwise dropped."""
_PLAIN_ENV = frozenset(
    {
        "LANG",
        "LC_ALL",
        "TZ",
        "DISABLE_AUTOUPDATER",
        "DISABLE_TELEMETRY",
        "DISABLE_ERROR_REPORTING",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "MCP_TOOL_TIMEOUT",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
_IGNORED_ENV = frozenset({"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR"})
"""Variables the engine's driver may send that the supervisor sets itself."""

_BOOL_FLAGS = frozenset({"-p", "--print", "--strict-mcp-config", "--verbose"})
_VALUE_FLAGS = frozenset(
    {
        "--output-format",
        "--max-turns",
        "--model",
        "--tools",
        "--disallowedTools",
        "--allowedTools",
        "--mcp-config",
        "--append-system-prompt",
        "--system-prompt",
        "--json-schema",
        "--permission-mode",
    }
)
_PERMISSION_MODES = frozenset({"default", "dontAsk", "plan"})


class HttpError(Exception):
    """An error answered with an HTTP status and a short, secret-free message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True, slots=True)
class SupervisorConfig:
    """How the supervisor runs. ``token`` is the member's supervisor token."""

    member_id: str
    token: str = field(repr=False)
    runs_dir: Path
    claude_command: tuple[str, ...] = ("/usr/local/bin/claude",)
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    max_runs: int = 2
    max_body_bytes: int = 8 << 20
    max_output_bytes: int = 16 << 20
    max_stderr_bytes: int = 64 << 10
    max_timeout_s: float = 3600.0
    child_path: str = "/usr/local/bin:/usr/bin:/bin"
    extra_env_keys: frozenset[str] = frozenset()
    base_env: Mapping[str, str] = field(default_factory=dict[str, str])
    """Set by the supervisor itself for every child (e.g. ``SYSTEMROOT`` on Windows)."""


@dataclass(frozen=True, slots=True)
class RunRequest:
    """A parsed ``POST /v1/runs`` body (the engine driver's process-runner call)."""

    run_id: str
    argv: tuple[str, ...]
    env: dict[str, str] = field(repr=False)
    cwd: str
    stdin: str = field(repr=False)
    timeout_s: float


@dataclass(frozen=True, slots=True)
class ValidatedRun:
    """A run that passed every check, ready to execute."""

    run_id: str
    argv: tuple[str, ...]
    env: dict[str, str] = field(repr=False)
    cwd: Path
    stdin: str = field(repr=False)
    timeout_s: float
    secrets: tuple[str, ...] = field(default=(), repr=False)


# --------------------------------------------------------------------------- validation


def _str_list(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise HttpError(400, f"{name} must be a list of strings")
    items = cast("list[object]", value)
    if not all(isinstance(v, str) for v in items):
        raise HttpError(400, f"{name} must be a list of strings")
    return tuple(cast("list[str]", items))


def parse_run_request(body: bytes) -> RunRequest:
    """Parse and type-check a run request body (no policy checks yet)."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HttpError(400, "the body must be a JSON object") from None
    if not isinstance(data, dict):
        raise HttpError(400, "the body must be a JSON object")
    obj = cast("dict[str, object]", data)
    known = {"run_id", "argv", "env", "cwd", "stdin", "timeout_s"}
    extra = sorted(set(obj) - known)
    if extra:
        raise HttpError(400, f"unknown fields: {', '.join(extra)}")
    run_id, cwd, stdin = obj.get("run_id"), obj.get("cwd"), obj.get("stdin", "")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise HttpError(400, "run_id must be a short identifier")
    if not isinstance(cwd, str) or not cwd:
        raise HttpError(400, "cwd must be a path")
    if not isinstance(stdin, str):
        raise HttpError(400, "stdin must be a string")
    raw_env = obj.get("env", {})
    if not isinstance(raw_env, dict):
        raise HttpError(400, "env must be an object of strings")
    env_items = cast("dict[object, object]", raw_env)
    env: dict[str, str] = {}
    for key, value in env_items.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise HttpError(400, "env must be an object of strings")
        env[key] = value
    timeout = obj.get("timeout_s", 600)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise HttpError(400, "timeout_s must be a number")
    return RunRequest(
        run_id=run_id,
        argv=_str_list(obj.get("argv"), "argv"),
        env=env,
        cwd=cwd,
        stdin=stdin,
        timeout_s=float(timeout),
    )


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _split_flags(args: Sequence[str]) -> list[tuple[str, str | None]]:
    flags: list[tuple[str, str | None]] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-"):
            raise HttpError(400, "positional arguments are not accepted (send the prompt on stdin)")
        name, eq, inline = arg.partition("=")
        if name in _BOOL_FLAGS and not eq:
            flags.append((name, None))
            i += 1
        elif name in _VALUE_FLAGS:
            if eq:
                flags.append((name, inline))
                i += 1
            else:
                if i + 1 >= len(args):
                    raise HttpError(400, f"{name} needs a value")
                flags.append((name, args[i + 1]))
                i += 2
        else:
            raise HttpError(400, f"flag {name} is not allowed")
    return flags


def _check_flag(name: str, value: str | None, runs_dir: Path) -> None:
    if name == "--output-format" and value != "json":
        raise HttpError(400, "--output-format must be json")
    if name == "--tools" and value != "":
        raise HttpError(400, 'runs get no built-in tools: --tools must be ""')
    if name == "--max-turns" and not (value or "").isdigit():
        raise HttpError(400, "--max-turns must be a whole number")
    if name == "--max-turns" and not 1 <= int(value or "0") <= 400:
        raise HttpError(400, "--max-turns must be between 1 and 400")
    if name == "--model" and not _MODEL.fullmatch(value or ""):
        raise HttpError(400, "--model is not a model name")
    if name == "--permission-mode" and value not in _PERMISSION_MODES:
        raise HttpError(400, "that permission mode is not allowed")
    if name == "--allowedTools":
        tools = [t.strip() for t in (value or "").split(",") if t.strip()]
        if not tools or not all(t.startswith(TOOL_PREFIX) for t in tools):
            raise HttpError(400, "--allowedTools may only list engine tools")
    if name == "--mcp-config":
        path = Path(value or "")
        if not path.is_absolute() or not _inside(path, runs_dir) or not path.is_file():
            raise HttpError(400, "--mcp-config must be a file inside the member's runs dir")
        _check_mcp_config(path)


def _check_mcp_config(path: Path) -> None:
    """Only remote (``http``) MCP servers: a ``stdio`` entry would be a command to run."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise HttpError(400, "--mcp-config is not a JSON file") from None
    servers = cast("dict[str, object]", data).get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict) or not servers:
        raise HttpError(400, "--mcp-config must list mcpServers")
    for entry in cast("dict[str, object]", servers).values():
        server = cast("dict[str, object]", entry) if isinstance(entry, dict) else {}
        url = server.get("url")
        if server.get("type") != "http" or not isinstance(url, str) or "command" in server:
            raise HttpError(400, "--mcp-config may only name http MCP servers")
        if not url.startswith(("http://", "https://")):
            raise HttpError(400, "--mcp-config server URLs must be http(s)")


def _check_argv(argv: Sequence[str], runs_dir: Path) -> list[str]:
    if not argv or Path(argv[0]).name != "claude":
        raise HttpError(400, "argv[0] must be claude")
    flags = _split_flags(argv[1:])
    names = [n for n, _ in flags]
    if "-p" not in names and "--print" not in names:
        raise HttpError(400, "runs must be headless (-p)")
    for required in ("--output-format", "--strict-mcp-config", "--tools", "--max-turns"):
        if required not in names:
            raise HttpError(400, f"{required} is required")
    for name, value in flags:
        _check_flag(name, value, runs_dir)
    return list(argv[1:])


def _check_env(
    env: Mapping[str, str], config: SupervisorConfig
) -> tuple[dict[str, str], tuple[str, ...]]:
    allowed = _PATH_ENV | _PLAIN_ENV | {TOKEN_ENV} | config.extra_env_keys
    out: dict[str, str] = {"PATH": config.child_path, "LANG": "C.UTF-8", **config.base_env}
    secrets: list[str] = []
    for key, value in env.items():
        if key in _IGNORED_ENV:
            continue
        if key in _TMP_ENV:
            if _inside(Path(value), config.runs_dir):
                out[key] = value
            continue
        if not _ENV_KEY.fullmatch(key) or key not in allowed:
            raise HttpError(400, f"environment variable {key} is not allowed")
        if "\x00" in value:
            raise HttpError(400, f"environment variable {key} has a NUL byte")
        if key in _PATH_ENV and not _inside(Path(value), config.runs_dir):
            raise HttpError(400, f"{key} must point inside the member's runs directory")
        if key == TOKEN_ENV and value:
            secrets.append(value)
        out[key] = value
    if "HOME" not in out:
        raise HttpError(400, "HOME is required (the run's clean config directory)")
    return out, tuple(secrets)


def validate_run(request: RunRequest, config: SupervisorConfig) -> ValidatedRun:
    """Apply every policy check to ``request`` (see the module docstring)."""
    cwd = Path(request.cwd)
    if not cwd.is_absolute() or not _inside(cwd, config.runs_dir) or not cwd.is_dir():
        raise HttpError(400, "cwd must be an existing directory inside the member's runs dir")
    if cwd.resolve() == config.runs_dir.resolve():
        raise HttpError(400, "cwd must be a run directory, not the runs root")
    if not 1.0 <= request.timeout_s <= config.max_timeout_s:
        raise HttpError(400, f"timeout_s must be between 1 and {config.max_timeout_s:g}")
    args = _check_argv(request.argv, config.runs_dir)
    env, secrets = _check_env(request.env, config)
    return ValidatedRun(
        run_id=request.run_id,
        argv=(*config.claude_command, *args),
        env=env,
        cwd=cwd.resolve(),
        stdin=request.stdin,
        timeout_s=request.timeout_s,
        secrets=secrets,
    )


def _redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _tail(data: bytes, limit: int) -> str:
    return data[-limit:].decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- http


@dataclass(frozen=True, slots=True)
class _Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


async def _read_request(reader: asyncio.StreamReader, max_body: int) -> _Request:
    try:
        line = await reader.readuntil(b"\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise HttpError(400, "bad request line") from None
    parts = line.decode("latin-1").strip().split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise HttpError(400, "bad request line")
    method, path = parts[0].upper(), parts[1]
    headers: dict[str, str] = {}
    for _ in range(100):
        try:
            raw = await reader.readuntil(b"\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise HttpError(400, "bad headers") from None
        if raw == b"\r\n":
            break
        name, sep, value = raw.decode("latin-1").partition(":")
        if not sep:
            raise HttpError(400, "bad header")
        headers[name.strip().lower()] = value.strip()
    else:
        raise HttpError(431, "too many headers")
    length_text = headers.get("content-length", "0")
    if not length_text.isdigit():
        raise HttpError(400, "bad content-length")
    length = int(length_text)
    if length > max_body:
        raise HttpError(413, "request body too large")
    try:
        body = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError:
        raise HttpError(400, "truncated body") from None
    return _Request(method, path, headers, body)


_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
}


async def _respond(
    writer: asyncio.StreamWriter, status: int, payload: Mapping[str, object]
) -> None:
    body = json.dumps(payload).encode("utf-8")
    head = (
        f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("latin-1")
    writer.write(head + body)
    with contextlib.suppress(ConnectionError):
        await writer.drain()
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()


# --------------------------------------------------------------------------- server


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
            return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


class Supervisor:
    """The HTTP supervisor for one member's worker."""

    def __init__(self, config: SupervisorConfig) -> None:
        self._config = config
        self._server: asyncio.Server | None = None
        self._running: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()

    @property
    def running(self) -> int:
        """How many runs are executing now."""
        return len(self._running)

    @property
    def address(self) -> tuple[str, int]:
        """The bound host and port (after :meth:`start`)."""
        if self._server is None or not self._server.sockets:
            msg = "the supervisor is not started"
            raise RuntimeError(msg)
        sockname = cast("tuple[str, int]", self._server.sockets[0].getsockname()[:2])
        return sockname[0], int(sockname[1])

    async def start(self) -> tuple[str, int]:
        """Bind and start serving; returns the bound address."""
        self._server = await asyncio.start_server(
            self._handle, self._config.host, self._config.port, limit=1 << 16
        )
        LOG.info("supervisor for %s listening on %s:%s", self._config.member_id, *self.address)
        return self.address

    async def close(self) -> None:
        """Kill every run and stop serving."""
        self.cancel_all()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def cancel_all(self) -> int:
        """Kill every running process (H7); returns how many were killed."""
        count = 0
        for run_id, proc in list(self._running.items()):
            self._cancelled.add(run_id)
            _kill(proc)
            count += 1
        return count

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await _read_request(reader, self._config.max_body_bytes)
            status, payload = await self._route(request)
        except HttpError as exc:
            status, payload = exc.status, {"error": exc.message}
        except Exception:
            LOG.exception("internal error")
            status, payload = 500, {"error": "internal error"}
        await _respond(writer, status, payload)

    def _authorize(self, request: _Request) -> None:
        header = request.headers.get("authorization", "")
        scheme, _, given = header.partition(" ")
        if scheme.lower() != "bearer" or not given:
            raise HttpError(401, "missing bearer token")
        if not hmac.compare_digest(given.encode("utf-8"), self._config.token.encode("utf-8")):
            raise HttpError(401, "invalid token")

    async def _route(self, request: _Request) -> tuple[int, Mapping[str, object]]:
        path = request.path.split("?", 1)[0]
        if path == "/healthz":
            if request.method != "GET":
                raise HttpError(405, "use GET")
            return 200, {"ok": True, "member_id": self._config.member_id, "running": self.running}
        if not path.startswith("/v1/"):
            raise HttpError(404, "not found")
        self._authorize(request)
        if request.method != "POST":
            raise HttpError(405, "use POST")
        if path == "/v1/runs":
            return 200, await self._run(request.body)
        if path == "/v1/runs/cancel-all":
            return 200, {"cancelled": self.cancel_all()}
        match = re.fullmatch(r"/v1/runs/([A-Za-z0-9][A-Za-z0-9._-]{0,127})/cancel", path)
        if match:
            proc = self._running.get(match.group(1))
            if proc is not None:
                self._cancelled.add(match.group(1))
                _kill(proc)
            return 200, {"cancelled": proc is not None}
        raise HttpError(404, "not found")

    async def _run(self, body: bytes) -> Mapping[str, object]:
        run = validate_run(parse_run_request(body), self._config)
        if run.run_id in self._running:
            raise HttpError(409, "a run with this id is already running")
        if self.running >= self._config.max_runs:
            raise HttpError(429, "this worker is busy")
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *run.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(run.cwd),
                env=run.env,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            raise HttpError(500, f"cannot start claude: {exc.strerror}") from None
        self._running[run.run_id] = proc
        timed_out = False
        try:
            try:
                out, err = await asyncio.wait_for(
                    proc.communicate(run.stdin.encode("utf-8")), run.timeout_s
                )
            except TimeoutError:
                timed_out = True
                _kill(proc)
                out, err = await proc.communicate()
        finally:
            self._running.pop(run.run_id, None)
        cancelled = run.run_id in self._cancelled
        self._cancelled.discard(run.run_id)
        duration_ms = int((time.monotonic() - started) * 1000)
        LOG.info(
            "run %s ended: returncode=%s timed_out=%s cancelled=%s duration_ms=%d",
            run.run_id,
            proc.returncode,
            timed_out,
            cancelled,
            duration_ms,
        )
        return {
            "run_id": run.run_id,
            "returncode": proc.returncode,
            "stdout": _redact(_tail(out, self._config.max_output_bytes), run.secrets),
            "stderr": _redact(_tail(err, self._config.max_stderr_bytes), run.secrets),
            "timed_out": timed_out,
            "cancelled": cancelled,
            "duration_ms": duration_ms,
        }


# --------------------------------------------------------------------------- entry point


def _read_token(path: Path) -> str:
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        msg = f"the supervisor token in {path} is missing or too short"
        raise SystemExit(msg)
    return token


def config_from_env(environ: Mapping[str, str] | None = None) -> SupervisorConfig:
    """Build the config from ``SNOOZEHIRE_*`` variables (set by compose)."""
    env = os.environ if environ is None else environ
    try:
        member = env["SNOOZEHIRE_MEMBER_ID"]
        token_file = Path(env["SNOOZEHIRE_SUPERVISOR_TOKEN_FILE"])
        runs_dir = Path(env["SNOOZEHIRE_RUNS_DIR"])
    except KeyError as exc:
        msg = f"missing environment variable {exc.args[0]}"
        raise SystemExit(msg) from None
    claude = env.get("SNOOZEHIRE_CLAUDE_BIN", "/usr/local/bin/claude")
    extra = frozenset(
        k.strip() for k in env.get("SNOOZEHIRE_SUPERVISOR_EXTRA_ENV", "").split(",") if k.strip()
    )
    return SupervisorConfig(
        member_id=member,
        token=_read_token(token_file),
        runs_dir=runs_dir,
        claude_command=(claude,),
        host=env.get("SNOOZEHIRE_BIND_IP", "127.0.0.1"),
        port=int(env.get("SNOOZEHIRE_SUPERVISOR_PORT", str(DEFAULT_PORT))),
        max_runs=int(env.get("SNOOZEHIRE_SUPERVISOR_MAX_RUNS", "2")),
        extra_env_keys=extra,
    )


async def serve(config: SupervisorConfig) -> None:
    """Serve until SIGTERM or SIGINT, then kill every run."""
    supervisor = Supervisor(config)
    await supervisor.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await supervisor.close()


def main() -> None:
    """Entry point: ``python3 supervisor.py``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve(config_from_env()))


if __name__ == "__main__":
    main()
