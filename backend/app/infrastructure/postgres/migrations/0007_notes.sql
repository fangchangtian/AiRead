CREATE TABLE ai_read_app.notebooks (
    id text PRIMARY KEY,
    user_id text COLLATE "C" NOT NULL,
    book_id text NOT NULL,
    kind text NOT NULL CHECK(kind IN ('note','draft')),
    source_key text,
    revision integer NOT NULL DEFAULT 1 CHECK (revision>0),
    content jsonb NOT NULL CHECK(jsonb_typeof(content)='object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted boolean NOT NULL DEFAULT false,
    UNIQUE(user_id,book_id,kind,source_key)
);
CREATE INDEX notebooks_listing ON ai_read_app.notebooks(user_id,book_id,kind,deleted,created_at DESC);
CREATE TABLE ai_read_app.task_notes (
    task_id text PRIMARY KEY REFERENCES ai_read_app.tasks,
    snapshots jsonb NOT NULL CHECK(jsonb_typeof(snapshots)='array')
);
ALTER TABLE ai_read_app.reading_turns
    ADD COLUMN note_ids jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN note_revisions jsonb NOT NULL DEFAULT '{}';
UPDATE ai_read_app.schema_version SET version=7;
