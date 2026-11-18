"""In-process tests for schema migration, transactional failure and restart.

These do not need a running server.  Run with:

    PYTHONPATH=.:.pylibs python -m unittest discover -s tests -p 'test_*.py' -v

Each test points ``ALERT_DB_PATH`` at its own temporary database *before*
importing the application modules.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import tempfile
import unittest

# ---------------------------------------------------------------------------
# Original (pre-environment) schema, used to build a legacy database fixture.
# ---------------------------------------------------------------------------

LEGACY_SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE graph_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL,
    version TEXT,
    committed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE nodes (
    service TEXT PRIMARY KEY,
    revision INTEGER NOT NULL
);
CREATE TABLE edges (
    revision INTEGER NOT NULL,
    upstream TEXT NOT NULL,
    downstream TEXT NOT NULL,
    PRIMARY KEY (revision, upstream, downstream)
);
CREATE TABLE service_state (
    service TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('up', 'down')),
    last_seq INTEGER NOT NULL CHECK (last_seq > 0)
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('up', 'down')),
    applied INTEGER NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


def _make_legacy_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute(
        "INSERT INTO graph_meta (id, revision, version) VALUES (1, 4, 'legacy-v4')"
    )
    conn.executemany(
        "INSERT INTO nodes (service, revision) VALUES (?, 4)",
        [("A",), ("B",), ("D",)],
    )
    conn.executemany(
        "INSERT INTO edges (revision, upstream, downstream) VALUES (4, ?, ?)",
        [("B", "A"), ("D", "B")],
    )
    conn.executemany(
        "INSERT INTO service_state (service, status, last_seq) VALUES (?, ?, ?)",
        [("A", "down", 3), ("B", "down", 1), ("D", "up", 2)],
    )
    conn.executemany(
        "INSERT INTO events (service, seq, status, applied) VALUES (?, ?, ?, ?)",
        [("D", 1, "down", 1), ("B", 1, "down", 1), ("A", 3, "down", 1)],
    )
    conn.commit()
    conn.close()


class DatabaseTestCase(unittest.TestCase):
    """Fresh imported app modules per test, pointed at a temp database."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "alerts.db")
        os.environ["ALERT_DB_PATH"] = self.db_path
        # Drop any cached modules so DB_PATH and thread-local connections are
        # re-created against this test's database.
        for name in [
            "app.database",
            "app.environments",
            "app.graph_service",
            "app.report_service",
            "app.auth",
            "app.main",
            "app.schemas",
            "app.errors",
            "app",
        ]:
            sys.modules.pop(name, None)
        self.db = importlib.import_module("app.database")
        self.envs = importlib.import_module("app.environments")
        self.graphs = importlib.import_module("app.graph_service")
        self.reports = importlib.import_module("app.report_service")
        self.schemas = importlib.import_module("app.schemas")

    def tearDown(self) -> None:
        self.db.close_connection()
        self.tmpdir.cleanup()

    def seed_default(self, version: str = "v1") -> str:
        self.db.init_db()
        env = self.envs.resolve_environment(None)
        payload = self.schemas.GraphPayload(
            version=version,
            services=[
                self.schemas.ServiceIn(name="A", dependencies=["B"]),
                self.schemas.ServiceIn(name="B", dependencies=[]),
            ],
        )
        self.graphs.replace_graph(env.id, payload)
        self.reports.submit_report(
            env.id,
            self.schemas.ReportPayload(service="B", seq=1, status="fault"),
        )
        return env.id


class TestLegacyMigration(DatabaseTestCase):
    def test_legacy_rows_migrate_to_default_environment(self) -> None:
        self.db.close_connection()
        _make_legacy_db(self.db_path)

        self.db.init_db()
        conn = self.db.get_connection()

        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0],
            self.db.SCHEMA_VERSION,
        )
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertIn("environments", tables)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        envs = [tuple(r) for r in conn.execute("SELECT id, name FROM environments")]
        self.assertEqual(envs, [("default", "default")])
        for table in ("graph_meta", "nodes", "edges", "service_state", "events"):
            foreign = conn.execute(
                f"SELECT DISTINCT environment_id FROM {table}"
            ).fetchall()
            self.assertEqual(
                [r[0] for r in foreign], ["default"], f"{table} left unassigned"
            )

        # Exact data preservation.
        self.assertEqual(
            tuple(conn.execute("SELECT revision, version FROM graph_meta").fetchone()),
            (4, "legacy-v4"),
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM nodes").fetchone()[0], 3
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM edges").fetchone()[0], 2
        )
        self.assertEqual(
            [tuple(r) for r in conn.execute(
                "SELECT service, status, last_seq FROM service_state ORDER BY service"
            )],
            [("A", "down", 3), ("B", "down", 1), ("D", "up", 2)],
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM events").fetchone()[0], 3
        )

        # Semantics preserved through the public services.
        env = self.envs.resolve_environment(None)
        graph = self.graphs.get_graph(env.id, env.name)
        self.assertEqual(graph.revision, 4)
        self.assertEqual(graph.version, "legacy-v4")
        alerts = self.graphs.classify_alerts(env.id)
        self.assertEqual(alerts["down_services"], ["A", "B"])
        self.assertEqual(alerts["healthy_services"], ["D"])

    def test_migration_is_idempotent_and_repeatable(self) -> None:
        self.db.close_connection()
        _make_legacy_db(self.db_path)
        self.db.init_db()
        self.db.init_db()  # second start on an already-migrated database
        conn = self.db.get_connection()
        self.assertEqual(
            conn.execute("SELECT count(*) FROM events").fetchone()[0], 3
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM environments").fetchone()[0], 1
        )

    def test_migration_failure_rolls_back_without_data_loss(self) -> None:
        """A failure during the table rebuild must leave the legacy DB intact."""
        self.db.close_connection()
        _make_legacy_db(self.db_path)

        original = self.db._rebuild_legacy_tables
        calls = {"n": 0}

        def explode(conn):
            calls["n"] += 1
            original(conn)
            raise RuntimeError("injected migration failure")

        self.db._rebuild_legacy_tables = explode
        with self.assertRaises(RuntimeError):
            self.db.init_db()
        self.db._rebuild_legacy_tables = original
        self.db.close_connection()

        conn = sqlite3.connect(self.db_path)
        try:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(nodes)")}
            # Original schema is still in place and still has its rows.
            self.assertNotIn("environment_id", columns)
            self.assertEqual(conn.execute("SELECT count(*) FROM nodes").fetchone()[0], 3)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM events").fetchone()[0], 3
            )
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertNotIn("nodes_v2", tables)
            self.assertNotIn("graph_meta_v2", tables)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        finally:
            conn.close()

        # A later, healthy start still migrates successfully.
        self.db.init_db()
        conn = self.db.get_connection()
        self.assertEqual(
            conn.execute("SELECT count(*) FROM nodes").fetchone()[0], 3
        )


class TestAtomicity(DatabaseTestCase):
    def test_failed_graph_replace_keeps_previous_graph_and_edges(self) -> None:
        env_id = self.seed_default()
        before = self.graphs.get_graph(env_id, "default")

        bad = self.schemas.GraphPayload(
            version="bad",
            services=[
                self.schemas.ServiceIn(name="X", dependencies=["Y"]),
                self.schemas.ServiceIn(name="Y", dependencies=["X"]),
            ],
        )
        with self.assertRaises(Exception):
            self.graphs.replace_graph(env_id, bad)

        after = self.graphs.get_graph(env_id, "default")
        self.assertEqual(after.model_dump(), before.model_dump())
        alerts = self.graphs.classify_alerts(env_id)
        self.assertEqual(alerts["down_services"], ["B"])
        self.assertEqual(alerts["graph_revision"], before.revision)

    def test_write_failure_inside_transaction_rolls_back_state_and_events(self) -> None:
        env_id = self.seed_default()
        conn = self.db.get_connection()
        state_before = [
            tuple(r)
            for r in conn.execute(
                "SELECT environment_id, service, status, last_seq "
                "FROM service_state ORDER BY service"
            )
        ]
        events_before = conn.execute("SELECT count(*) FROM events").fetchone()[0]

        # Simulate a crash between the state upsert and the event insert by
        # making the events table reject the write.
        conn.execute(
            "CREATE TRIGGER fail_event BEFORE INSERT ON events "
            "BEGIN SELECT RAISE(ABORT, 'injected event failure'); END"
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.reports.submit_report(
                env_id,
                self.schemas.ReportPayload(service="A", seq=1, status="fault"),
            )
        conn.execute("DROP TRIGGER fail_event")

        state_after = [
            tuple(r)
            for r in conn.execute(
                "SELECT environment_id, service, status, last_seq "
                "FROM service_state ORDER BY service"
            )
        ]
        self.assertEqual(state_after, state_before)
        self.assertEqual(
            conn.execute("SELECT count(*) FROM events").fetchone()[0], events_before
        )
        alerts = self.graphs.classify_alerts(env_id)
        self.assertEqual(alerts["down_services"], ["B"])

    def test_failed_graph_write_cannot_mix_environments(self) -> None:
        self.db.init_db()
        env_a = self.envs.create_environment("a")
        env_b = self.envs.create_environment("b")
        payload_a = self.schemas.GraphPayload(
            version="a",
            services=[self.schemas.ServiceIn(name="same", dependencies=[])],
        )
        payload_b = self.schemas.GraphPayload(
            version="b",
            services=[
                self.schemas.ServiceIn(name="same", dependencies=[]),
                self.schemas.ServiceIn(name="other", dependencies=["same"]),
            ],
        )
        self.graphs.replace_graph(env_a["id"], payload_a)
        self.graphs.replace_graph(env_b["id"], payload_b)

        conn = self.db.get_connection()
        conn.execute(
            "CREATE TRIGGER fail_edge BEFORE INSERT ON edges "
            "BEGIN SELECT RAISE(ABORT, 'injected edge failure'); END"
        )
        failing = self.schemas.GraphPayload(
            version="a2",
            services=[
                self.schemas.ServiceIn(name="same", dependencies=["new"]),
                self.schemas.ServiceIn(name="new", dependencies=[]),
            ],
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.graphs.replace_graph(env_a["id"], failing)
        conn.execute("DROP TRIGGER fail_edge")

        graph_a = self.graphs.get_graph(env_a["id"], "a")
        graph_b = self.graphs.get_graph(env_b["id"], "b")
        self.assertEqual(graph_a.version, "a")
        self.assertEqual([s.name for s in graph_a.services], ["same"])
        self.assertEqual(graph_b.version, "b")
        self.assertEqual([s.name for s in graph_b.services], ["other", "same"])
        rows = {
            tuple(r)
            for r in conn.execute(
                "SELECT environment_id, upstream, downstream FROM edges"
            )
        }
        self.assertEqual(rows, {(env_b["id"], "same", "other")})


class TestRestartAndCredentials(DatabaseTestCase):
    def test_tokens_survive_restart_and_are_hashed(self) -> None:
        self.db.init_db()
        created = self.envs.create_environment("survivor")
        token = created["token"]

        # Simulate a process restart: drop cached modules and reopen the file.
        self.db.close_connection()
        for name in ["app.environments", "app.database", "app.graph_service",
                     "app.report_service"]:
            sys.modules.pop(name, None)
        self.db = importlib.import_module("app.database")
        self.envs = importlib.import_module("app.environments")
        self.db.init_db()

        env = self.envs.resolve_environment(token)
        self.assertEqual(env.name, "survivor")
        self.assertEqual(env.id, created["id"])

        conn = self.db.get_connection()
        stored = conn.execute(
            "SELECT token_hash FROM environments WHERE id = ?", (env.id,)
        ).fetchone()[0]
        self.assertNotEqual(stored, token)
        self.assertFalse(stored.startswith("env_"))
        self.assertEqual(
            conn.execute(
                "SELECT count(*) FROM environments WHERE token_hash = ?", (token,)
            ).fetchone()[0],
            0,
            "plaintext token must never be stored",
        )

        with self.assertRaises(self.envs.InvalidCredentials):
            self.envs.resolve_environment(token + "x")
        with self.assertRaises(self.envs.InvalidCredentials):
            self.envs.resolve_environment("")

    def test_default_environment_has_no_token(self) -> None:
        self.db.init_db()
        conn = self.db.get_connection()
        row = conn.execute(
            "SELECT token_hash, is_default FROM environments WHERE id = 'default'"
        ).fetchone()
        self.assertIsNone(row["token_hash"])
        self.assertEqual(row["is_default"], 1)
        env = self.envs.resolve_environment(None)
        self.assertEqual((env.id, env.name), ("default", "default"))

    def test_default_environment_cannot_be_created_by_name(self) -> None:
        self.db.init_db()
        with self.assertRaises(self.envs.EnvironmentExists):
            self.envs.create_environment("default")

    def test_reset_scoped_to_environment(self) -> None:
        env_id = self.seed_default()
        other = self.envs.create_environment("other")
        payload = self.schemas.GraphPayload(
            version="o",
            services=[self.schemas.ServiceIn(name="B", dependencies=[])],
        )
        self.graphs.replace_graph(other["id"], payload)
        self.reports.submit_report(
            other["id"],
            self.schemas.ReportPayload(service="B", seq=1, status="fault"),
        )

        conn = self.db.get_connection()
        conn.execute("DELETE FROM events WHERE environment_id = ?", (env_id,))
        conn.execute("DELETE FROM service_state WHERE environment_id = ?", (env_id,))
        conn.execute("DELETE FROM edges WHERE environment_id = ?", (env_id,))
        conn.execute("DELETE FROM nodes WHERE environment_id = ?", (env_id,))
        conn.execute("DELETE FROM graph_meta WHERE environment_id = ?", (env_id,))

        with self.assertRaises(self.graphs.NoGraph):
            self.graphs.classify_alerts(env_id)
        self.assertEqual(self.graphs.classify_alerts(other["id"])["down_services"], ["B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
