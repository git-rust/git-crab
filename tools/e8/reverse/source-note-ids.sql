-- Check the shared SQLx 323 allocator after migrations 360 and 382 on a
-- frozen GitCrab copy. This does not authorize restoring any note into CE.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp, public;
DO $$
DECLARE
    problem text;
BEGIN
    WITH notes(rest_id,graphql_id) AS (
        SELECT id,coalesce(legacy_graphql_id,id) FROM review_comments
        UNION ALL SELECT id,id FROM issue_notes
        UNION ALL SELECT id,id FROM wiki_notes
        UNION ALL SELECT id,id FROM issue_edit_events
        UNION ALL SELECT id,id FROM issue_design_notes
        UNION ALL SELECT id,id FROM issue_review_mentions
    )
    SELECT CASE
        WHEN EXISTS (SELECT FROM notes WHERE rest_id IS NULL OR rest_id<=0 OR graphql_id<=0)
            THEN '323 invalid note ID'
        WHEN EXISTS (SELECT FROM notes GROUP BY graphql_id HAVING count(*)>1)
            THEN '323 ambiguous GraphQL note ID'
        WHEN seqincrement<>1 OR seqcache<>1 OR seqcycle
            OR last_value::numeric+is_called::int NOT BETWEEN 1 AND seqmax
            THEN '323 invalid or exhausted note sequence'
        WHEN last_value-(NOT is_called)::int < (SELECT max(greatest(rest_id,graphql_id)) FROM notes)
            THEN '323 note sequence behind assigned IDs'
        WHEN EXISTS (SELECT FROM review_comments WHERE legacy_graphql_id IS NOT NULL)
            THEN '323 legacy GraphQL alias requires mapping'
    END INTO STRICT problem
    FROM issue_notes_id_seq JOIN pg_sequence ON seqrelid='issue_notes_id_seq'::regclass;
    IF problem IS NOT NULL THEN RAISE EXCEPTION '%', problem; END IF;
END $$;
-- Deletion preserves the allocator position. A swap between note types can
-- also preserve that position and every row count. Compare the ID owners.
WITH ids(kind,id) AS (
    SELECT 'review',id FROM review_comments
    UNION ALL SELECT 'issue',id FROM issue_notes
    UNION ALL SELECT 'wiki',id FROM wiki_notes
    UNION ALL SELECT 'edit',id FROM issue_edit_events
    UNION ALL SELECT 'design',id FROM issue_design_notes
    UNION ALL SELECT 'mention',id FROM issue_review_mentions
)
SELECT (SELECT last_value-(NOT is_called)::int FROM issue_notes_id_seq) AS reserved_through,
       count(*),encode(sha256(convert_to(coalesce(string_agg(kind||':'||id,
           E'\n' ORDER BY kind COLLATE "C",id),''),'UTF8')),'hex')
FROM ids;
COMMIT;
