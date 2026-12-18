-- Run as the owner of migration 013 in AI_read. Adjust the quoted role for other deployments.
BEGIN;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    public.reading_notes, public.reading_note_drafts TO "AI_read";
GRANT SELECT, INSERT ON TABLE public.reading_note_units TO "AI_read";
-- The cleanup worker claims rows with SELECT FOR UPDATE SKIP LOCKED.
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.reading_note_cleanup TO "AI_read";
GRANT SELECT ON TABLE public.reading_note_sources TO "AI_read";
GRANT EXECUTE ON FUNCTION public.queue_note_cleanup() TO "AI_read";

COMMIT;
