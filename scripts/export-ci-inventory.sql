-- Run independently of the nested history export on the same frozen CE 19.6.2 checkpoint.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH identities(kind, identity) AS (
    SELECT 'pipelines', partition_id || ':' || id || ':' || iid || ':' || sha
    FROM p_ci_pipelines WHERE project_id = :'project_id'::bigint
    UNION ALL
    SELECT CASE WHEN type = 'Ci::Bridge' THEN 'bridges' ELSE 'builds' END,
           partition_id || ':' || commit_id || ':' || id || ':' || type
    FROM p_ci_builds WHERE project_id = :'project_id'::bigint
    UNION ALL
    SELECT 'artifacts', partition_id || ':' || job_id || ':' || id || ':' || file_type
    FROM p_ci_job_artifacts WHERE project_id = :'project_id'::bigint
), totals AS (
    SELECT kind, count(*) AS records, count(identity) AS complete,
           encode(sha256(convert_to(string_agg(identity || E'\n', '' ORDER BY identity COLLATE "C"), 'UTF8')), 'hex') AS digest
    FROM identities GROUP BY kind
)
SELECT json_build_object(
    'version', 1, 'project_id', :'project_id'::bigint,
    'groups', coalesce(json_object_agg(kind, json_build_object('records', records, 'sha256', digest)), '{}'::json)
) AS inventory
FROM totals
HAVING EXISTS (SELECT FROM projects WHERE id = :'project_id'::bigint)
   AND NOT EXISTS (SELECT FROM totals WHERE records <> complete)
\gset
COMMIT;
\echo :inventory
