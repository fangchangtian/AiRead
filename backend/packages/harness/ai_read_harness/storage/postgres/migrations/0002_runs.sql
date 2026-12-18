CREATE TABLE {schema}.runs (
    run_id text PRIMARY KEY,
    workflow_name text NOT NULL,
    workflow_version text NOT NULL,
    status text NOT NULL CHECK (status IN
        ('queued', 'running', 'completed', 'failed', 'cancelled', 'timed_out')),
    last_attempt bigint NOT NULL DEFAULT 0 CHECK (last_attempt >= 0),
    created_at timestamptz NOT NULL,
    started_at timestamptz,
    ended_at timestamptz,
    effective_timeout_seconds double precision CHECK (
        effective_timeout_seconds > 0 AND effective_timeout_seconds < 'Infinity'::float8),
    deadline_at timestamptz,
    cancel_requested_at timestamptz,
    failure_code text,
    failure_message text,
    CHECK ((last_attempt > 0) = (started_at IS NOT NULL)),
    CHECK (status <> 'queued' OR last_attempt = 0),
    CHECK (status NOT IN ('running', 'completed', 'timed_out') OR last_attempt > 0),
    CHECK ((status IN ('queued', 'running')) = (ended_at IS NULL)),
    CHECK ((status = 'failed') = (failure_code IS NOT NULL)),
    CHECK ((failure_code IS NULL) = (failure_message IS NULL)),
    CHECK ((deadline_at IS NOT NULL) =
           (started_at IS NOT NULL AND effective_timeout_seconds IS NOT NULL)),
    CHECK (deadline_at > started_at),
    CHECK (started_at >= created_at),
    CHECK (ended_at >= COALESCE(started_at, created_at)),
    CHECK (cancel_requested_at >= COALESCE(started_at, created_at))
);

CREATE TABLE {schema}.run_attempts (
    run_id text NOT NULL REFERENCES {schema}.runs(run_id),
    attempt bigint NOT NULL CHECK (attempt > 0),
    worker_id text,
    started_at timestamptz NOT NULL,
    ownership_id uuid,
    lease_until timestamptz,
    ended_at timestamptz,
    outcome text CHECK (outcome IN
        ('finished', 'ownership_lost', 'released', 'execution_failed', 'terminated')),
    error_code text,
    PRIMARY KEY (run_id, attempt),
    CHECK ((ended_at IS NULL) = (ownership_id IS NOT NULL)),
    CHECK ((ended_at IS NULL) = (lease_until IS NOT NULL)),
    CHECK ((ended_at IS NULL) = (outcome IS NULL)),
    CHECK (ended_at IS NOT NULL OR error_code IS NULL),
    CHECK (lease_until > started_at),
    CHECK (ended_at >= started_at)
);

CREATE UNIQUE INDEX one_open_attempt_per_run
    ON {schema}.run_attempts (run_id) WHERE ended_at IS NULL;
