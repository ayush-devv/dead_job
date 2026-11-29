"""``python -m testbed`` parses its options and exports snapshots."""

from __future__ import annotations

from pathlib import Path

import pytest

from testbed import DEFAULT_PORT
from testbed.__main__ import build_parser, main, settings_from_args


def test_serve_defaults() -> None:
    args = build_parser().parse_args(["serve"])
    assert args.host == "127.0.0.1"
    assert args.port == DEFAULT_PORT == 8000
    settings = settings_from_args(args)
    assert settings.smtp_host is None
    assert settings.control_token is None
    assert settings.mount_linkedin
    assert settings.evil_base_url == "http://evil.example"


def test_serve_options() -> None:
    args = build_parser().parse_args(
        [
            "serve",
            "--port",
            "8123",
            "--smtp-host",
            "127.0.0.1",
            "--smtp-port",
            "2525",
            "--evil-base-url",
            "http://localhost:9",
            "--public-base-url",
            "http://acme-careers.localhost:8123",
            "--seed",
            "5",
            "--control-token",
            "t0k",
            "--no-linkedin",
        ]
    )
    settings = settings_from_args(args)
    assert args.port == 8123
    assert settings.smtp_host == "127.0.0.1"
    assert settings.smtp_port == 2525
    assert settings.evil_base_url == "http://localhost:9"
    assert settings.public_base_url == "http://acme-careers.localhost:8123"
    assert settings.seed == 5
    assert settings.control_token == "t0k"
    assert not settings.mount_linkedin


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main([])
    assert "serve" in capsys.readouterr().err


def test_export_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["export", str(tmp_path)]) == 0
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "standard_6_confirmation.html").exists()
    assert "wrote" in capsys.readouterr().out
