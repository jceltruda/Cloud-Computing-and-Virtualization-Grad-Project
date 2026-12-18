"""The worker fleet (who is alive, where, doing what) and the run log, both in Postgres."""
from dataclasses import dataclass

from psycopg_pool import ConnectionPool

IDLE, RUNNING, HOLDING, STOPPING = "idle", "running", "holding", "stopping"
BUSY_STATES = (RUNNING, HOLDING)


@dataclass
class DeadWorker:
    """A worker that stopped sending heartbeats, and the job it had."""

    id: str
    user_id: str | None
    job_id: str | None


@dataclass
class StaleRun:
    """A run that was queued long ago and no worker has started."""

    id: str
    user_id: str
    job_id: str
    kind: str


class Fleet:
    """The `workers` table: each worker's address, state and heartbeat."""

    def __init__(self, pool: ConnectionPool, dead_after_s: int):
        self.pool = pool
        self.dead_after_s = dead_after_s

    def register(self, worker_id: str, address: str) -> None:
        """Add (or reset) a worker, idle."""
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO workers (id, address, state) VALUES (%s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET address = EXCLUDED.address, state = EXCLUDED.state,"
                " user_id = NULL, job_id = NULL, heartbeat_at = now()",
                (worker_id, address, IDLE))

    def set_state(self, worker_id: str, state: str, user_id: str | None = None,
                  job_id: str | None = None) -> None:
        """Record what the worker does now; counts as a heartbeat."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE workers SET state = %s, user_id = %s, job_id = %s, "
                         "heartbeat_at = now() WHERE id = %s", (state, user_id, job_id, worker_id))

    def heartbeat(self, worker_id: str) -> None:
        """Say the worker is still alive."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE workers SET heartbeat_at = now() WHERE id = %s", (worker_id,))

    def remove(self, worker_id: str) -> None:
        """Forget a worker."""
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM workers WHERE id = %s", (worker_id,))

    def address(self, worker_id: str | None) -> str | None:
        """Return where a live worker listens, or None if it is gone."""
        if not worker_id:
            return None
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT address FROM workers WHERE id = %s AND state <> %s AND "
                "heartbeat_at > now() - make_interval(secs => %s)",
                (worker_id, STOPPING, self.dead_after_s)).fetchone()
        return row[0] if row else None

    def is_alive(self, worker_id: str | None) -> bool:
        """Return True if the worker still sends heartbeats."""
        if not worker_id:
            return False
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM workers WHERE id = %s AND "
                "heartbeat_at > now() - make_interval(secs => %s)",
                (worker_id, self.dead_after_s)).fetchone() is not None

    def counts(self) -> dict[str, int]:
        """Return how many live workers are in each state."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT state, count(*) FROM workers WHERE "
                "heartbeat_at > now() - make_interval(secs => %s) GROUP BY state",
                (self.dead_after_s,)).fetchall()
        return dict(rows)

    def dead(self) -> list[DeadWorker]:
        """Return the workers that stopped sending heartbeats."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, user_id, job_id FROM workers WHERE "
                "heartbeat_at <= now() - make_interval(secs => %s)",
                (self.dead_after_s,)).fetchall()
        return [DeadWorker(*row) for row in rows]


class RunLog:
    """The `runs` table: when each run was queued, started and finished, and how it ended."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def queued(self, run_id: str, user_id: str, job_id: str, kind: str) -> None:
        """Record a run sent to the queue."""
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO runs (id, user_id, job_id, kind) VALUES (%s, %s, %s, %s) "
                         "ON CONFLICT (id) DO NOTHING", (run_id, user_id, job_id, kind))

    def started(self, run_id: str, worker_id: str) -> None:
        """Record that a worker started the run."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET started_at = now(), worker_id = %s WHERE id = %s",
                         (worker_id, run_id))

    def finished(self, run_id: str, outcome: str) -> None:
        """Record how the run ended (only the first time)."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE runs SET finished_at = now(), outcome = %s "
                         "WHERE id = %s AND finished_at IS NULL", (outcome, run_id))

    def waiting(self) -> int:
        """Return how many runs are queued and no worker has taken yet."""
        with self.pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM runs WHERE started_at IS NULL AND "
                                "finished_at IS NULL").fetchone()[0]

    def stale(self, older_than_s: int) -> list[StaleRun]:
        """Return runs queued over `older_than_s` ago that no worker started or ended."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, user_id, job_id, kind FROM runs WHERE started_at IS NULL AND "
                "finished_at IS NULL AND enqueued_at < now() - make_interval(secs => %s)",
                (older_than_s,)).fetchall()
        return [StaleRun(*row) for row in rows]
