CREATE TABLE {schema}.checkpoint_commits (
    run_id text NOT NULL,
    scope text NOT NULL CHECK (scope IN ('workflow','agent')),
    commit_id uuid NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    expected_revision bigint,
    attempt bigint NOT NULL,
    request_digest text NOT NULL CHECK (length(request_digest) = 64 AND request_digest ~ '^[0-9a-f]+$'),
    committed_at timestamptz NOT NULL,
    PRIMARY KEY (run_id,scope,commit_id),
    UNIQUE (run_id,scope,revision),
    FOREIGN KEY (run_id,attempt) REFERENCES {schema}.run_attempts(run_id,attempt),
    CHECK ((revision = 1 AND expected_revision IS NULL) OR
           (revision > 1 AND expected_revision IS NOT NULL AND expected_revision = revision - 1))
);

CREATE TABLE {schema}.checkpoint_heads (
    run_id text NOT NULL,
    scope text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    commit_id uuid NOT NULL,
    attempt bigint NOT NULL,
    payload_format text NOT NULL,
    payload_version text NOT NULL,
    payload bytea NOT NULL,
    content_digest text NOT NULL CHECK (length(content_digest) = 64 AND content_digest ~ '^[0-9a-f]+$'),
    committed_at timestamptz NOT NULL,
    PRIMARY KEY (run_id,scope),
    FOREIGN KEY (run_id,scope,commit_id)
        REFERENCES {schema}.checkpoint_commits(run_id,scope,commit_id),
    FOREIGN KEY (run_id,attempt) REFERENCES {schema}.run_attempts(run_id,attempt)
);
