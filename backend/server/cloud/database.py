"""The Postgres database: its connection pool, schema migrations, users and per-user docs."""
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from psycopg_pool import ConnectionPool

from server.store_docs import MISSING

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
MIGRATION_LOCK = 6962  # advisory lock: one process migrates at a time


def connect(url: str, max_size: int = 10) -> ConnectionPool:
    """Return an open pool of autocommit connections to `url`."""
    pool = ConnectionPool(url, min_size=1, max_size=max_size, kwargs={"autocommit": True},
                          open=True, name="autoapply")
    pool.wait(timeout=30)
    return pool


def migrate(pool: ConnectionPool) -> list[str]:
    """Apply every migrations/*.sql not applied yet, in name order; return their names."""
    applied = []
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.stem not in done:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.stem,))
                applied.append(path.stem)
    if applied:
        log.info("Applied migrations: %s", ", ".join(applied))
    return applied


class Users:
    """Which users exist, and which deleted their account."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def ids(self) -> list[str]:
        """Return the id of every user that hasn't deleted their account."""
        with self.pool.connection() as conn:
            return [row[0] for row in conn.execute(
                "SELECT id FROM users WHERE deleted_at IS NULL ORDER BY id")]

    def exists(self, user_id: str) -> bool:
        """Return True if the user has saved anything."""
        with self.pool.connection() as conn:
            return conn.execute("SELECT 1 FROM users WHERE id = %s",
                                (user_id,)).fetchone() is not None

    def is_deleted(self, user_id: str) -> bool:
        """Return True if the user deleted their account."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT deleted_at FROM users WHERE id = %s",
                               (user_id,)).fetchone()
        return row is not None and row[0] is not None

    def mark_deleted(self, user_id: str) -> None:
        """Remember that the user deleted their account (their docs are already gone)."""
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO users (id, deleted_at) VALUES (%s, now()) "
                         "ON CONFLICT (id) DO UPDATE SET deleted_at = now()", (user_id,))


class PgDocs:
    """One user's docs in the `documents` table."""

    def __init__(self, pool: ConnectionPool, user_id: str):
        self.pool = pool
        self.user_id = user_id

    @contextmanager
    def session(self) -> Iterator["_PgSession"]:
        """Open a transaction holding the user's lock; it commits when the block exits cleanly."""
        # The user's advisory lock makes a tx in any process wait for the same user's tx in another
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                         (self.user_id,))
            yield _PgSession(conn, self.user_id)

    def wipe(self) -> None:
        """Delete every doc of the user."""
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM documents WHERE user_id = %s", (self.user_id,))


class _PgSession:
    """The docs read and written in one transaction."""

    def __init__(self, conn, user_id: str):
        self.conn = conn
        self.user_id = user_id
        self.cache: dict[str, Any] = {}
        self._has_user = False

    def load(self, name: str) -> Any:
        """Return a doc as saved, or MISSING."""
        row = self.conn.execute("SELECT body FROM documents WHERE user_id = %s AND name = %s",
                                (self.user_id, name)).fetchone()
        return MISSING if row is None else row[0]

    def save(self, name: str, text: str) -> None:
        """Write one doc (and the user's row, the first time)."""
        if not self._has_user:
            self.conn.execute("INSERT INTO users (id) VALUES (%s) ON CONFLICT DO NOTHING",
                              (self.user_id,))
            self._has_user = True
        self.conn.execute(
            "INSERT INTO documents (user_id, name, body) VALUES (%s, %s, %s::jsonb) "
            "ON CONFLICT (user_id, name) DO UPDATE SET body = EXCLUDED.body, updated_at = now()",
            (self.user_id, name, text))
