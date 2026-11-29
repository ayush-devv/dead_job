"""A stand-in for the ``claude`` CLI, run as ``python fake_claude.py <scenario> ...``.

It never calls a model. It reads the prompt from stdin and prints a Claude Code style
``--output-format json`` result. Scenarios:

* ``echo``: report what it was started with (argv, environment names, cwd, prompt).
* ``mcp``: read ``--mcp-config``, call the engine's ``get_job`` tool over loopback HTTP
  with the bearer token, and return the tool output as structured output.
* ``sleep``: hang, so the driver's timeout kills it.
* ``garbage``: print non-JSON on stdout and fail.
* ``auth``: fail the way an invalid token does.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from typing import Any


def _result(structured: dict[str, Any] | None, *, text: str = "", **extra: Any) -> None:
    payload: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "session_id": "fake-session",
        "num_turns": 1,
        "total_cost_usd": 0.0,
        "duration_ms": 5,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    if structured is not None:
        payload["structured_output"] = structured
    payload.update(extra)
    print(json.dumps(payload))


def _arg(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def _call_tool(config_path: str, name: str) -> dict[str, Any]:
    with open(config_path, encoding="utf-8") as fh:
        server = json.load(fh)["mcpServers"]["snoozehire"]
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {}},
        }
    ).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - loopback URL from the engine's config
        server["url"],
        data=body,
        headers={
            **server["headers"],
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        reply: dict[str, Any] = json.loads(response.read().decode("utf-8"))
    return reply


def main() -> int:
    scenario = sys.argv[1]
    argv = sys.argv[2:]
    prompt = sys.stdin.read()
    if scenario == "echo":
        _result(
            {
                "argv": argv,
                "env_names": sorted(os.environ),
                "cwd": os.getcwd(),
                "home": os.environ.get("HOME", ""),
                "prompt": prompt,
            }
        )
        return 0
    if scenario == "mcp":
        config = _arg(argv, "--mcp-config")
        if config is None:
            print("no --mcp-config", file=sys.stderr)
            return 2
        reply = _call_tool(config, "get_job")
        _result({"tool_reply": reply["result"]["structuredContent"]})
        return 0
    if scenario == "sleep":
        time.sleep(60)
        return 0
    if scenario == "garbage":
        print("this is not json")
        print("fatal: something broke", file=sys.stderr)
        return 3
    if scenario == "auth":
        _result(None, text="Invalid API key. Please run /login", is_error=True)
        return 1
    print(f"unknown scenario {scenario}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
