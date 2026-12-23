ALTER TABLE ai_read_app.reading_turns
    ADD COLUMN citations jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(citations)='array'),
    ADD COLUMN citation_warnings jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(citation_warnings)='array');
UPDATE ai_read_app.schema_version SET version=6;
