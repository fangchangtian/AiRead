BEGIN;

CREATE TABLE IF NOT EXISTS public.reading_memory (
    session_id uuid PRIMARY KEY REFERENCES public.reading_sessions(id) ON DELETE CASCADE,
    book_id text NOT NULL,
    index_updated_at timestamptz NOT NULL,
    index_job_id text,
    revision uuid NOT NULL,
    covered_turn_count integer NOT NULL CHECK (covered_turn_count > 0),
    covered_through_turn_id uuid NOT NULL,
    prefix_digest text NOT NULL,
    schema_version integer NOT NULL,
    policy_version text NOT NULL,
    summary jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
