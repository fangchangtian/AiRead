ALTER TABLE public.reading_sessions
    ADD COLUMN IF NOT EXISTS title varchar(100),
    ADD COLUMN IF NOT EXISTS archived_at timestamptz;
