BEGIN;

ALTER TABLE public.reading_sessions
    ADD COLUMN IF NOT EXISTS parent_session_id uuid REFERENCES public.reading_sessions(id) DEFERRABLE INITIALLY DEFERRED,
    ADD COLUMN IF NOT EXISTS fork_source_session_id uuid REFERENCES public.reading_sessions(id) DEFERRABLE INITIALLY DEFERRED,
    ADD COLUMN IF NOT EXISTS fork_turn_id uuid,
    ADD COLUMN IF NOT EXISTS fork_checkpoint_id text,
    ADD COLUMN IF NOT EXISTS fork_request_key varchar(128);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.reading_sessions'::regclass AND conname = 'ck_reading_sessions_fork'
    ) THEN
        ALTER TABLE public.reading_sessions ADD CONSTRAINT ck_reading_sessions_fork CHECK (
            num_nonnulls(parent_session_id, fork_source_session_id, fork_turn_id, fork_checkpoint_id, fork_request_key) IN (0, 5)
            AND parent_session_id IS DISTINCT FROM id
            AND fork_source_session_id IS DISTINCT FROM id
        );
    END IF;
END;
$$;

CREATE UNIQUE INDEX IF NOT EXISTS ux_reading_sessions_fork_request
    ON public.reading_sessions (parent_session_id, fork_request_key);
CREATE INDEX IF NOT EXISTS ix_reading_sessions_fork_source
    ON public.reading_sessions (fork_source_session_id);

COMMIT;
