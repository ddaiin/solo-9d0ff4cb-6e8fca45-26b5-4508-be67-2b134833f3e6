"""Environment registry and access-token handling.

Each environment owns an independent graph, service-state and event history.
A token is generated when the environment is created, returned exactly once,
and only its SHA-256 digest is persisted, so it survives restarts without the
plaintext ever being stored.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid
from dataclasses import dataclass

from .database import DEFAULT_ENVIRONMENT_ID, read_tx, write_tx
from .errors import AdminAuthRequired, EnvironmentExists, InvalidCredentials

TOKEN_PREFIX = "env_"
_TOKEN_BYTES = 32

# Optional: when set, creating environments requires this value in
# ``X-Admin-Token``.  Unset keeps the endpoint open (handy for local /docs
# use); in a shared deployment set it and keep it out of clients.
ADMIN_TOKEN = os.environ.get("ALERT_ADMIN_TOKEN") or None


@dataclass(frozen=True)
class Environment:
    id: str
    name: str


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(_TOKEN_BYTES)


def require_admin_token(supplied: str | None) -> None:
    """Enforce ``ALERT_ADMIN_TOKEN`` when configured; no-op when unset."""
    if ADMIN_TOKEN is None:
        return
    if supplied is None or not hmac.compare_digest(supplied, ADMIN_TOKEN):
        raise AdminAuthRequired("creating environments requires a valid admin token")


def create_environment(name: str) -> dict:
    """Create an environment and return its one-time plaintext token."""
    token = _new_token()
    environment_id = "env_" + uuid.uuid4().hex
    with write_tx() as conn:
        exists = conn.execute(
            "SELECT id FROM environments WHERE name = ?", (name,)
        ).fetchone()
        if exists is not None:
            raise EnvironmentExists(f"environment name {name!r} already exists")
        conn.execute(
            "INSERT INTO environments (id, name, token_hash, is_default) "
            "VALUES (?, ?, ?, 0)",
            (environment_id, name, _hash_token(token)),
        )
        row = conn.execute(
            "SELECT id, name, created_at FROM environments WHERE id = ?",
            (environment_id,),
        ).fetchone()
    return {
        "id": row["id"],
        "name": row["name"],
        "created_at": row["created_at"],
        "token": token,
    }


def resolve_environment(token: str | None) -> Environment:
    """Map a credential to its environment.

    A missing credential (``None``) resolves to the default environment, for
    backwards compatibility with the original single-environment API.  Any
    credential that is supplied but blank or unknown is rejected: it must
    never fall back to the default or any other environment.
    """
    with read_tx() as conn:
        if token is None:
            row = conn.execute(
                "SELECT id, name FROM environments WHERE id = ?",
                (DEFAULT_ENVIRONMENT_ID,),
            ).fetchone()
            if row is None:
                raise InvalidCredentials("default environment is not initialised")
            return Environment(id=row["id"], name=row["name"])

        if not token:
            raise InvalidCredentials("empty environment access token")

        row = conn.execute(
            "SELECT id, name FROM environments WHERE token_hash = ?",
            (_hash_token(token),),
        ).fetchone()

    if row is None:
        raise InvalidCredentials("unknown environment access token")
    return Environment(id=row["id"], name=row["name"])
