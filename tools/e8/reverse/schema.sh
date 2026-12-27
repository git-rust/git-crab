# shellcheck shell=bash
check_schema_version() {
    local version=$1
    case $version in
        28[4-9]|29[0-9]|30[01]) ;;
        *) echo "Unsupported SQLx migration $version" >&2; return 1 ;;
    esac
}

# The server embeds migrations from its own revision. A separate driver
# checkout can be newer, or lack a previously built candidate's history.
check_candidate_schema() {
    local revision=$1 files version
    [[ $revision =~ ^[0-9a-f]{40}$ ]] || { echo 'Invalid E8_FORGE_SHA' >&2; return 1; }
    if ! files=$(GIT_NO_LAZY_FETCH=1 git ls-tree --name-only "$revision:migrations" 2>/dev/null); then
        echo 'Candidate migrations unavailable locally. Schema check deferred to the restored checkpoint.' >&2
        return 0
    fi
    version=$(awk -F_ '/^[0-9]+_.*[.]sql$/ && $1+0 > v {v=$1+0} END {print v}' <<<"$files")
    check_schema_version "$version"
}

# SQLx stores a SHA-384 digest of the SQL bytes. Check the entire applied
# prefix before using a version number to interpret an offline checkpoint.
check_schema() {
    local dir=$1 version=$2
    check_schema_version "$version" || return 1
    local expected actual
    expected=$(cd "$dir" && LC_ALL=C sha384sum [0-9][0-9][0-9][0-9]_*.sql |
        awk -v end="$version" '{v=substr($2,1,4)+0; if (v<=end) print v, $1}') || return 1
    actual=$(source_sql -F ' ' -c "SELECT version,encode(checksum,'hex') FROM _sqlx_migrations
        WHERE success ORDER BY version") || return 1
    [[ -n $expected && $actual == "$expected" ]] || {
        echo 'SQLx migration history does not match the supported GitCrab schema' >&2
        return 1
    }
}

# Migration 294 added group visits. Older checkpoints store only project visits.
visit_table() {
    if (( $1 >= 294 )); then echo navigation_namespace_visits; else echo navigation_project_visits; fi
}
