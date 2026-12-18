CREATE TABLE IF NOT EXISTS public.book_chunks (
    book_id VARCHAR(32) NOT NULL REFERENCES public.books(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    text TEXT NOT NULL,
    heading_path JSONB NOT NULL,
    page_start INTEGER,
    page_end INTEGER,
    char_start BIGINT NOT NULL,
    char_end BIGINT NOT NULL,
    page_spans JSONB NOT NULL,
    strategy_version VARCHAR(32) NOT NULL,
    PRIMARY KEY (book_id, ord)
);
