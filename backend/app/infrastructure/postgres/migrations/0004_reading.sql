ALTER TABLE ai_read_app.books ADD UNIQUE(user_id,book_id);

CREATE TABLE ai_read_app.reading_sessions (
    session_id text PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL,
    book_id text NOT NULL,
    parent_session_id text,
    fork_turn_id text,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    request_key text COLLATE "C" NOT NULL,
    command_digest text NOT NULL,
    UNIQUE(user_id,request_key),
    UNIQUE(user_id,book_id,session_id),
    FOREIGN KEY(user_id,book_id) REFERENCES ai_read_app.books(user_id,book_id),
    FOREIGN KEY(user_id,book_id,parent_session_id)
        REFERENCES ai_read_app.reading_sessions(user_id,book_id,session_id),
    CHECK(parent_session_id IS NOT NULL OR fork_turn_id IS NULL),
    CHECK(parent_session_id IS DISTINCT FROM session_id)
);

CREATE TABLE ai_read_app.reading_turns (
    turn_id text PRIMARY KEY,
    task_id text NOT NULL UNIQUE REFERENCES ai_read_app.tasks,
    user_id text COLLATE "C" NOT NULL,
    book_id text NOT NULL,
    session_id text NOT NULL,
    version_id text NOT NULL,
    question text NOT NULL,
    position jsonb,
    selection jsonb,
    answer text NOT NULL CHECK(length(answer)>0),
    delivered_at timestamptz NOT NULL,
    ordinal bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    UNIQUE(user_id,book_id,turn_id),
    FOREIGN KEY(user_id,book_id,session_id)
        REFERENCES ai_read_app.reading_sessions(user_id,book_id,session_id),
    FOREIGN KEY(book_id,version_id) REFERENCES ai_read_app.book_versions
);
CREATE INDEX reading_turn_order ON ai_read_app.reading_turns(session_id,ordinal);
ALTER TABLE ai_read_app.reading_sessions ADD FOREIGN KEY(user_id,book_id,fork_turn_id)
    REFERENCES ai_read_app.reading_turns(user_id,book_id,turn_id);

CREATE TABLE ai_read_app.reading_progress (
    user_id text COLLATE "C" NOT NULL,
    book_id text NOT NULL,
    version_id text NOT NULL,
    offset_chars integer NOT NULL CHECK(offset_chars>=0),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY(user_id,book_id),
    FOREIGN KEY(user_id,book_id) REFERENCES ai_read_app.books(user_id,book_id),
    FOREIGN KEY(book_id,version_id) REFERENCES ai_read_app.book_versions
);
UPDATE ai_read_app.schema_version SET version=4;
