CREATE TABLE IF NOT EXISTS public.book_parsed_texts (
    book_id TEXT PRIMARY KEY REFERENCES public.books(id) ON DELETE CASCADE,
    job_id VARCHAR(32) NOT NULL,
    parser VARCHAR(32) NOT NULL,
    page_count INTEGER,
    text TEXT NOT NULL
);
