-- Run this entry point with psql from a new, dedicated application database.
-- Do not use --single-transaction: migration 006 creates its index concurrently.
\set ON_ERROR_STOP on
\set AUTOCOMMIT on

\ir 000_books.sql
\ir 001_books_jobs.sql
\ir 002_book_chunks.sql
\ir 003_book_id_sequence.sql
\ir 004_user_book_ids.sql
\ir 005_book_parsed_texts.sql
\ir 006_book_chunks_pg_trgm.sql

-- PostgreSQL can leave an invalid index after an interrupted concurrent build.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_index
        WHERE indexrelid = to_regclass('public.book_chunks_text_trgm_idx')
          AND indisvalid
    ) THEN
        RAISE EXCEPTION 'book_chunks_text_trgm_idx is missing or invalid'
            USING HINT = 'Check the index and follow the recovery instructions in backend/README.md.';
    END IF;
END;
$$;

\ir 007_reading_sessions.sql
\ir 008_agent_runs.sql
\ir 009_agent_run_outbox.sql
\ir 010_reading_memory.sql
\ir 011_reading_session_branches.sql
\ir 012_reading_session_management.sql
\ir 013_reading_notes.sql
