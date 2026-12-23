-- The immutable position records the exact exclusive upper bound for protected turns.
ALTER TABLE ai_read_app.reading_turns
    ADD COLUMN reading_scope text NOT NULL DEFAULT 'FULL_BOOK',
    ADD CONSTRAINT reading_scope_valid CHECK (
        reading_scope = 'FULL_BOOK' OR
        (reading_scope = 'UP_TO_POSITION' AND position IS NOT NULL
         AND position ? 'start' AND (selection IS NULL OR
             (selection->>'end')::integer <= (position->>'start')::integer))
    );
UPDATE ai_read_app.schema_version SET version=5;
