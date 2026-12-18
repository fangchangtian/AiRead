BEGIN;

CREATE TABLE IF NOT EXISTS public.reading_sessions (
    id uuid PRIMARY KEY,
    user_id varchar(64) NOT NULL,
    book_id text NOT NULL REFERENCES public.books(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_reading_sessions_user_book
    ON public.reading_sessions (user_id, book_id);
CREATE INDEX IF NOT EXISTS ix_reading_sessions_book
    ON public.reading_sessions (book_id);

COMMIT;
