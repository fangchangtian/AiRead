CREATE SCHEMA ai_read_app;

CREATE TABLE ai_read_app.schema_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    version integer NOT NULL
);

CREATE TABLE ai_read_app.tasks (
    task_id text COLLATE "C" PRIMARY KEY,
    run_id text COLLATE "C" NOT NULL UNIQUE CHECK (run_id <> task_id),
    user_id text COLLATE "C" NOT NULL,
    task_type text NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL CHECK (idempotency_key ~ '^[!-~]{1,128}$'),
    input json NOT NULL CHECK (json_typeof(input) = 'object'),
    input_digest text NOT NULL CHECK (input_digest ~ '^[a-f0-9]{64}$'),
    workflow_identity json NOT NULL CHECK (json_typeof(workflow_identity) = 'object'),
    submission_status text NOT NULL DEFAULT 'pending'
        CHECK (submission_status IN ('pending','submitted','cancelled','blocked')),
    delivery_status text NOT NULL DEFAULT 'pending'
        CHECK (delivery_status IN ('pending','delivered','skipped','blocked')),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    cancel_requested_at timestamptz,
    delivered_at timestamptz,
    result json CHECK (json_typeof(result) = 'object'),
    stopped json CHECK (json_typeof(stopped) = 'object'),
    error_code text,
    UNIQUE (user_id, idempotency_key),
    CHECK (updated_at >= created_at),
    CHECK (cancel_requested_at BETWEEN created_at AND updated_at),
    CHECK (delivered_at BETWEEN created_at AND updated_at),
    CHECK (submission_status = 'submitted'
        OR (submission_status = 'cancelled' AND cancel_requested_at IS NOT NULL AND delivery_status = 'skipped')
        OR (submission_status IN ('pending','blocked') AND delivery_status = 'pending')),
    CHECK ((delivery_status = 'delivered') = (result IS NOT NULL)),
    CHECK ((delivery_status = 'delivered') = (delivered_at IS NOT NULL)),
    CHECK (stopped IS NULL OR (submission_status = 'submitted' AND delivery_status = 'skipped')),
    CHECK ((submission_status = 'blocked' OR delivery_status = 'blocked') = (error_code IS NOT NULL))
);

CREATE INDEX tasks_pending ON ai_read_app.tasks (created_at, task_id)
    WHERE submission_status = 'pending';

INSERT INTO ai_read_app.schema_version (version) VALUES (1);
