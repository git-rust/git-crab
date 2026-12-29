#!/usr/bin/env bash
# Only the CI columns read by the offline CE verifier are modeled here.
set -euo pipefail
umask 077
root=$(mktemp -d /tmp/e8-reverse-ci.XXXXXXXX)
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGHOST=$root PGPORT=18555 PGUSER=bench PGDATABASE=postgres
cleanup() {
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
trap cleanup EXIT
initdb -D "$root/db" -U bench --auth-host=reject --auth-local=trust --locale=C.UTF-8 >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
db() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
[[ $(db -c 'SHOW data_directory') == "$root/db" && -z $(db -c 'SHOW listen_addresses') ]]
db <<'SQL'
CREATE TABLE p_ci_pipelines AS
SELECT 100 AS partition_id,41 AS project_id,i AS id,i AS iid,17 AS user_id,'success' AS status,
       CASE WHEN i=2 THEN 'e8-proof-a' ELSE 'main' END AS ref,repeat('a',40) AS sha,repeat('0',40) AS before_sha,
       false AS tag,i<>2 AS protected,CASE WHEN i=2 THEN 1 ELSE 5 END AS source
FROM generate_series(1,22)i;
CREATE TABLE p_ci_builds AS
SELECT id*2-n AS id,partition_id,project_id,id AS commit_id,user_id,status,tag,protected,ref,
       CASE WHEN n=1 THEN 'producer' ELSE 'consumer' END AS name,'Ci::Build' AS type,
       false AS allow_failure,false AS retried,'on_success' AS "when"
FROM p_ci_pipelines,generate_series(0,1)n;
CREATE TABLE p_ci_build_sources AS
SELECT j.id AS build_id,j.partition_id,j.project_id,p.source
FROM p_ci_builds j JOIN p_ci_pipelines p ON p.id=j.commit_id;
CREATE TABLE p_ci_build_names AS
SELECT id AS build_id,partition_id,project_id,name FROM p_ci_builds;
SQL
jq -cn '{
    map:{projects:{project:{id:41}},users:{owner:17,reporter:76}},
    history:[range(1;23) | {id:.,iid:.,project:"project",actor:"owner",
        source:(if .==2 then "push" else "api" end),ref:(if .==2 then "e8-proof-a" else "main" end),
        tag:false,protected:(.!=2),sha:("a"*40),before_sha:null,status:"success",
        builds:([{id:(.*2-1),name:"producer"},{id:(.*2),name:"consumer"}] |
            map(.+{status:"success",when:"on_success"}))}]}' > "$root/input"
source tools/e8/reverse/ci.sh
change=
target_sql() {
    { echo 'BEGIN;'; echo "$change"; cat; echo 'ROLLBACK;'; } | db
}
verify_recovered_ci "$root/input"
pg_ctl -D "$root/db" -m fast -w restart -l "$root/log" >/dev/null
verify_recovered_ci "$root/input"
for change in \
    "UPDATE p_ci_pipelines SET source=5 WHERE iid=2;" \
    "UPDATE p_ci_pipelines SET user_id=76; UPDATE p_ci_builds SET user_id=76;" \
    "UPDATE p_ci_pipelines SET before_sha=NULL WHERE iid=1;" \
    "UPDATE p_ci_pipelines SET iid=23 WHERE iid=22;" \
    "UPDATE p_ci_pipelines SET status='pending' WHERE iid=3;" \
    "UPDATE p_ci_builds SET partition_id=101 WHERE id=2;" \
    "UPDATE p_ci_builds SET protected=false WHERE id=2;" \
    "UPDATE p_ci_builds SET user_id=76 WHERE id=1;" \
    "UPDATE p_ci_builds SET commit_id=3 WHERE id=1;" \
    "UPDATE p_ci_builds SET tag=true WHERE id=4;" \
    "UPDATE p_ci_build_sources SET source=5 WHERE build_id=3;" \
    "UPDATE p_ci_build_sources SET project_id=42 WHERE build_id=1;" \
    "DELETE FROM p_ci_build_sources WHERE build_id=2;" \
    "UPDATE p_ci_build_names SET name='consumer' WHERE build_id=3;" \
    "UPDATE p_ci_build_names SET partition_id=101 WHERE build_id=1;" \
    "DELETE FROM p_ci_build_names WHERE build_id=4;" \
    "INSERT INTO p_ci_build_sources(build_id,partition_id,project_id,source) VALUES(45,100,41,5);" \
    "INSERT INTO p_ci_build_names(build_id,partition_id,project_id,name) VALUES(45,100,41,'extra');" \
    "INSERT INTO p_ci_builds SELECT * FROM p_ci_builds WHERE id=4;"; do
    if verify_recovered_ci "$root/input" 2>"$root/error"; then echo "Accepted $change" >&2; exit 1; fi
    grep -Fq 'Recovered CE pipeline or job differs' "$root/error"
done
echo 'Verified both CE pipeline sources, mapped actors and job ownership after restart.'
