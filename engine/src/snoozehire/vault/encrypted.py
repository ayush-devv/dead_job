"""The team-server secret store: envelope encryption in the database (SEC1, TM3, ADR-0007).

Only ciphertext reaches the database (and so its backups). Secrets are decrypted only
when the engine needs them for that member's job (``fill_credential``, the mail
connector, the member's Claude token); they are never logged or returned to a model.
"""

from __future__ import annotations

from typing import cast

from pydantic import SecretStr
from sqlalchemy import Table, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.store.db import Database, insert_ignore, lock_member
from snoozehire.store.models import MemberKeyRow, SecretRow

from .crypto import KeyEncryptionKey, WrappedKey, decrypt_secret, encrypt_secret, new_data_key

__all__ = ["EncryptedSecretStore"]


class EncryptedSecretStore:
    """A :class:`~snoozehire.contracts.connectors.SecretStore` backed by the ``secrets``
    table, with one wrapped data key per member."""

    def __init__(self, db: Database, kek: KeyEncryptionKey) -> None:
        self._db = db
        self._kek = kek

    def __repr__(self) -> str:
        return f"EncryptedSecretStore({self._db.url}, {self._kek!r})"

    async def _data_key(
        self, session: AsyncSession, member_id: str, *, create: bool
    ) -> bytes | None:
        stmt = select(MemberKeyRow).where(MemberKeyRow.member_id == member_id)
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            if not create:
                return None
            wrapped = self._kek.wrap(member_id, new_data_key())
            table = cast("Table", MemberKeyRow.__table__)
            values = {
                "member_id": member_id,
                "wrapped_key": wrapped.ciphertext,
                "nonce": wrapped.nonce,
                "kek_id": wrapped.kek_id,
                "created_at": utc_now(),
            }
            await session.execute(insert_ignore(self._db.dialect, table, values, ["member_id"]))
            row = (await session.execute(stmt)).scalar_one()
        wrapped = WrappedKey(row.wrapped_key, row.nonce, row.kek_id)
        return self._kek.unwrap(member_id, wrapped)

    async def get(self, ref: SecretRef) -> SecretStr:
        """Return the secret or raise :class:`SecretUnavailable` (never with the value)."""
        async with self._db.session() as session:
            stmt = select(SecretRow).where(
                SecretRow.member_id == ref.member_id, SecretRow.name == ref.name
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                msg = f"secret {ref.uri} is not stored"
                raise SecretUnavailable(msg)
            key = await self._data_key(session, ref.member_id, create=False)
        if key is None:
            msg = f"the data key for {ref.uri} is missing"
            raise SecretUnavailable(msg)
        plain = decrypt_secret(key, ref.member_id, ref.name, row.ciphertext, row.nonce)
        return SecretStr(plain)

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        """Store or replace the secret."""
        async with self._db.transaction() as session:
            await lock_member(session, ref.member_id)
            key = await self._data_key(session, ref.member_id, create=True)
            assert key is not None  # noqa: S101 - create=True always returns a key
            ciphertext, nonce = encrypt_secret(
                key, ref.member_id, ref.name, value.get_secret_value()
            )
            now = utc_now()
            table = cast("Table", SecretRow.__table__)
            values = {
                "member_id": ref.member_id,
                "name": ref.name,
                "ciphertext": ciphertext,
                "nonce": nonce,
                "created_at": now,
                "updated_at": now,
            }
            await session.execute(
                insert_ignore(self._db.dialect, table, values, ["member_id", "name"])
            )
            await session.execute(
                update(SecretRow)
                .where(SecretRow.member_id == ref.member_id, SecretRow.name == ref.name)
                .values(ciphertext=ciphertext, nonce=nonce, updated_at=now)
                .execution_options(synchronize_session=False)
            )

    async def delete(self, ref: SecretRef) -> None:
        """Remove the secret; deleting a missing secret is not an error (PV4)."""
        async with self._db.transaction() as session:
            await session.execute(
                delete(SecretRow).where(
                    SecretRow.member_id == ref.member_id, SecretRow.name == ref.name
                )
            )

    async def exists(self, ref: SecretRef) -> bool:
        """True when the secret is stored."""
        async with self._db.session() as session:
            stmt = select(SecretRow.id).where(
                SecretRow.member_id == ref.member_id, SecretRow.name == ref.name
            )
            return (await session.execute(stmt)).first() is not None

    async def names(self, member_id: str) -> list[str]:
        """The names (never the values) of the member's stored secrets, sorted."""
        async with self._db.session() as session:
            stmt = select(SecretRow.name).where(SecretRow.member_id == member_id)
            return sorted((await session.execute(stmt)).scalars())

    async def forget_member(self, member_id: str) -> None:
        """Delete every secret and the data key of ``member_id`` (crypto-shredding, PV4)."""
        async with self._db.transaction() as session:
            await session.execute(delete(SecretRow).where(SecretRow.member_id == member_id))
            await session.execute(delete(MemberKeyRow).where(MemberKeyRow.member_id == member_id))

    async def rotate_kek(self, new_kek: KeyEncryptionKey) -> int:
        """Re-wrap every member's data key under ``new_kek``; secrets stay untouched.
        Returns the number of keys re-wrapped. Switch to ``new_kek`` afterwards."""
        count = 0
        async with self._db.transaction() as session:
            for row in (await session.execute(select(MemberKeyRow))).scalars():
                data_key = self._kek.unwrap(
                    row.member_id, WrappedKey(row.wrapped_key, row.nonce, row.kek_id)
                )
                wrapped = new_kek.wrap(row.member_id, data_key)
                row.wrapped_key, row.nonce, row.kek_id = (
                    wrapped.ciphertext,
                    wrapped.nonce,
                    wrapped.kek_id,
                )
                count += 1
        self._kek = new_kek
        return count
