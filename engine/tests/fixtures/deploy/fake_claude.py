"""A stand-in for the Claude Code CLI, used by the supervisor tests.

No model and no network: it echoes what it received as one JSON result object in the
shape of ``claude -p --output-format json``. A prompt containing ``SLEEP <seconds>``
makes it wait first (timeout and cancel tests). It deliberately prints the token it was
given, so the tests can prove the supervisor redacts it.
"""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> None:
    """Read the prompt from stdin and print a result object."""
    prompt = sys.stdin.read()
    if "SLEEP " in prompt:
        time.sleep(float(prompt.split("SLEEP ", 1)[1].split()[0]))
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": f"token={token}",
        "num_turns": 1,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "args": sys.argv[1:],
        "env_keys": sorted(os.environ),
        "path": os.environ.get("PATH", ""),
        "home": os.environ.get("HOME", ""),
        "prompt_len": len(prompt),
        "cwd": os.getcwd(),
    }
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stderr.write(f"debug token={token}\n")


if __name__ == "__main__":
    main()
