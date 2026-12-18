BEGIN;

CREATE TABLE IF NOT EXISTS reading_notes (
    id uuid PRIMARY KEY,
    user_id varchar(64) NOT NULL,
    book_id text NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    session_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    snapshot jsonb NOT NULL,
    comment text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    revision uuid NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ready','failed')),
    attempts int NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(),
    failure text,
    UNIQUE(user_id,book_id,session_id,turn_id)
);
CREATE INDEX IF NOT EXISTS ix_notes_pending ON reading_notes(retry_at) WHERE state <> 'ready';

CREATE TABLE IF NOT EXISTS reading_note_units (
    id uuid PRIMARY KEY,
    note_id uuid NOT NULL REFERENCES reading_notes(id) ON DELETE CASCADE,
    position int NOT NULL,
    question text NOT NULL,
    answer text NOT NULL,
    start_offset int NOT NULL,
    end_offset int NOT NULL,
    citations text[] NOT NULL,
    UNIQUE(note_id,position)
);

ALTER TABLE reading_note_units ADD COLUMN IF NOT EXISTS inferred boolean NOT NULL DEFAULT false;

-- The immutable turn holds ordered candidates and verified citations once.
CREATE OR REPLACE VIEW reading_note_sources AS
SELECT n.id AS note_id, NULL::uuid AS unit_id, 'candidate' AS kind, c.rank, c.source
FROM reading_notes n CROSS JOIN LATERAL jsonb_array_elements(n.snapshot->'candidates')
WITH ORDINALITY AS c(source, rank)
UNION ALL
SELECT n.id, u.id, 'cited', NULL, c.source
FROM reading_notes n CROSS JOIN LATERAL jsonb_array_elements(n.snapshot#>'{citation_check,citations}') c(source)
LEFT JOIN reading_note_units u ON u.note_id=n.id AND c.source->>'citation_id'=ANY(u.citations);

CREATE TABLE IF NOT EXISTS reading_note_cleanup (
    revision uuid PRIMARY KEY
);
CREATE OR REPLACE FUNCTION queue_note_cleanup() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO reading_note_cleanup VALUES (OLD.revision) ON CONFLICT DO NOTHING;
    RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS note_cleanup ON reading_notes;
CREATE TRIGGER note_cleanup AFTER DELETE OR UPDATE OF revision ON reading_notes
FOR EACH ROW EXECUTE FUNCTION queue_note_cleanup();

CREATE TABLE IF NOT EXISTS reading_note_drafts (
    user_id varchar(64) NOT NULL,
    book_id text NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapters jsonb NOT NULL,
    PRIMARY KEY(user_id,book_id)
);
COMMIT;
