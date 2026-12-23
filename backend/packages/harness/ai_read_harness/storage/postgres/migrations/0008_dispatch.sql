-- Existing Runs remain direct. The success fact and its output share one row.
ALTER TABLE {schema}.runs
    ADD COLUMN dispatch_mode text NOT NULL DEFAULT 'direct'
        CHECK (dispatch_mode IN ('direct', 'scheduled')),
    ADD COLUMN output_codec_version text,
    ADD COLUMN output_snapshot json,
    ADD CHECK (dispatch_mode <> 'scheduled' OR output_codec_version IS NOT NULL),
    ADD CHECK ((output_snapshot IS NOT NULL) =
        (status = 'completed' AND output_codec_version IS NOT NULL)),
    ADD CHECK (output_snapshot IS NULL OR (
        json_typeof(output_snapshot) = 'object' AND
        (output_snapshot->>'run_id') IS NOT DISTINCT FROM run_id AND
        (output_snapshot->>'attempt') IS NOT DISTINCT FROM last_attempt::text AND
        (output_snapshot->>'codec_version') IS NOT DISTINCT FROM output_codec_version));

CREATE INDEX runs_scheduled_pending ON {schema}.runs (run_id)
    WHERE dispatch_mode = 'scheduled' AND status IN ('queued', 'running');
