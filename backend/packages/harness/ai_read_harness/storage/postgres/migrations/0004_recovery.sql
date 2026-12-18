CREATE TABLE {schema}.workflow_inputs (
    run_id text PRIMARY KEY REFERENCES {schema}.runs(run_id),
    snapshot json NOT NULL CHECK (json_typeof(snapshot) = 'object'),
    CHECK ((snapshot->>'run_id') IS NOT DISTINCT FROM run_id)
);

CREATE TABLE {schema}.agent_recovery_snapshots (
    run_id text PRIMARY KEY REFERENCES {schema}.runs(run_id),
    snapshot json NOT NULL CHECK (json_typeof(snapshot) = 'object'),
    CHECK ((snapshot->>'run_id') IS NOT DISTINCT FROM run_id)
);
