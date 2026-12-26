#!/usr/bin/env bash
# Run only on the stopped-writer E7 fixture. Never migrate the two source databases.
# Exit zero means both incompatibilities were reproduced. The report decides admission.
# Usage: tools/e8/direct.sh NEW_PRIVATE_DIRECTORY REPORT.json
set -euo pipefail
umask 077

# This runs as gitlab-psql inside Omnibus. PG18 uses only a new private socket.
probe_ce() {
    export PATH=/opt/gitlab/embedded/bin:$PATH
    dir=$(mktemp -d /tmp/e8-copy.XXXXXXXX)
    trap 'pg_ctl -D "$dir/db" -m fast -w stop >&2 && rm -r -- "$dir"' EXIT
    initdb --no-sync --locale=C.UTF-8 -D "$dir/db" >&2
    pg_ctl -D "$dir/db" -l "$dir/log" -o "-h '' -k $dir" -w start >&2
    psql -X -q -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -h "$dir" -d postgres -f - >&2
    cd /opt/gitlab/embedded/service/gitlab-rails
    # Use the pinned MigrationContext and first migration body without booting Rails
    # against the source instance, Redis, Sidekiq or Gitaly.
    ruby -ractive_record -rpg -rjson - "$dir" <<'RUBY'
pool = ActiveRecord::Base.establish_connection(adapter: "postgresql", host: ARGV.fetch(0), database: "postgres")
pool.with_connection do |db|
  raise unless db.select_value("SHOW unix_socket_directories") == ARGV.first
  pending = ActiveRecord::MigrationContext.new("db/migrate").pending_migration_versions.sort
  raise unless pending.first == 20211202041233
  titles = %w[ce forge].map { |side| db.quote("#{ENV.fetch('E7_LABEL')}-#{side}") }
  result = {
    target_pg: db.select_value("SHOW server_version_num"),
    origins: db.select_values("SELECT title FROM issues WHERE title IN (#{titles.join(',')})"),
    projects_id: db.columns("projects").find { |c| c.name == "id" }.sql_type,
    projects: db.select_value("SELECT count(*) FROM projects"),
    migrations: db.select_value("SELECT count(*) FROM _sqlx_migrations WHERE success"),
    pending_main_migrations: pending.size, first_pending: pending.first,
    startup: "blocked before Rails boot", passed: false
  }
  begin
    # Identical SQL to db/migrate/20211202041233_init_schema.rb.
    db.transaction { db.execute(File.read("db/init_structure.sql")); raise ActiveRecord::Rollback }
    abort "CE initial migration unexpectedly succeeded, run the full upgrade before proceeding"
  rescue ActiveRecord::StatementInvalid => e
    raise unless e.cause.is_a?(PG::DuplicateTable)
    result[:sqlstate] = e.cause.result.error_field(PG::Result::PG_DIAG_SQLSTATE)
    result[:error] = e.cause.result.error_field(PG::Result::PG_DIAG_MESSAGE_PRIMARY)
  end
  puts JSON.generate(result)
end
RUBY
}

probe_forge() {
    # Give the restored cluster a short socket path even for deeply nested run directories.
    socket=$(mktemp -d /tmp/e8-forge.XXXXXXXX)
    trap 'pg_ctl -D "$work/db" -m fast -w stop >&2 && rmdir "$socket"' EXIT
    initdb --no-sync --locale=C.UTF-8 -U bench -D "$work/db" >&2
    pg_ctl -D "$work/db" -l "$work/pg.log" -o "-h '' -k $socket" -w start >&2
    psql -X -q -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -U bench -h "$socket" -d postgres -f "$work/ce.sql" >&2
    local schema reason status=0
    local -a inspect=(psql -XAt -v ON_ERROR_STOP=1 -U bench -h "$socket" -d postgres -c "
        SELECT json_build_object('target_pg',current_setting('server_version_num'),
            'origins',(SELECT json_agg(title) FROM issues WHERE title IN ('$E7_LABEL-ce','$E7_LABEL-forge')),
            'projects_id',(SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                           WHERE attrelid='public.projects'::regclass AND attname='id'),
            'projects',(SELECT count(*) FROM projects),
            'sqlx_migrations_absent',to_regclass('_sqlx_migrations') IS NULL,
            'migrations',(SELECT count(*) FROM schema_migrations))")
    schema=$("${inspect[@]}")
    jq -e '.projects_id=="bigint" and .sqlx_migrations_absent==true' <<<"$schema" >/dev/null
    # Discard the benchmark process environment, including live storage and endpoint settings.
    env -i PATH="$PATH" LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
        DATABASE_URL="postgresql://bench@localhost/postgres?host=$socket" \
        timeout -k 5 45 "$FORGE_BIN" serve --listen 127.0.0.1:0 --repos "$work/repos" > "$work/forge.log" 2>&1 || status=$?
    [[ $status == 1 ]]
    reason='incompatible schema: projects.id is bigint, GitCrab requires UUID'
    grep -Fq "$reason" "$work/forge.log"
    [[ $("${inspect[@]}") == "$schema" ]]
    jq -n --argjson schema "$schema" --arg reason "$reason" \
        '$schema + {startup:"blocked before SQLx migration", passed:false, error:$reason}'
}

: "${CE_CONTAINER:?}" "${DATABASE_URL:?}" "${FORGE_BIN:?}" "${E7_LABEL:?}"
work=${1:?}
out=${2:?}
[[ $work =~ ^/[a-zA-Z0-9._/-]+$ && ! -e $out && -x $FORGE_BIN ]]
[[ $E7_LABEL =~ ^e7[0-9a-f]{8}$ ]]
[[ $(docker inspect "$CE_CONTAINER" -f '{{.Image}}') == sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831 ]]
[[ $DATABASE_URL =~ ^postgres://bench:([0-9a-f]{48})@127\.0\.0\.1:18452/postgres\?sslmode=disable$ ]]
password=${BASH_REMATCH[1]}
unset PGHOSTADDR PGOPTIONS PGSERVICE PGSERVICEFILE PGHOST PGUSER PGDATABASE PGPORT
mkdir -m 700 -- "$work"
checkpoint() {
    local status
    status=$(docker exec "$CE_CONTAINER" gitlab-ctl status || true)
    [[ $(awk '/^run:/ {print $2}' <<<"$status") == postgresql: ]] || return 1
    local sql="SELECT json_build_object('connections',(SELECT count(*) FROM pg_stat_activity
        WHERE datname=current_database() AND pid <> pg_backend_pid() AND backend_type='client backend'),
        'pg',current_setting('server_version_num'), 'projects',(SELECT count(*) FROM projects),
        'migrations',(SELECT count(*) FROM"
    {
        docker exec -u gitlab-psql "$CE_CONTAINER" /opt/gitlab/embedded/bin/psql \
            -XAt -h /var/opt/gitlab/postgresql -d gitlabhq_production -c "$sql schema_migrations))"
        PGPASSWORD=$password psql -XAt -U bench -h 127.0.0.1 -p 18452 -d postgres -c "$sql _sqlx_migrations WHERE success))"
    } | jq -se 'select(length == 2 and all(.connections == 0 and .projects > 0 and .migrations > 0))'
}

stage='writer fence and PostgreSQL snapshots'
trap 'echo "Direct exchange failed during $stage. Check the private checkpoint directory." >&2' ERR
checkpoint > "$work/source.json"
# Keep logical database contents. Roles and grants belong to the isolated test clusters.
docker exec -u gitlab-psql "$CE_CONTAINER" /opt/gitlab/embedded/bin/pg_dump \
    -h /var/opt/gitlab/postgresql -d gitlabhq_production --no-owner --no-acl > "$work/ce.sql"
PGPASSWORD=$password pg_dump -U bench -h 127.0.0.1 -p 18452 -d postgres --no-owner --no-acl > "$work/forge.sql"
checkpoint | cmp - "$work/source.json"
chmod 400 "$work"/{ce,forge}.sql
(cd "$work" && sha256sum ce.sql forge.sql > SHA256SUMS)
stage='PG18 restore or CE migration (ce.log)'
docker exec -i -u gitlab-psql -e E7_LABEL="$E7_LABEL" "$CE_CONTAINER" bash -ec "$(declare -f probe_ce); probe_ce" \
    < "$work/forge.sql" > "$work/ce.json" 2> "$work/ce.log"
stage='PG17 restore or Forge startup (restore.log, forge.log)'
(probe_forge) > "$work/forge.json" 2> "$work/restore.log"
stage='checkpoint, writer fence and origin reconciliation'
(cd "$work" && sha256sum -c SHA256SUMS >&2)
checkpoint | cmp - "$work/source.json"
jq -ne --slurpfile ce "$work/ce.json" --slurpfile forge "$work/forge.json" \
    --slurpfile src "$work/source.json" --arg label "$E7_LABEL" --rawfile hashes "$work/SHA256SUMS" '
    ($hashes | split("\n") | map(split("  ")[0])) as $sha |
    def checked($i):
        select(.projects == $src[0][$i].projects and .migrations == $src[0][$i].migrations)
        | . + {source_sha256:$sha[$i], source_pg:$src[0][$i].pg, restore:"passed", compatible:false};
    select($ce[0].projects_id == "uuid" and $forge[0].projects_id == "bigint") |
    select($ce[0].origins == [$label + "-forge"] and $forge[0].origins == [$label + "-ce"]) |
    {ce_to_forge:{direct:($forge[0] | checked(0))},
     forge_to_ce:{direct:($ce[0] | checked(1))}}' > "$out"
