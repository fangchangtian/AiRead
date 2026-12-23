ALTER TABLE ai_read_app.reading_sessions
    ADD COLUMN title text NOT NULL DEFAULT '',
    ADD COLUMN archived boolean NOT NULL DEFAULT false;

CREATE TABLE ai_read_app.highlights (
    id text PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL,
    book_id text NOT NULL,
    version_id text NOT NULL,
    start_pos integer NOT NULL CHECK(start_pos >= 0),
    end_pos integer NOT NULL CHECK(end_pos > start_pos),
    comment text NOT NULL,
    FOREIGN KEY(user_id, book_id) REFERENCES ai_read_app.books(user_id,book_id),
    FOREIGN KEY(book_id, version_id) REFERENCES ai_read_app.book_versions
);
CREATE INDEX highlight_owner ON ai_read_app.highlights(user_id,book_id,version_id);
UPDATE ai_read_app.schema_version SET version=8;
