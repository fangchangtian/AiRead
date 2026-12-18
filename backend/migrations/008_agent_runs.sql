BEGIN;

CREATE TABLE IF NOT EXISTS public.agent_runs (
    id uuid PRIMARY KEY,
    user_id varchar(64) NOT NULL,
    idempotency_key varchar(128) NOT NULL,
    thread_id varchar(128) NOT NULL,
    workflow varchar(64) NOT NULL,
    input jsonb NOT NULL,
    config_version varchar(64) NOT NULL,
    status varchar(16) NOT NULL CHECK (
        status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timed_out')
    ),
    attempt integer NOT NULL DEFAULT 0,
    lease_until timestamptz,
    cancel_requested_at timestamptz,
    checkpoint jsonb NOT NULL,
    checkpoint_revision integer NOT NULL DEFAULT 0,
    event_sequence bigint NOT NULL DEFAULT 0,
    result jsonb,
    error_code varchar(128),
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT uq_agent_runs_idempotency UNIQUE (user_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ix_agent_runs_dispatch
    ON public.agent_runs (workflow, status, lease_until, created_at)
    WHERE status IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS public.agent_run_events (
    run_id uuid NOT NULL REFERENCES public.agent_runs(id) ON DELETE CASCADE,
    sequence bigint NOT NULL,
    type varchar(32) NOT NULL,
    data jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, sequence)
);

COMMIT;
