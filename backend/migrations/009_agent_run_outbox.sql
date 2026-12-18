BEGIN;

CREATE TABLE IF NOT EXISTS public.agent_run_outbox (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES public.agent_runs(id) ON DELETE CASCADE,
    generation integer NOT NULL CHECK (generation >= 0),
    publish_attempts integer NOT NULL DEFAULT 0 CHECK (publish_attempts >= 0),
    available_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_agent_run_outbox_generation UNIQUE (run_id, generation)
);

CREATE INDEX IF NOT EXISTS ix_agent_run_outbox_ready
    ON public.agent_run_outbox (available_at, id)
    WHERE published_at IS NULL;

COMMIT;
