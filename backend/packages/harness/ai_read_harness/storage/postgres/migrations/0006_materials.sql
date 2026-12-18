CREATE TABLE {schema}.material_snapshots (
    run_id text NOT NULL,
    model_step bigint CHECK (model_step > 0),
    provider_name text NOT NULL,
    provider_input_fingerprint text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('snapshot','versioned')),
    provider_version text NOT NULL,
    schema_version integer NOT NULL CHECK (schema_version=2),
    payload json NOT NULL CHECK (json_typeof(payload)='object'),
    content_digest text NOT NULL,
    snapshot_digest text NOT NULL,
    created_by_attempt bigint NOT NULL,
    created_at timestamptz NOT NULL,
    FOREIGN KEY (run_id,created_by_attempt) REFERENCES {schema}.run_attempts(run_id,attempt)
);
CREATE UNIQUE INDEX material_position ON {schema}.material_snapshots
    (run_id,provider_name,COALESCE(model_step,0));
