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
-- Moving two notes between their parents can preserve every count, ID and
-- allocator position. Include the parent keys only in the private digest.
WITH ids(kind,id,parent) AS (
    SELECT 'review',id,jsonb_build_array(review_id) FROM review_comments
    UNION ALL SELECT 'issue',id,jsonb_build_array(issue_id) FROM issue_notes
    UNION ALL SELECT 'wiki',id,jsonb_build_array(project_id,page_id) FROM wiki_notes
    UNION ALL SELECT 'edit',id,jsonb_build_array(issue_id) FROM issue_edit_events
    UNION ALL SELECT 'design',id,jsonb_build_array(discussion_id) FROM issue_design_notes
    UNION ALL SELECT 'mention',id,jsonb_build_array(issue_id,review_id) FROM issue_review_mentions
)
SELECT (SELECT last_value-(NOT is_called)::int FROM issue_notes_id_seq) AS reserved_through,
       count(*),encode(sha256(convert_to(coalesce(string_agg(kind||':'||id||':'||parent::text,
           E'\n' ORDER BY kind COLLATE "C",id),''),'UTF8')),'hex')
FROM ids;
COMMIT;
