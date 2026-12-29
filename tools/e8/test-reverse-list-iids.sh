#!/usr/bin/env bash
# Run with psql access to an isolated PostgreSQL 17 fixture. All writes are temporary.
set -euo pipefail
probe() {
    psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -c "
        SET search_path=pg_temp;
        CREATE TEMP TABLE projects(id uuid);
        CREATE TEMP TABLE feature_flag_user_list_counters(project_id uuid,last_iid bigint);
        CREATE TEMP TABLE feature_flag_user_lists(project_id uuid,iid bigint,id bigint,name text,user_xids text,
            created_at timestamptz,updated_at timestamptz);
        INSERT INTO projects VALUES ('00000000-0000-0000-0000-000000000001'),('00000000-0000-0000-0000-000000000002');
        INSERT INTO feature_flag_user_list_counters VALUES
            ('00000000-0000-0000-0000-000000000001',4),('00000000-0000-0000-0000-000000000002',2147483646);
        INSERT INTO feature_flag_user_lists VALUES ('00000000-0000-0000-0000-000000000001',4,9,'test','a,b',
            '2026-03-08 01:59:59.999999-05','2026-03-08 03:00:00.000001-04');
        $1" -f tools/e8/reverse/source-list-iids.sql
}
reject() {
    local error
    if error=$(probe "$1" 2>&1); then
        echo "Expected refusal for $2" >&2
        exit 1
    fi
    grep -Eq "P0001:[[:space:]]+327 $2$" <<<"$error" || { echo "Wrong refusal for $2" >&2; exit 1; }
}
before=$(probe '')
[[ $before =~ ^2[|][0-9a-f]{64}$ ]]
changed() {
    local after
    after=$(probe "$1")
    [[ $after =~ ^2[|][0-9a-f]{64}$ && $after != "$before" ]]
}
changed 'UPDATE feature_flag_user_list_counters SET last_iid=5 WHERE last_iid=4'
changed 'UPDATE feature_flag_user_lists SET id=10'
changed "UPDATE feature_flag_user_lists SET name='other'"
changed "UPDATE feature_flag_user_lists SET user_xids='a,c'"
# The two instants straddle the US spring-forward boundary by two microseconds.
[[ $(probe "SET TIME ZONE 'Asia/Tokyo'") == "$before" ]]
[[ $(probe "SET TIME ZONE 'America/New_York'") == "$before" ]]
changed "UPDATE feature_flag_user_lists SET created_at=created_at+interval '1 microsecond'"
changed "UPDATE feature_flag_user_lists SET updated_at=updated_at+interval '1 microsecond'"
reject "UPDATE feature_flag_user_lists SET created_at='-infinity'" 'missing or non-finite user list timestamp'
reject 'UPDATE feature_flag_user_lists SET updated_at=NULL' 'missing or non-finite user list timestamp'
changed 'DELETE FROM feature_flag_user_lists'
reject 'UPDATE feature_flag_user_lists SET iid=2147483648' 'list IID outside the positive CE integer range'
reject 'UPDATE feature_flag_user_lists SET iid=0' 'list IID outside the positive CE integer range'
reject 'UPDATE feature_flag_user_list_counters SET last_iid=2147483647 WHERE last_iid>4' \
    'next list IID exceeds the CE integer range'
reject 'DELETE FROM feature_flag_user_lists;
    UPDATE feature_flag_user_list_counters SET last_iid=9223372036854775807' \
    'next list IID exceeds the CE integer range'
reject 'UPDATE feature_flag_user_list_counters SET last_iid=3 WHERE last_iid=4' 'missing or stale project list counter'
reject 'DELETE FROM feature_flag_user_list_counters WHERE last_iid=4' 'missing or stale project list counter'
reject 'DELETE FROM projects' 'missing list counter project'
reject 'UPDATE feature_flag_user_list_counters SET last_iid=0 WHERE last_iid>4' 'invalid retained project list counter'
reject 'UPDATE feature_flag_user_list_counters SET last_iid=NULL WHERE last_iid>4' 'invalid retained project list counter'
