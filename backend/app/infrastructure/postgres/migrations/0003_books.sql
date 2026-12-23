CREATE TABLE ai_read_app.books (
    book_id text PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL,
    filename text NOT NULL,
    title text NOT NULL,
    format text NOT NULL,
    digest text NOT NULL,
    source bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    version_id text,
    index_id text,
    UNIQUE(user_id, digest),
    CHECK ((version_id IS NULL) = (index_id IS NULL))
);
CREATE TABLE ai_read_app.book_versions (
    book_id text REFERENCES ai_read_app.books,
    version_id text NOT NULL,
    body text NOT NULL,
    pages integer[] NOT NULL,
    chapters jsonb NOT NULL,
    published boolean NOT NULL DEFAULT false,
    PRIMARY KEY(book_id, version_id)
);
CREATE TABLE ai_read_app.book_indexes (
    book_id text NOT NULL,
    version_id text NOT NULL,
    index_id text NOT NULL,
    recipe text NOT NULL,
    chunks bytea NOT NULL,
    PRIMARY KEY(book_id,version_id,index_id),
    FOREIGN KEY(book_id,version_id) REFERENCES ai_read_app.book_versions
);
ALTER TABLE ai_read_app.books ADD FOREIGN KEY(book_id,version_id,index_id)
    REFERENCES ai_read_app.book_indexes;
UPDATE ai_read_app.schema_version SET version = 3;
