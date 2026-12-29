#!/usr/bin/env bash
# PostgreSQL models the CE rows. Redis is a private socket with synthetic jobs.
set -euo pipefail
umask 077
source tools/e8/forward-fetches.sh
root=$(mktemp -d /tmp/e8-fetch.XXXXXXXX)
cleanup() {
    if [[ -n ${pid:-} ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" || true; fi
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
pid=
trap cleanup EXIT
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGHOST=$root PGPORT=18555 PGUSER=bench PGDATABASE=postgres PGTZ=UTC
initdb -D "$root/db" -U bench --auth-host=reject --auth-local=trust --locale=C.UTF-8 >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
target_db() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
[[ $(target_db -c 'SHOW data_directory') == "$root/db" ]]
[[ $(target_db -c 'SHOW server_version_num') == 17???? ]]
[[ $(target_db -c 'SHOW listen_addresses') == '' ]]
work=$root
dir=$work/ci/queues
mkdir -p "$dir"
manifest=$work/manifest.json
E8_MANIFEST=$manifest
E7_CE_CREDS=$work/users.json
echo '{"owner":{"username":"tester"},"developer":{"id":17}}' > "$E7_CE_CREDS"
E8_SOURCE=ce_model
E7_LABEL=e7ac0383b1
echo '{"projects":{"git":11,"registry":12,"ci":13,"ui":14}}' > "$manifest"
target_db <<'SQL'
CREATE DATABASE ce_model;
CREATE TABLE _sqlx_migrations(version bigint,success boolean);
INSERT INTO _sqlx_migrations VALUES(321,true);
CREATE TABLE projects(id uuid PRIMARY KEY,api_id bigint,namespace_id bigint,owner text,name text,ready boolean);
CREATE TABLE namespaces(id bigint PRIMARY KEY,kind text,personal_owner text,full_path text);
CREATE TABLE namespace_routes(project_id uuid,full_path text);
INSERT INTO namespaces VALUES(71,'user','tester','tester');
INSERT INTO projects SELECT gen_random_uuid(),id,71,'tester','e7ac0383b1-'||name,true
    FROM (VALUES(11,'git'),(12,'registry'),(13,'ci'),(14,'ui')) AS p(id,name);
INSERT INTO namespace_routes SELECT id,owner||'/'||name FROM projects;
\i migrations/0238_import_project_identities.sql
\i migrations/0321_project_daily_fetches.sql
INSERT INTO gitlab_repository_import_projects SELECT api_id,'e7ac0383b1',id FROM projects;
SQL
target_db -d "$E8_SOURCE" <<'SQL'
CREATE TABLE projects(id bigint,namespace_id bigint,project_namespace_id bigint,path text,creator_id bigint);
CREATE TABLE namespaces(id bigint,owner_id bigint,parent_id bigint,type text,path text);
CREATE TABLE routes(namespace_id bigint,source_id bigint,source_type text,path text);
INSERT INTO projects SELECT id,81,id+100,'e7ac0383b1-'||name,16
    FROM (VALUES(11,'git'),(12,'registry'),(13,'ci'),(14,'ui')) AS p(id,name);
INSERT INTO namespaces VALUES(81,16,NULL,'User','tester');
INSERT INTO namespaces SELECT project_namespace_id,NULL,namespace_id,'Project',path FROM projects;
INSERT INTO routes SELECT project_namespace_id,id,'Project','tester/'||path FROM projects;
CREATE TABLE project_daily_statistics(id bigint,project_id bigint,date date,fetch_count integer);
INSERT INTO project_daily_statistics VALUES
    (101,11,current_date-30,2),(102,11,current_date-29,3),(103,11,current_date,0),
    (104,12,current_date,14),(105,13,current_date,2147483647);
SQL

redis-server --port 0 --unixsocket "$root/redis.sock" --unixsocketperm 700 \
    --dir "$root" --save "" --appendonly no --logfile "$root/redis.log" &
pid=$!
read_redis() { redis-cli -s "$root/redis.sock" -e --raw "$@"; }
for _ in {1..100}; do
    if [[ $(read_redis ping 2>/dev/null || true) == PONG ]]; then break; fi
    kill -0 "$pid"
    sleep .1
done
[[ $(read_redis ping) == PONG ]]
key='project:{11}:counters:ProjectDailyStatistic:103:fetch_count'
job='{"job":{"class":"FlushCounterIncrementsWorker","args":["ProjectDailyStatistic",103,"fetch_count"]}}'
refuse() {
    if capture_ce_fetches "$dir" 2>"$root/error"; then echo "Accepted $1" >&2; exit 1; fi
}
echo "$job" > "$dir/schedule"
refuse 'a job without a pending increment'
read_redis set "$key" 9 >/dev/null
capture_ce_fetches "$dir"
echo "$job" >> "$dir/schedule"
refuse 'duplicate flush jobs'
echo "$job" > "$dir/schedule"
read_redis set "$key:flushed" 7 >/dev/null
refuse 'an interrupted flush'
read_redis del "$key:flushed" >/dev/null
read_redis set "$key" 2147483648 >/dev/null
refuse 'a counter CE cannot flush'
read_redis set "$key" 9 >/dev/null
read_redis rename "$key" "${key/11/12}" >/dev/null
refuse 'a buffer belonging to a different project'
read_redis rename "${key/11/12}" "$key" >/dev/null
target_db -d "$E8_SOURCE" -c "UPDATE routes SET path='tester/drift' WHERE source_id=14"
refuse 'a different CE path for a project without fetches'
target_db -d "$E8_SOURCE" -c "UPDATE routes SET path='tester/e7ac0383b1-ui' WHERE source_id=14"
capture_ce_fetches "$dir"
[[ $(read_redis get "$key") == 9 ]]

# Restore the synthetic RDB through the same read-only queue checks as E8.
export E8_OUTPUT=$root/out E8_CHECKPOINT=$root/frozen E8_SOURCE E7_CE_CREDS E8_MANIFEST E7_LABEL
mkdir -p "$E8_OUTPUT/ce" "$E8_CHECKPOINT/fence" "$root/redis" "$root/queuecheck"
read_redis zadd schedule 1799989090 "$(jq -c '.job+{jid:"test",queue:"default"}' <<<"$job")" >/dev/null
for q in retry schedule; do
  echo "$q $(read_redis zcard "$q")"
  read_redis zrange "$q" 0 -1 withscores | sha256sum
done > "$E8_CHECKPOINT/fence/queues"
[[ $(read_redis save) == OK ]]
cp "$root/dump.rdb" "$root/redis/dump.rdb"
tar -cf "$E8_CHECKPOINT/ce.tar" -C "$root" redis/dump.rdb
echo '{"pending_authz_events":0,"ready":0,"schedule":1,"retry":0}' > "$E8_CHECKPOINT/queue"
path="@hashed/aa/bb/$(printf '%064d' 1)"
echo "11 $path" > "$E8_OUTPUT/ce/repositories"
echo '{"source_id":11,"source_type":"Project","user_id":17,"access_level":30,"state":0,"expires_at":null}' > "$E8_OUTPUT/ce/members"
repo=$E8_OUTPUT/git-data/repositories/$path.git
git init -q --bare -b main "$repo"
t=$(git -C "$repo" mktree </dev/null)
h=$(git -C "$repo" -c user.name=Fixture -c user.email=test@example.invalid commit-tree "$t" -m 'Synthetic fixture')
git -C "$repo" update-ref refs/heads/main "$h"
: > "$root/queuecheck/pipelines"
bash tools/e8/forward-queues.sh "$root/queuecheck/queues" >"$root/queuecheck/proof"
jq -e '.classes.daily_fetch==1 and .scheduled==1' "$root/queuecheck/proof" >/dev/null
cmp "$root/queuecheck/queues/fetches" "$dir/fetches"

replay_ce_fetches true
replay_ce_fetches false
if replay_ce_fetches true 2>"$root/error"; then exit 1; fi
grep -Fq 'Expected an empty GitCrab' "$root/error"
pg_ctl -D "$root/db" -m fast -w restart -l "$root/log" >/dev/null
replay_ce_fetches false
[[ $(target_db -c 'SELECT p.api_id,day-current_date,fetches FROM project_daily_fetches f
    JOIN projects p ON p.id=f.project_id ORDER BY p.api_id,day') == $'11|-30|2\n11|-29|3\n11|0|9\n12|0|14\n13|0|2147483647' ]]
today=$(date -u +%F)
first=$(date -u -d "$today -29 days" +%F)
window() {
    jq -se --slurpfile src "$dir/fetches" --arg project "$1" --arg first "$first" \
        -f tools/e8/fetch-window.jq >/dev/null
}
window 11 <<<"{\"fetches\":{\"days\":[{\"date\":\"$today\",\"count\":9},{\"date\":\"$first\",\"count\":3}],\"total\":12}}"
window 14 <<< '{"fetches":{"days":[],"total":0}}'
if window 11 <<< '{"fetches":{"days":[],"total":0}}'; then exit 1; fi
target_db -c 'UPDATE project_daily_fetches SET fetches=5-fetches WHERE fetches IN (2,3)'
if replay_ce_fetches false 2>"$root/error"; then exit 1; fi
grep -Fq 'differ from the CE checkpoint' "$root/error"
target_db -c 'UPDATE project_daily_fetches SET fetches=5-fetches WHERE fetches IN (2,3)'
target_db -c "UPDATE namespaces SET full_path='drift'"
if replay_ce_fetches false 2>"$root/error"; then exit 1; fi
echo 'Verified CE fetch buffer accounting, retry and restart in private PostgreSQL and Redis fixtures.'
