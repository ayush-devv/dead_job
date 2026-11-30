"""``snoozehire vault ...``: store, check and remove secrets (SEC1, TM3), and the
member's portal accounts (``snoozehire vault account ...``, BF4, B5).

There is deliberately **no command that prints a secret**: values go in (hidden
prompt or stdin) and are only ever read by the engine itself.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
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
from .accounts import PortalAccountBook, account_host
from .crypto import KeyEncryptionKey
from .encrypted import EncryptedSecretStore

__all__ = ["app"]

app = typer.Typer(help="Store and remove secrets; values are never printed (SEC1).")
account_app = typer.Typer(
    help="Portal accounts (BF4, B5): host -> account, the password in the vault.",
    no_args_is_help=True,
)
app.add_typer(account_app, name="account")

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


# --------------------------------------------------------------------------- portal accounts


async def _with_book[T](
    runtime: Runtime, use_keyring: bool | None, action: Callable[[PortalAccountBook], Awaitable[T]]
) -> T:
    db = Database.open(runtime.database_url())
    try:
        await upgrade(db)
        store = open_secret_store(
            runtime.mode, db=db, kek_file=runtime.kek_file, use_keyring=use_keyring
        )
        return await action(PortalAccountBook(db, store))
    finally:
        await db.dispose()


def _host(value: str) -> str:
    try:
        return account_host(value)
    except ValueError:
        typer.echo(f"error: not a host name or URL: {value!r}", err=True)
        raise typer.Exit(code=2) from None


@account_app.command("add")
def account_add(
    host: Annotated[
        str,
        typer.Argument(help="The portal's host or sign-in URL, e.g. acme.wd5.myworkdayjobs.com."),
    ],
    email: Annotated[
        str | None, typer.Option("--email", help="The account's e-mail address.")
    ] = None,
    username: Annotated[
        str | None, typer.Option("--username", help="The account's user name, if not the e-mail.")
    ] = None,
    member: Member = "local",
    stdin: Annotated[bool, typer.Option("--stdin", help="Read the password from stdin.")] = False,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Store an existing portal account; the engine signs in with it when
    ``autonomy.portal_sign_in`` is on (B5). The password is prompted without echo (or
    read from stdin) and goes straight into the vault."""
    clean = _host(host)
    if not (email or username):
        typer.echo("error: give --email or --username", err=True)
        raise typer.Exit(code=2)
    _ref(member, "portal/check")  # the member id is valid
    password = _read_value(stdin)
    runtime = Runtime.create(data_dir, mode)
    try:
        asyncio.run(
            _with_book(
                runtime,
                keyring_flag,
                lambda book: book.add(
                    member, clean, password=password, email=email, username=username
                ),
            )
        )
    except (ValueError, ValidationError):
        typer.echo("error: invalid e-mail address or user name", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(
        f"stored the account for {clean} (password in vault://{member}/portal/{clean}/password)"
    )


@account_app.command("list")
def account_list(
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """List the member's portal accounts: host, login and who created it (never the
    password)."""
    _ref(member, "portal/check")
    runtime = Runtime.create(data_dir, mode)
    accounts = asyncio.run(_with_book(runtime, keyring_flag, lambda book: book.list(member)))
    for account in accounts:
        login = account.username or (str(account.email) if account.email else "")
        origin = "created by the engine" if account.created_by_engine else "added by you"
        typer.echo(f"{account.host}\t{login}\t{origin}")


@account_app.command("remove")
def account_remove(
    host: Annotated[str, typer.Argument(help="The portal's host.")],
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Forget a portal account and delete its password from the vault."""
    clean = _host(host)
    _ref(member, "portal/check")
    runtime = Runtime.create(data_dir, mode)
    removed = asyncio.run(
        _with_book(runtime, keyring_flag, lambda book: book.remove(member, clean))
    )
    if not removed:
        typer.echo(f"no account for {clean}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"removed the account for {clean}")
