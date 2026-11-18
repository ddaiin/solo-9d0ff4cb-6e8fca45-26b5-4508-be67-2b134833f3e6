"""SQLite connection management, schema and legacy migration.

The database is the single source of truth.  Every state-changing request runs
inside one serialized ``BEGIN IMMEDIATE`` transaction so that concurrent
reports, graph replacements and reads can never observe or produce a mix of
two committed states.

All graph/state/event rows are keyed by ``environment_id``.  A database created
by the original single-environment version is upgraded in one transaction:
every existing row is assigned to the ``default`` environment.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get("ALERT_DB_PATH", "/data/alerts.db")

DEFAULT_ENVIRONMENT_ID = "default"
SCHEMA_VERSION = 2

# SQLite only allows one writer at a time; when two writers race, the loser
# gets SQLITE_BUSY.  We retry short-lived write transactions a few times
# instead of surfacing that internal contention to clients.
BUSY_RETRIES = 50
BUSY_RETRY_DELAY = 0.05

_ENVIRONMENTS_DDL = """
CREATE TABLE IF NOT EXISTS environments (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    token_hash      TEXT UNIQUE,
    is_default      INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
)
"""

_ENVIRONMENTS_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_environments_single_default "
    "ON environments(is_default) WHERE is_default = 1",
    "CREATE INDEX IF NOT EXISTS ix_events_environment "
    "ON events(environment_id, id)",
)

# Column definitions only: used both for a fresh database and for the
# transactional rebuild of legacy tables (``CREATE TABLE x_v2 {...}``).
_TABLE_DDL = {
    "graph_meta": """
(
    environment_id  TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    revision        INTEGER NOT NULL,
    version         TEXT,
    committed_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (environment_id)
)""",
    "nodes": """
(
    environment_id  TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    service         TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    PRIMARY KEY (environment_id, service)
)""",
    "edges": """
(
    environment_id  TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    revision        INTEGER NOT NULL,
    upstream        TEXT NOT NULL,
    downstream      TEXT NOT NULL,
    PRIMARY KEY (environment_id, revision, upstream, downstream)
)""",
    "service_state": """
(
    environment_id  TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    service         TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('up', 'down')),
    last_seq        INTEGER NOT NULL CHECK (last_seq > 0),
    PRIMARY KEY (environment_id, service)
)""",
    "events": """
(
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    environment_id  TEXT NOT NULL REFERENCES environments(id) ON DELETE CASCADE,
    service         TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('up', 'down')),
    applied         INTEGER NOT NULL,
    recorded_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
)""",
}

# Old single-environment tables; order is irrelevant for the rebuild.
_LEGACY_TABLES = ("graph_meta", "nodes", "edges", "service_state", "events")

_local = threading.local()


def _new_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(
        DB_PATH,
        timeout=30.0,
        isolation_level=None,  # autocommit; transactions are explicit
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def get_connection() -> sqlite3.Connection:
    """Return the current thread's cached connection.

    FastAPI runs synchronous endpoints in a bounded worker-thread pool, so at
    most one connection exists per worker thread.  Transactions are always
    committed or rolled back by :func:`write_tx` / :func:`read_tx`, so an idle
    cached connection holds no locks.
    """
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _new_connection()
        _local.conn = conn
    return conn


# ---------------------------------------------------------------------------
# Schema / migration
# ---------------------------------------------------------------------------


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """Return ``table``'s column names (empty list if it does not exist)."""
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


def _table_style(conn: sqlite3.Connection, table: str) -> str | None:
    columns = _table_columns(conn, table)
    if not columns:
        return None
    return "current" if "environment_id" in columns else "legacy"


def _ensure_default_environment(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO environments (id, name, token_hash, is_default) "
        "VALUES (?, ?, NULL, 1)",
        (DEFAULT_ENVIRONMENT_ID, DEFAULT_ENVIRONMENT_ID),
    )


def _create_current_tables(conn: sqlite3.Connection) -> None:
    for table, ddl in _TABLE_DDL.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} {ddl}")


def _rebuild_legacy_tables(conn: sqlite3.Connection) -> None:
    """Create v2 tables, copy all legacy rows into ``default``, swap atomically.

    SQLite DDL is transactional, so a failure at any point rolls the whole
    rebuild back and leaves the original database untouched.
    """
    for table, ddl in _TABLE_DDL.items():
        conn.execute(f"DROP TABLE IF EXISTS {table}_v2")
        conn.execute(f"CREATE TABLE {table}_v2 {ddl}")

    if _table_style(conn, "graph_meta") == "legacy":
        conn.execute(
            "INSERT INTO graph_meta_v2 "
            "(environment_id, revision, version, committed_at) "
            "SELECT ?, revision, version, committed_at FROM graph_meta",
            (DEFAULT_ENVIRONMENT_ID,),
        )
    if _table_style(conn, "nodes") == "legacy":
        conn.execute(
            "INSERT INTO nodes_v2 (environment_id, service, revision) "
            "SELECT ?, service, revision FROM nodes",
            (DEFAULT_ENVIRONMENT_ID,),
        )
    if _table_style(conn, "edges") == "legacy":
        conn.execute(
            "INSERT INTO edges_v2 "
            "(environment_id, revision, upstream, downstream) "
            "SELECT ?, revision, upstream, downstream FROM edges",
            (DEFAULT_ENVIRONMENT_ID,),
        )
    if _table_style(conn, "service_state") == "legacy":
        conn.execute(
            "INSERT INTO service_state_v2 "
            "(environment_id, service, status, last_seq) "
            "SELECT ?, service, status, last_seq FROM service_state",
            (DEFAULT_ENVIRONMENT_ID,),
        )
    if _table_style(conn, "events") == "legacy":
        conn.execute(
            "INSERT INTO events_v2 "
            "(id, environment_id, service, seq, status, applied, recorded_at) "
            "SELECT id, ?, service, seq, status, applied, recorded_at FROM events",
            (DEFAULT_ENVIRONMENT_ID,),
        )

    for table in _LEGACY_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute(f"ALTER TABLE {table}_v2 RENAME TO {table}")


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring the database to the current schema, transactionally."""
    with write_tx() as tx:
        tx.execute(_ENVIRONMENTS_DDL)
        _ensure_default_environment(tx)

        styles = {table: _table_style(tx, table) for table in _LEGACY_TABLES}
        has_legacy = "legacy" in styles.values()
        has_current = "current" in styles.values()
        if has_legacy and has_current:
            raise RuntimeError(
                "database contains a mixture of legacy and environment-scoped "
                "tables; refusing to guess how to migrate"
            )

        if has_legacy:
            _rebuild_legacy_tables(tx)
        else:
            # Fresh database, or an already-current schema missing no tables.
            _create_current_tables(tx)

        for statement in _ENVIRONMENTS_INDEXES:
            tx.execute(statement)

        violations = tx.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(
                f"foreign key check failed after migration: {violations!r}"
            )

        tx.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def init_db() -> None:
    conn = get_connection()
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {version} is newer than this "
                f"application supports ({SCHEMA_VERSION})"
            )
        _migrate(conn)
    finally:
        close_connection()


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """Serialized write transaction with retry on ``SQLITE_BUSY``.

    ``BEGIN IMMEDIATE`` acquires the reserved lock up front, which prevents
    deadlocks between competing writers.
    """
    conn = get_connection()
    attempt = 0
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt >= BUSY_RETRIES:
                raise
            attempt += 1
            time.sleep(BUSY_RETRY_DELAY)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def read_tx() -> Iterator[sqlite3.Connection]:
    """Read transaction holding a consistent snapshot of one committed state."""
    conn = get_connection()
    conn.execute("BEGIN")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def close_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None
