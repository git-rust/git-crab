# shellcheck shell=bash
# A named pair can coexist with earlier, fenced rehearsals on the same lab.
if [[ -n ${E8_LAB_SLOT:-} ]]; then
    [[ $E8_LAB_SLOT =~ ^e7[0-9a-f]{8}$ ]] || exit 2
    e8_original=e8_${E8_LAB_SLOT}_original
    e8_previous=$e8_original
    e8_converted=e8_${E8_LAB_SLOT}_converted
    e8_destination=$e8_converted
else
    e8_original=e8-324-original
    e8_previous=e8_324_previous
    e8_converted=e8-324-converted
    e8_destination=e8_324_converted
fi

# fixture.sh records both OIDs before renaming the original databases. A
# matching name alone could belong to an older rehearsal on the same host.
require_parked_slot() {
    local port original parked
    port=$(docker port "$CE_REVERSE_CONTAINER" 8080/tcp) || return 1
    [[ $port == "${CE_REVERSE_URL#http://}" ]] || return 1
    original=$(docker exec "$CE_REVERSE_CONTAINER" cat "/var/opt/gitlab/$e8_original/db.oid") || return 1
    parked=$(target_sql -c "SELECT CASE datname WHEN '${e8_previous}_gitlab' THEN 'gitlabhq_production'
        ELSE 'registry' END,oid FROM pg_database
        WHERE datname IN ('${e8_previous}_gitlab','${e8_previous}_registry') AND NOT datallowconn
        ORDER BY 1") || return 1
    [[ $parked == 'gitlabhq_production|'*$'\nregistry|'* && $parked == "$original" ]] || {
        echo 'Missing or mismatched parked CE databases.' >&2
        return 1
    }
}
