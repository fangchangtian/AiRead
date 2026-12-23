CREATE TABLE ai_read_app.guests (
    token_hash text PRIMARY KEY,
    user_id text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '7 days')
);
CREATE TABLE ai_read_app.model_budget (
    day date PRIMARY KEY,
    reserved_fen bigint NOT NULL CHECK (reserved_fen > 0),
    calls bigint NOT NULL DEFAULT 1
);
CREATE INDEX task_guest_usage ON ai_read_app.tasks(user_id, task_type, created_at);
UPDATE ai_read_app.schema_version SET version=9;
