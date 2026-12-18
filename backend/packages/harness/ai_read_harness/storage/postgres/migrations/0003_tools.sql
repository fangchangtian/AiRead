ALTER TABLE {schema}.runs ADD COLUMN max_parallel_tools smallint
    CHECK (max_parallel_tools BETWEEN 1 AND 3);

CREATE TABLE {schema}.tool_executions (
    execution_id uuid PRIMARY KEY,
    run_id text NOT NULL REFERENCES {schema}.runs(run_id),
    call_id varchar(128) NOT NULL,
    decision_id text,
    step bigint CHECK (step > 0),
    call_index bigint CHECK (call_index >= 0),
    tool_name varchar(64) NOT NULL,
    arguments json NOT NULL CHECK (json_typeof(arguments) = 'object'),
    idempotency_key text NOT NULL,
    retry_policy text NOT NULL CHECK (retry_policy IN ('safe','idempotent','verify_first','never')),
    status text NOT NULL CHECK (status IN
        ('pending','running','retrying','succeeded','failed','unknown','cancelled')),
    result json,
    error_code text,
    created_at timestamptz NOT NULL,
    completed_at timestamptz,
    UNIQUE (run_id, call_id),
    UNIQUE (run_id, execution_id),
    CHECK (num_nonnulls(decision_id, step, call_index) IN (0, 3)),
    CHECK ((status IN ('succeeded','failed','cancelled')) = (completed_at IS NOT NULL)),
    CHECK (completed_at >= created_at),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK ((status = 'succeeded') = (result IS NOT NULL)),
    CHECK (status <> 'retrying' OR retry_policy <> 'never')
);

CREATE INDEX unresolved_tool_calls ON {schema}.tool_executions (run_id, status)
    WHERE status IN ('pending','running','retrying','unknown');

CREATE TABLE {schema}.tool_execution_attempts (
    attempt_id uuid PRIMARY KEY,
    execution_id uuid NOT NULL,
    run_id text NOT NULL,
    run_attempt bigint NOT NULL,
    attempt_no bigint NOT NULL CHECK (attempt_no > 0),
    status text NOT NULL CHECK (status IN
        ('running','succeeded','failed','timed_out','unknown','cancelled')),
    error_code text,
    error_message varchar(512),
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    UNIQUE (execution_id, attempt_no),
    FOREIGN KEY (run_id, execution_id) REFERENCES {schema}.tool_executions(run_id, execution_id),
    FOREIGN KEY (run_id, run_attempt) REFERENCES {schema}.run_attempts(run_id, attempt),
    CHECK (finished_at >= started_at),
    CHECK (status = 'unknown' OR (status = 'running') = (finished_at IS NULL)),
    CHECK (status NOT IN ('running','succeeded') OR (error_code IS NULL AND error_message IS NULL)),
    CHECK (status NOT IN ('failed','timed_out') OR error_code IS NOT NULL)
);

CREATE UNIQUE INDEX one_running_tool_attempt ON {schema}.tool_execution_attempts (execution_id)
    WHERE status = 'running';
