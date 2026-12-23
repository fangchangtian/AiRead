-- Keep the exact serialized intent, including JSON numeric types.
ALTER TABLE ai_read_app.tasks
    ADD COLUMN ordering_key text COLLATE "C",
    ADD COLUMN queue_position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ADD COLUMN submission_json text,
    ADD COLUMN submission_digest text,
    ADD CHECK ((submission_json IS NULL) = (submission_digest IS NULL)),
    ADD CHECK (submission_status <> 'submitted' OR submission_json IS NOT NULL),
    ADD CHECK (submission_status <> 'cancelled' OR submission_json IS NULL);

CREATE INDEX tasks_ordered_pending ON ai_read_app.tasks (user_id, ordering_key, queue_position)
    WHERE ordering_key IS NOT NULL AND delivery_status IN ('pending','blocked');

CREATE INDEX tasks_unfinished ON ai_read_app.tasks (queue_position)
    WHERE submission_status IN ('pending','submitted') AND delivery_status = 'pending';

UPDATE ai_read_app.schema_version SET version = 2;
