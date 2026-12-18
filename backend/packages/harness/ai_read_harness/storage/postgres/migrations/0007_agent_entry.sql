-- A NULL evidence value is a consumed entry. Never backfill historical Runs.
CREATE TABLE {schema}.agent_entries (
    run_id text PRIMARY KEY REFERENCES {schema}.runs(run_id),
    evidence json CHECK (evidence IS NULL OR
        (json_typeof(evidence) = 'object' AND (evidence->>'run_id') IS NOT DISTINCT FROM run_id))
);
