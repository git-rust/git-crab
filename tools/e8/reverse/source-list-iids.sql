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
    IF EXISTS (SELECT FROM feature_flag_user_lists
               WHERE created_at IS NULL OR NOT isfinite(created_at)
                  OR updated_at IS NULL OR NOT isfinite(updated_at)) THEN
        RAISE EXCEPTION '327 missing or non-finite user list timestamp';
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
-- The API addresses lists by IID, while feature flag strategies reference id.
-- Keep names and membership private. A deleted list still reserves its counter.
SELECT count(*),encode(sha256(convert_to(coalesce(jsonb_agg(
    -- Epoch microseconds compare instants independently of the session TimeZone.
    jsonb_build_array(c.project_id,c.last_iid,l.iid,l.id,l.name,l.user_xids,
        trunc(extract(epoch FROM l.created_at)*1000000),trunc(extract(epoch FROM l.updated_at)*1000000))
    ORDER BY c.project_id,l.iid,l.id),'[]')::text,'UTF8')),'hex')
FROM feature_flag_user_list_counters c LEFT JOIN feature_flag_user_lists l USING(project_id);
COMMIT;
