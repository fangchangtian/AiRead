-- Run with autocommit. CREATE INDEX CONCURRENTLY cannot run inside BEGIN.
-- If a previous build was interrupted, inspect pg_index.indisvalid and drop
-- any invalid index with this name before retrying.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX CONCURRENTLY IF NOT EXISTS book_chunks_text_trgm_idx
    ON public.book_chunks USING gin (text gin_trgm_ops);
