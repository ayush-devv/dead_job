"""``snoozehire vault ...``: store, check and remove secrets (SEC1, TM3).

There is deliberately **no command that prints a secret**: values go in (hidden
prompt or stdin) and are only ever read by the engine itself.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Annotated

import typer
from pydantic import SecretStr, ValidationError

from snoozehire.config.runtime import Runtime
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import SecretRef, SecretStore
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade

from . import open_secret_store
from .crypto import KeyEncryptionKey
from .encrypted import EncryptedSecretStore

__all__ = ["app"]

app = typer.Typer(help="Store and remove secrets; values are never printed (SEC1).")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
]
Mode = Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")]
Member = Annotated[str, typer.Option("--member", "-m", help="Member ID.")]
Name = Annotated[str, typer.Argument(help="Secret name, e.g. claude/token or mail/app_password.")]
UseKeyring = Annotated[
    bool | None,
    typer.Option("--keyring/--no-keyring", help="Force the OS keychain on or off (laptop)."),
]


def _ref(member: str, name: str) -> SecretRef:
    try:
        return SecretRef(member_id=member, name=name)
    except ValidationError:
        typer.echo(f"error: invalid member or secret name {name!r}", err=True)
        raise typer.Exit(code=2) from None


async def _with_store(
    runtime: Runtime,
    use_keyring: bool | None,
    action: str,
    ref: SecretRef,
    value: SecretStr | None,
) -> bool:
    db = Database.open(runtime.database_url())
    try:
        await upgrade(db)
        store: SecretStore = open_secret_store(
            runtime.mode, db=db, kek_file=runtime.kek_file, use_keyring=use_keyring
        )
        if action == "put" and value is not None:
            await store.put(ref, value)
            return True
        if action == "delete":
            await store.delete(ref)
            return True
        return await store.exists(ref)
    finally:
        await db.dispose()


def _read_value(from_stdin: bool) -> SecretStr:
    if from_stdin:
        value = sys.stdin.read().rstrip("\r\n")
    else:
        value = typer.prompt("Value", hide_input=True, confirmation_prompt=True)
    if not value:
        typer.echo("error: empty value", err=True)
        raise typer.Exit(code=2)
    return SecretStr(value)


@app.command()
def put(
    name: Name,
    member: Member = "local",
    stdin: Annotated[bool, typer.Option("--stdin", help="Read the value from stdin.")] = False,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Store or replace a secret (prompted without echo, or read from stdin)."""
    ref = _ref(member, name)
    value = _read_value(stdin)
    runtime = Runtime.create(data_dir, mode)
    asyncio.run(_with_store(runtime, keyring_flag, "put", ref, value))
    typer.echo(f"stored {ref.uri}")


@app.command()
def delete(
    name: Name,
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Remove a secret."""
    ref = _ref(member, name)
    runtime = Runtime.create(data_dir, mode)
    asyncio.run(_with_store(runtime, keyring_flag, "delete", ref, None))
    typer.echo(f"deleted {ref.uri}")


@app.command()
def exists(
    name: Name,
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Exit 0 when the secret is stored, 1 when it is not."""
    ref = _ref(member, name)
    runtime = Runtime.create(data_dir, mode)
    found = asyncio.run(_with_store(runtime, keyring_flag, "exists", ref, None))
    typer.echo(f"{ref.uri}: {'stored' if found else 'missing'}")
    if not found:
        raise typer.Exit(code=1)


async def _names(runtime: Runtime, member: str) -> list[str]:
    db = Database.open(runtime.database_url())
    try:
        await upgrade(db)
        store = EncryptedSecretStore(db, KeyEncryptionKey.load_or_create(runtime.kek_file))
        return await store.names(member)
    finally:
        await db.dispose()


@app.command("list")
def list_names(
    member: Member = "local", data_dir: DataDir = None, mode: Mode = RunMode.SERVER
) -> None:
    """List the names (never the values) of a member's encrypted secrets."""
    for name in asyncio.run(_names(Runtime.create(data_dir, mode), member)):
        typer.echo(name)


@app.command("init-key")
def init_key(data_dir: DataDir = None) -> None:
    """Create the server's key-encryption key (mode 0600). Back it up offline, apart
    from the database backups (ADR-0007)."""
    runtime = Runtime.create(data_dir, RunMode.SERVER)
    if runtime.kek_file.exists():
        key = KeyEncryptionKey.load(runtime.kek_file)
        typer.echo(f"key already exists: {runtime.kek_file} (id {key.key_id})")
        return
    key = KeyEncryptionKey.create(runtime.kek_file)
    typer.echo(f"created {runtime.kek_file} (id {key.key_id}); back it up offline")
