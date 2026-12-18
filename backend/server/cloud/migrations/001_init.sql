-- Users, their JSON docs, the worker fleet, and one row per dispatched run (for timings).
CREATE TABLE users (
    id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz
);

CREATE TABLE documents (
    user_id text NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    name text NOT NULL,
    body jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, name)
);

CREATE TABLE workers (
    id text PRIMARY KEY,
    address text NOT NULL,
    state text NOT NULL,
    user_id text,
    job_id text,
    started_at timestamptz NOT NULL DEFAULT now(),
    heartbeat_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE runs (
    id text PRIMARY KEY,
    user_id text NOT NULL,
    job_id text NOT NULL,
    kind text NOT NULL,
    worker_id text,
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    outcome text
);

CREATE INDEX runs_enqueued_at ON runs (enqueued_at);
