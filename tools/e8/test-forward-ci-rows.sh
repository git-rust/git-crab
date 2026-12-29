#!/usr/bin/env bash
# Read all 44 synthetic jobs through the current GitCrab server and the E8 verifier.
set -euo pipefail
umask 077
: "${FORGE_BIN:?path to the current GitCrab server}"
root=$(mktemp -d /tmp/e8-ci-rows.XXXXXXXX)
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGTZ=UTC PGHOST=$root PGPORT=18539 PGUSER=bench PGDATABASE=postgres
export E7_LABEL=e712345678 E8_OUTPUT=$root
pid=
cleanup() {
    if [[ -n $pid ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" || true; fi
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
read -r http ssh < <(python3 -B - <<'PY'
import socket
with socket.socket() as http, socket.socket() as ssh:
    for s in (http, ssh):
        s.bind(('127.0.0.1', 0))
    print(http.getsockname()[1], ssh.getsockname()[1])
PY
)
export E8_URL=http://127.0.0.1:$http
forge=(env -i "PATH=$PATH" "HOME=$root" "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}"
    "DATABASE_URL=postgres://bench@localhost:$PGPORT/postgres?host=$root" "FORGE_REPOS=$root/repos"
    "FORGE_LISTEN=127.0.0.1:$http" "FORGE_SSH_LISTEN=127.0.0.1:$ssh" "FORGE_PUBLIC_URL=$E8_URL"
    FORGE_GRAVATAR_ENABLED=false "$FORGE_BIN")
for role in owner outsider; do "${forge[@]}" create-user "$role" > "$root/$role"; done
jq -n --rawfile owner "$root/owner" --rawfile outsider "$root/outsider" \
    '{owner:{token:($owner|rtrimstr("\n"))},outsider:{token:($outsider|rtrimstr("\n"))}}' >"$root/credentials.json"
db <<'SQL'
INSERT INTO projects(id,name,owner,ready) VALUES(gen_random_uuid(),'e712345678-ci','owner',true);
INSERT INTO gitlab_account_imports(source_instance,source_user,username) VALUES ('e712345678',17,'owner');
INSERT INTO gitlab_repository_import_projects SELECT api_id,'e712345678',id FROM projects;
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,source,checkout_id,imported_history)
SELECT i,p.id,repeat('c',40),CASE WHEN i=2 THEN 'e8-proof-a' ELSE 'main' END,'owner',
       'success',CASE WHEN i=2 THEN 'push' ELSE 'api' END,gen_random_uuid(),true
FROM projects p CROSS JOIN generate_series(1,22) i ORDER BY i;
INSERT INTO ci_pipeline_counters SELECT id,22 FROM projects;
INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,trace)
SELECT p.id,j.name,j.name,j.stage,'{}','{}','{}','success','trace' FROM ci_pipelines p
    CROSS JOIN (VALUES('producer',0),('consumer',1)) j(name,stage) ORDER BY p.id,j.stage;
INSERT INTO ci_job_artifacts(job_id,filename,data,digest,file_type)
SELECT id,'artifacts.zip','archive',sha256('archive'::bytea),'archive' FROM ci_jobs WHERE name='producer';
INSERT INTO gitlab_ci_pipeline_imports(source_instance,source_project,source_partition,source_id,source_digest,pipeline_id,job_ids)
SELECT 'e712345678',1,102,pipeline_id,sha256('source'::bytea),pipeline_id,jsonb_object_agg(id,id)
FROM ci_jobs GROUP BY pipeline_id;
SQL
git init -q --bare -b main "$root/repos/$(db -c 'SELECT id FROM projects').git"
work=$root/ci
mkdir "$work"
db >"$work/manifest" <<'SQL'
SELECT json_build_object('project',1,'pipelines',22,'jobs',json_agg(json_strip_nulls(json_build_object(
   'pipeline',pipeline_id,'iid',pipeline_id,'sha',repeat('c',40),'id',id,'name',name,
   'trace',encode(sha256('trace'::bytea),'hex'),'archive',CASE WHEN name='producer' THEN encode(sha256('archive'::bytea),'hex') END)) ORDER BY id))
FROM ci_jobs;
SQL
jq -cn 'range(1;23) | {id:.,iid:.,source:(if .==2 then 1 else 5 end),ref:(if .==2 then "e8-proof-a" else "main" end),
    sha:("c"*40),before_sha:null,project_id:1,partition_id:102,status:"success",user_id:17,tag:false,protected:false}' >"$work/pipelines"
echo '{}' >"$work/queue.json"
(cd "$work"; sha256sum manifest pipelines queue.json >SHA256SUMS)
"${forge[@]}" serve > "$root/log-server" 2>&1 &
pid=$!
for _ in {1..100}; do
    kill -0 "$pid"
    if curl -qfs --noproxy '*' --max-time 1 "$E8_URL/-/readiness" >/dev/null; then break; fi
    sleep .1
done
[[ $(readlink "/proc/$pid/exe") == "$(realpath "$FORGE_BIN")" ]]
verify() { bash tools/e8/forward-ci.sh verify > "$root/proof"; }
reject() {
    if verify 2>"$root/error"; then echo "Accepted $1 before round B" >&2; exit 1; fi
    grep -Fq 'Restored E8 CI inventory differs' "$root/error"
}
verify
jq -e '.complete and .traces==44 and .archives==22' "$root/proof" >/dev/null
db -c 'UPDATE ci_pipeline_counters SET last_iid=21'
reject 'a stale next IID'
db -c 'UPDATE ci_pipeline_counters SET last_iid=22'
db -c 'UPDATE gitlab_ci_pipeline_imports SET source_partition=103 WHERE source_id=1'
reject 'a changed partition'
db -c 'UPDATE gitlab_ci_pipeline_imports SET source_partition=102 WHERE source_id=1'
db -c "UPDATE ci_pipelines SET actor='outsider' WHERE iid=1"
reject 'an unmapped pipeline actor'
db -c "UPDATE ci_pipelines SET actor='owner' WHERE iid=1"
db -c 'UPDATE ci_pipelines SET tag=true WHERE iid=1'
reject 'a tag in the branch-only fixture'
db -c 'UPDATE ci_pipelines SET tag=false WHERE iid=1'
db -c "UPDATE gitlab_ci_pipeline_imports SET job_ids='{\"1\":2,\"2\":1}' WHERE source_id=1"
reject 'swapped job receipts'
db -c "UPDATE gitlab_ci_pipeline_imports SET job_ids='{\"1\":1,\"2\":2}' WHERE source_id=1"
db -c "UPDATE ci_pipelines SET source='api',branch='main' WHERE iid=2"
reject 'a changed push source'
db -c "UPDATE ci_pipelines SET source='push',branch='e8-proof-a' WHERE iid=2"
db -c "INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status)
       VALUES(1,'unexpected','extra',0,'{}','{}','{}','pending')"
reject 'an extra pending job on a completed pipeline'
db -c "DELETE FROM ci_jobs WHERE name='unexpected'"
verify
db <<'SQL'
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,source,checkout_id)
SELECT 23,id,repeat('c',40),'main','owner','pending','api',gen_random_uuid() FROM projects;
INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,trace)
SELECT id,'extra','extra',0,'{}','{}','{}','pending','' FROM ci_pipelines WHERE iid=23;
SQL
reject 'a queued job and pipeline'
echo 'Verified the E8 CI inventory and refused changed push history and extra runnable work.'
