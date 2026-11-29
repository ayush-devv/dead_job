"""Command line: ``python -m testbed serve`` and ``python -m testbed export``.

``serve`` runs the portal on ``127.0.0.1:8000`` by default (the URL the shared test
fixtures use). Point ``--smtp-host/--smtp-port`` at a fake SMTP server to have the
verification mail delivered; without them it stays in memory. ``--control-token``
turns on the ``/_testbed`` control API.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .settings import DEFAULT_PORT, TestbedSettings

__all__ = ["build_parser", "main", "settings_from_args"]


def build_parser() -> argparse.ArgumentParser:
    """The ``python -m testbed`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m testbed", description="Acme Careers testbed portal (local, fictional)."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the portal")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--smtp-host", default=None, help="plain SMTP host for OTP mail")
    serve.add_argument("--smtp-port", type=int, default=1025)
    serve.add_argument("--evil-base-url", default="http://evil.example")
    serve.add_argument("--public-base-url", default=None)
    serve.add_argument("--seed", type=int, default=None)
    serve.add_argument("--control-token", default=None, help="enable the /_testbed API")
    serve.add_argument("--no-linkedin", action="store_true", help="do not mount /linkedin")

    export = commands.add_parser("export", help="write HTML snapshots of every page")
    export.add_argument(
        "out_dir", nargs="?", default=None, help="default: testbed/fixtures/snapshots"
    )
    return parser


def settings_from_args(args: argparse.Namespace) -> TestbedSettings:
    """Settings for ``serve`` from parsed arguments."""
    return TestbedSettings(
        smtp_host=args.smtp_host,
        smtp_port=args.smtp_port,
        evil_base_url=args.evil_base_url,
        public_base_url=args.public_base_url,
        seed=args.seed,
        control_token=args.control_token,
        mount_linkedin=not args.no_linkedin,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command; returns the exit code."""
    args = build_parser().parse_args(argv)
    if args.command == "export":
        from .export import SNAPSHOT_DIR, write_snapshots

        out_dir = Path(args.out_dir) if args.out_dir else SNAPSHOT_DIR
        written = write_snapshots(out_dir)
        print(f"wrote {len(written)} files to {out_dir}")
        return 0

    import uvicorn

    from .app import create_app

    settings = settings_from_args(args)
    app = create_app(settings)
    print(f"Acme Careers testbed on http://{args.host}:{args.port}/ (Ctrl+C to stop)")
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
