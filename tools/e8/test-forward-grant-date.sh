#!/usr/bin/env bash
# Exercise the E8 snapshot query on two synthetic CE grants. No external services.
set -euo pipefail
umask 077
source tools/e8/exchange.sh
root=$(mktemp -d /tmp/e8-member-date.XXXXXXXX)
cleanup() {
    if [[ -f $root/db/postmaster.pid ]]; then
        pg_ctl -D "$root/db" -m fast -w stop >/dev/null || return 1
    fi
    rm -rf -- "$root"
}
trap cleanup EXIT
unset PGOPTIONS PGSERVICE PGSERVICEFILE PGHOSTADDR
export PGHOST=$root PGPORT=18527 PGUSER=bench PGDATABASE=postgres
initdb --no-locale -E UTF8 --auth-host=reject --auth-local=trust -D "$root/db" -U bench >/dev/null
pg_ctl -D "$root/db" -o "-h '' -k $root -p $PGPORT" -w -l "$root/log" start >/dev/null
E7_CE_CREDS=$root/users
E8_MANIFEST=$root/manifest
printf '[]\n' >"$E7_CE_CREDS"
printf '{"projects":{}}\n' >"$E8_MANIFEST"
fixture() {
    # Skip the unrelated project_authorizations query.
    [[ $1 == -F ]] && return 0
    [[ $1 == -c && $2 == SELECT* ]]
    psql -XAtqw -v ON_ERROR_STOP=1 -v zone="$zone" <<SQL
BEGIN;
SET LOCAL TIME ZONE :'zone';
CREATE TEMP TABLE users(id bigint, state text, user_type int);
INSERT INTO users VALUES (7,'active',0);
CREATE TEMP TABLE members(id bigint, source_id bigint, source_type text DEFAULT 'Project',
  user_id bigint DEFAULT 7, access_level int DEFAULT 20, state int DEFAULT 0, expires_at date,
  type text DEFAULT 'ProjectMember', requested_at timestamp, invite_token text, invite_email text,
  ldap boolean, override boolean, member_role_id bigint, created_at timestamp);
INSERT INTO members(id,source_id,created_at,expires_at,requested_at) VALUES
  (1,41,'2019-12-31 23:59:59.123456',NULL,NULL),
  (2,42,NULL,'2099-12-31','2020-01-01 01:00:00');
$2;
ROLLBACK;
SQL
}
for zone in UTC Asia/Kathmandu; do
    e8_access_snapshot "$root" 41,42 fixture
    expected=2019-12-31T23:59:59.123456+00:00
    if [[ $zone == Asia/Kathmandu ]]; then expected=2020-01-01T05:44:59.123456+05:45; fi
    jq -se --arg date "$expected" '
        length==2 and all(.[]; has("created_at") and has("expires_at") and .access_level==20) and
        (.[0] | .source_id==41 and .created_at==$date and .expires_at==null and .forge_import_restricted==false) and
        (.[1] | .source_id==42 and .created_at==null and .expires_at=="2099-12-31" and .forge_import_restricted==true)
    ' "$root/members" >/dev/null
done
