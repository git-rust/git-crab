-- SQLx 327 uses bigint. CE operations_user_lists.iid uses integer.
-- Inspect a frozen GitCrab copy without changing the replay allowlist.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, pg_temp, public;
DO $$
BEGIN
    IF EXISTS (SELECT FROM feature_flag_user_lists WHERE iid IS NULL OR iid NOT BETWEEN 1 AND 2147483647) THEN
        RAISE EXCEPTION '327 list IID outside the positive CE integer range';
    END IF;
    IF EXISTS (SELECT FROM feature_flag_user_list_counters WHERE last_iid IS NULL OR last_iid<1) THEN
        RAISE EXCEPTION '327 invalid retained project list counter';
    END IF;
    -- The counter survives deletion. Compare before adding one to avoid bigint overflow.
    IF EXISTS (SELECT FROM feature_flag_user_list_counters WHERE last_iid>=2147483647) THEN
        RAISE EXCEPTION '327 next list IID exceeds the CE integer range';
    END IF;
    IF EXISTS (SELECT FROM feature_flag_user_lists l LEFT JOIN feature_flag_user_list_counters c
               USING(project_id) WHERE c.last_iid IS NULL OR c.last_iid<l.iid) THEN
        RAISE EXCEPTION '327 missing or stale project list counter';
    END IF;
    IF EXISTS (SELECT FROM feature_flag_user_list_counters c
               LEFT JOIN projects p ON p.id=c.project_id WHERE p.id IS NULL) THEN
        RAISE EXCEPTION '327 missing list counter project';
    END IF;
END $$;
-- Compare the exact allocation state on both copies without returning project IDs.
SELECT count(*),encode(sha256(convert_to(coalesce(jsonb_agg(
    jsonb_build_array(c.project_id,c.last_iid,l.iid) ORDER BY c.project_id,l.iid),'[]')::text,'UTF8')),'hex')
FROM feature_flag_user_list_counters c LEFT JOIN feature_flag_user_lists l USING(project_id);
COMMIT;
