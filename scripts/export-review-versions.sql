-- Run with psql -XqAt -v project_id=... on a frozen GitLab CE 19.6.2 snapshot.
-- Only the temporary merge-head diff (type 2) is absent from the Versions API.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH versions AS (
    SELECT m.id::text || ':' || d.id::text AS identity,
           d.project_id, d.diff_type
    FROM merge_requests m
    JOIN merge_request_diffs d ON d.merge_request_id = m.id
    WHERE m.target_project_id = :'project_id'::bigint
      AND d.diff_type IS DISTINCT FROM 2
)
SELECT json_build_object(
    'records', count(*),
    'identities_sha256', encode(sha256(convert_to(coalesce(
        string_agg(identity || E'\n', '' ORDER BY identity COLLATE "C"), ''
    ), 'UTF8')), 'hex')
) AS inventory
FROM versions
-- A missing project, an unknown diff type or a broken parent must not look
-- like an empty inventory. \gset requires exactly one result row.
HAVING EXISTS (SELECT FROM projects WHERE id = :'project_id'::bigint)
   AND count(*) FILTER (WHERE diff_type IS DISTINCT FROM 1
                         OR project_id IS DISTINCT FROM :'project_id'::bigint) = 0
   AND count(*) = (
       SELECT count(*) FROM merge_request_diffs
       WHERE project_id = :'project_id'::bigint AND diff_type IS DISTINCT FROM 2
   )
\gset
COMMIT;
\echo :inventory
