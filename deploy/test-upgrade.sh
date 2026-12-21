#!/usr/bin/env bash
# Rehearse a packaged upgrade and independent rollback. Never mount host data.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source deploy/upgrade-fixture.sh
source deploy/upgrade-registry.sh

previous=ruthercode/gitcrab@sha256:c54e23e1c279bab88533397b9c0da5a7d163692bba55ff2b800353b0793106dd
postgres=postgres@sha256:1b1eb5b6a5814539681da4115da7c68dba070af277f94e0a771b05d3b2ff4b3a
registry_image=registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373
# Resolve a locally built image once. All subsequent launches use immutable IDs.
candidate=$(docker image inspect --format '{{.Id}}' "${GITCRAB_IMAGE:?Build or pull a candidate first}")
for ref in "$previous" "$postgres" "$registry_image"; do
    docker image inspect "$ref" >/dev/null 2>&1 || docker pull "$ref"
done
old=$(docker image inspect --format '{{.Id}}' "$previous")
[[ $candidate != "$old" ]] || { echo "Expected a distinct candidate" >&2; exit 1; }
echo "Base $previous"
docker image inspect --format '{{.Architecture}} {{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$old" "$candidate"

lab="upgrade-$(openssl rand -hex 10)"
work=$(mktemp -d)
export PGPASSWORD POSTGRES_PASSWORD
PGPASSWORD=$(openssl rand -hex 24)
POSTGRES_PASSWORD=$PGPASSWORD
cleanup() {
    local prefix
    for prefix in "$lab-live" "$lab-fallback"; do
        docker rm -fv "$prefix-app" "$prefix-registry" "$prefix-db" "$prefix-restore" &>/dev/null || :
        docker network rm "$prefix" &>/dev/null || :
        docker volume rm "$prefix-db" "$prefix-repos" "$prefix-issuer" "$prefix-store" &>/dev/null || :
    done
    docker volume rm "$lab-backup" &>/dev/null || :
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'echo "Failed in ${BASH_SOURCE[0]} at line $LINENO during $phase" >&2' ERR
phase=setup

now() { date +%s%3N; }
sql() {
    docker exec "$stack-db" psql -XAtq -v ON_ERROR_STOP=1 -U gitcrab -c "$1"
}

new_stack() {
    stack="$lab-$1"
    docker network create "$stack" >/dev/null
    docker run -d --name "$stack-db" --network "$stack" --network-alias db \
        -e POSTGRES_PASSWORD -e POSTGRES_USER=gitcrab \
        -v "$stack-db:/var/lib/postgresql/data" "$postgres" >/dev/null
    docker run --rm --network none --user 0 --entrypoint sh \
        -v "$stack-repos:/data" -v "$stack-issuer:/issuer" -v "$stack-store:/store" \
        "$old" -ec 'chown 10001 /data /issuer /store'
    for _ in {1..90}; do
        if docker exec "$stack-db" pg_isready -q -h 127.0.0.1 -U gitcrab; then break; fi
        sleep 1
    done
    [[ $(sql 'SELECT 1') == 1 ]]
    app=(--network "$stack" -e PGPASSWORD -e DATABASE_URL=postgresql://gitcrab@db/gitcrab
        -v "$stack-repos:/data" -e FORGE_REPOS=/data/repos)
    serve=("${app[@]}" -e FORGE_SSH_LISTEN=0.0.0.0:2222
        -v "$stack-issuer:/issuer:ro" -e FORGE_REGISTRY_ISSUER=rehearsal
        -e FORGE_REGISTRY_KEY_FILE=/issuer/issuer.key -e FORGE_REGISTRY_CERT_FILE=/issuer/issuer.crt)
}

external_files() {
    local stdin=()
    if [[ $1 == -i ]]; then stdin=(-i); shift; fi
    docker run --rm "${stdin[@]}" --network none --entrypoint "$1" \
        -v "$stack-issuer:/issuer" -v "$stack-store:/store" \
        -v "$lab-backup:/backup:$backup_mode" "$old" "${@:2}"
}

# Docker can reset a connection before the service starts listening. Retry only
# these read-only startup probes. Each caller requires the expected HTTP status.
startup_probe() {
    local code
    code=$(curl -q --noproxy '*' -sS --retry 30 --retry-all-errors --retry-delay 1 \
        --retry-max-time 60 --max-time 5 -o "$3" -w '%{http_code}' "$1")
    [[ $code == "$2" ]] || { echo "Expected HTTP $2 from $1, got $code" >&2; return 1; }
}

start() {
    docker run -d --stop-signal SIGINT --name "$stack-app" "${serve[@]}" -p 127.0.0.1::3030 "$1" >/dev/null
    base="http://$(docker port "$stack-app" 3030/tcp)"
    startup_probe "$base/health/ready" 200 "$work/ready"
    jq -e '.database == true and .storage == true' "$work/ready" >/dev/null
    start_registry
}

stop() {
    docker stop -t 20 "$stack-registry" "$stack-app" >/dev/null
    [[ $(docker inspect --format "{{.State.ExitCode}}" "$stack-app") == 0 ]]
    docker rm -v "$stack-registry" "$stack-app" >/dev/null
}

identity() {
    fixture_http owner /api/account | jq -er '.ssh.fingerprint | select(startswith("SHA256:"))'
}

check_data() {
    identity | cmp "$work/fingerprint" -
    verify_fixture
    verify_registry
}

migrations() {
    [[ $(sql 'SELECT count(*) FROM _sqlx_migrations WHERE NOT success') == 0 ]]
    sql "SELECT version, encode(checksum, 'hex') FROM _sqlx_migrations ORDER BY version"
}

# Require the expected failure, never a timeout, missing image or unrelated error.
reject() {
    local message=$1 rc=0
    shift
    "$@" >"$work/refusal" 2>&1 || rc=$?
    if (( rc == 0 || rc >= 124 )) || ! grep -Fq "$message" "$work/refusal"; then
        echo "Expected refusal ($message), got status $rc" >&2
        return 1
    fi
}

phase='seed alpha.1'
echo "$phase"
backup_mode=rw
docker run --rm --network none --user 0 --entrypoint chown -v "$lab-backup:/backup" "$old" 10001 /backup
new_stack live
make_issuer
for user in owner reader outsider; do
    token=$(docker run --rm "${app[@]}" "$old" create-user "$user")
    [[ -n $token ]]
    printf 'Authorization: Basic %s\n' "$(printf '%s:%s' "$user" "$token" | base64 -w0)" > "$work/$user"
done
unset token
start "$old"
seed_fixture
seed_registry
identity > "$work/fingerprint"
check_data
stop

phase='offline backup'
echo "$phase"
migrations > "$work/before"
schema=$(sql 'SELECT max(version) FROM _sqlx_migrations')
begin=$(now)
docker run --rm "${app[@]}" -v "$lab-backup:/backup" "$old" backup --destination /backup/snapshot
external_files sh -ec '
    cd /backup
    tar -cf registry.tar -C / issuer store
    sha256sum registry.tar > registry.sha256
'
backup_ms=$(( $(now) - begin ))
backup_mode=ro
snapshot=(-v "$lab-backup:/backup:ro")
docker run --rm --network none "${snapshot[@]}" "$old" verify-backup --source /backup/snapshot --git-fsck |
    jq -e --argjson version "$schema" '.database_schema == $version and .repositories > 0
        and .ssh_host_key and .ci_variable_key and .git_fsck' >/dev/null
bytes=$(external_files du -sb /backup | cut -f1)
echo "Backup bytes=$bytes elapsed_ms=$backup_ms schema=$schema migrations=$(wc -l < "$work/before")"

phase='candidate upgrade'
echo "$phase"
start "$candidate"
migrations > "$work/after"
# A newer candidate may append migrations. Every original checksum must survive.
head -n "$(wc -l < "$work/before")" "$work/after" | cmp "$work/before" -
echo "Candidate schema=$(sql 'SELECT max(version) FROM _sqlx_migrations') migrations=$(wc -l < "$work/after")"
check_data
fixture_http owner /api/v4/projects --json '{"name":"after-snapshot","visibility":"private"}' >/dev/null
stop
later="SELECT count(*) FROM projects WHERE name='after-snapshot'"
[[ $(sql "$later") == 1 ]]

phase='refuse incompatible downgrade'
# Force this case even for two consecutive builds with the same schema.
if cmp -s "$work/before" "$work/after"; then
    sql "INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)
         VALUES (999999,'synthetic future schema',true,decode('00','hex'),1)"
fi
reject 'previously applied but is missing' docker run --rm "${serve[@]}" --entrypoint timeout \
    "$old" 30 gitcrab serve
if cmp -s "$work/before" "$work/after"; then
    sql 'DELETE FROM _sqlx_migrations WHERE version=999999'
fi
migrations | cmp "$work/after" -
docker stop "$stack-db" >/dev/null

phase='independent recovery'
echo "$phase"
# A different network, PostgreSQL cluster, repository volume and registry.
# Only the read-only backup crosses the boundary.
new_stack fallback
restore=(restore --source /backup/snapshot --repos /data/repos)
reject 'No space left on device' docker run --rm "${app[@]}" "${snapshot[@]}" \
    --tmpfs /scratch:rw,size=4096,mode=1777 "$old" restore --source /backup/snapshot --repos /scratch/repos
empty="SELECT count(*) FROM pg_tables WHERE schemaname='public'"
[[ $(sql "$empty") == 0 ]]

phase='interrupted restore'
recovery_start=$(now)
# As in tests/restore_interruption.py, pause only the real SQL load. Let the
# archive validation finish first so GitCrab has already published the files.
docker run -d --name "$stack-restore" "${app[@]}" "${snapshot[@]}" --entrypoint sh "$old" -ec '
    cat > /tmp/pg_restore <<EOF
#!/bin/sh
case "\$1" in --file=*) exec /usr/bin/pg_restore "\$@" ;; esac
test -f /data/repos/.forge-ssh-host-key || exit 1
touch /tmp/ready
exec sleep 120
EOF
    chmod +x /tmp/pg_restore
    PATH=/tmp:$PATH exec gitcrab "$@"
' sh "${restore[@]}" >/dev/null
for _ in {1..60}; do
    if docker exec "$stack-restore" test -f /tmp/ready; then break; fi
    sleep 1
done
docker exec "$stack-restore" test -f /tmp/ready
docker kill "$stack-restore" >/dev/null
docker rm -v "$stack-restore" >/dev/null
[[ $(sql "$empty") == 0 ]]
reject 'destination repository directory already exists' docker run --rm "${app[@]}" "${snapshot[@]}" "$old" "${restore[@]}"

phase='missing external store'
restore_registry() {
    # The directory argument is evaluated inside the disposable container.
    # shellcheck disable=SC2016
    external_files sh -ec '
        cd "$1"
        test -s registry.tar || { echo "missing registry archive" >&2; exit 1; }
        sha256sum --check --status registry.sha256
        tar --no-same-owner -xf registry.tar -C /
    ' sh "$1"
}
# The GitCrab snapshot by itself cannot restore the separate registry.
reject 'missing registry archive' restore_registry /backup/snapshot
phase='resume and verify keys'
begin=$(now)
restore_registry /backup
docker run --rm "${app[@]}" "${snapshot[@]}" "$old" "${restore[@]}" --resume
restore_ms=$(( $(now) - begin ))
migrations | cmp "$work/before" -
[[ $(sql "$later") == 0 ]]
docker run --rm --network none -v "$stack-repos:/data" --entrypoint sh "$old" -ec '
    cd /data/repos
    mv .forge-ci-variable-key correct
    umask 077
    head -c 32 /dev/urandom > .forge-ci-variable-key
'
reject 'CI variable key does not match this database' docker run --rm "${serve[@]}" --entrypoint timeout \
    "$old" 30 gitcrab serve
docker run --rm --network none -v "$stack-repos:/data" --entrypoint sh "$old" -ec \
    'cd /data/repos && mv correct .forge-ci-variable-key'

phase='restored access and first write'
start "$old"
check_data
fixture_http owner /api/v4/projects --json '{"name":"after-recovery","visibility":"private"}' |
    jq -e '.path == "after-recovery"' >/dev/null
write_ms=$(( $(now) - recovery_start ))
restored_bytes=$(docker run --rm --network none -v "$stack-repos:/data:ro" -v "$stack-store:/store:ro" \
    -v "$stack-issuer:/issuer:ro" --entrypoint du "$old" -sbc /data /store /issuer | awk 'END {print $1}')
echo "Restore bytes=$(( restored_bytes + $(sql 'SELECT pg_database_size(current_database())') )) resume_ms=$restore_ms recovery_to_authenticated_write_ms=$write_ms"
echo "PASS: independently restored alpha.1, with later candidate writes isolated"
