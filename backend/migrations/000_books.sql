BEGIN;

CREATE TABLE IF NOT EXISTS public.books (
    id varchar(32) PRIMARY KEY,
    title varchar(200) NOT NULL,
    author varchar(100),
    file_name varchar(255) NOT NULL,
    file_size bigint NOT NULL,
    file_sha256 varchar(64) NOT NULL,
    file_mime varchar(100) NOT NULL,
    storage_path text,
    status varchar(30) NOT NULL DEFAULT 'draft',
    metadata jsonb,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_books_status ON public.books (status);

COMMIT;
