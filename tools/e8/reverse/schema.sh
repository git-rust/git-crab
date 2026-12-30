# shellcheck shell=bash
check_schema_version() {
    local version=$1
    case $version in
        28[4-9]|29[0-9]|30[0-9]|31[01]|31[5-9]|320|387|395) ;;
        *)
            if [[ $version =~ ^[0-9]+$ ]]; then
                echo "Unsupported SQLx migration $version" >&2
            else
                echo 'No valid SQLx migration version found.' >&2
            fi
            echo 'Reverse conversion requires a complete SQLx history ending at 284-311 or 315-320, or a pinned tree at 387 or 395.' >&2
            return 1 ;;
    esac
}

# The server embeds migrations from its own revision. A separate driver
# checkout can be newer, or lack a previously built candidate's history.
check_candidate_schema() {
    local revision=$1 files version versions
    [[ $revision =~ ^[0-9a-f]{40}$ ]] || { echo 'Invalid E8_FORGE_SHA' >&2; return 1; }
    if ! files=$(GIT_NO_LAZY_FETCH=1 git ls-tree --name-only "$revision:migrations" 2>/dev/null); then
        if [[ ${2:-} == --require-local ]]; then
            echo 'Candidate migrations unavailable locally. Fetch the server revision in the driver checkout before preparing the lab.' >&2
            return 1
        fi
        echo 'Candidate migrations unavailable locally. Schema check deferred to the restored checkpoint.' >&2
        return 0
    fi
    versions=$(awk -F_ '/^[0-9]+_.*[.]sql$/ {print $1+0}' <<<"$files") || return 1
    version=$(awk '$1>v {v=$1} END {print v}' <<<"$versions") || return 1
    check_schema_version "$version" || return 1
    if (( version > 320 )); then
        local tree
        tree=$(GIT_NO_LAZY_FETCH=1 git rev-parse --verify "$revision:migrations") || return 1
        case "$version:$tree" in
            387:ac2d6c7823aaf7635c90c0a35fd047b5ffbeafc2) ;;
            395:a3f1e6bbc79dba8e37b0745b9ad778d13217ea35) ;;
            *) echo "Unexpected SQLx $version migration tree" >&2; return 1 ;;
        esac
    fi
    check_sqlx_prefix "$version" <<<"$versions" || {
        echo "SQLx migration history does not match the supported GitCrab schema through $version." >&2
        return 1
    }
}

check_sqlx_prefix() {
    local version=$1
    # Pin the complete historical prefix even if both copies omit a file.
    # Integrity checks include the current dump even when replay is unsupported.
    local prefix=$((version < 311 ? version : 311))
    awk -v count="$((258 + prefix - 284))" -v prefix="$prefix" -v end="$version" '
        BEGIN {
            gaps = "95 103 147 149 150 152 155 156 157 160 162 166 167 168 171 172 173 175 177 180 181 182 227 278 282 283"
            gaps = gaps " 312 313 314 329 333 334 335 336 337 342 343 344 345 346 347 348 349 352 353 354 358 359 375 379 380 393"
            split(gaps, missing)
            for (i in missing) absent[missing[i]]=1
            later=311
        }
        $1<=311 {
            n++
            expected++
            while (expected in absent) expected++
            if ($1!=expected && !mismatch) {
                printf "Expected SQLx migration %d, found %d.\n", expected, $1
                mismatch=1
            }
        }
        $1>311 {
            later++
            while (later in absent) later++
            if ($1!=later) {
                printf "Expected SQLx migration %d, found %d.\n", later, $1
                exit 1
            }
            # The suffix must start only after the complete prefix through 311.
            if (n!=count) exit 1
        }
        END {
            if (n!=count) {
                printf "Expected %d migrations through %d, found %d.\n", count, prefix, n
                exit 1
            }
            if (mismatch || later!=(end>311 ? end : 311)) exit 1
        }' >&2
}

# SQLx stores a SHA-384 digest of the SQL bytes. Check the entire applied
# prefix before using a version number to interpret an offline checkpoint.
check_schema() {
    local dir=$1 version=$2 count empty
    check_schema_version "$version" || return 1
    count=$(check_sqlx_history "$dir" "$version") || return 1
    if (( version >= 302 )); then
        # The inventory only lists populated tables. Require both new tables
        # to exist, but never transfer a migration run or its resume state.
        empty=$(source_sql -c 'SELECT NOT EXISTS (SELECT FROM public.migration_runs)
            AND NOT EXISTS (SELECT FROM public.migration_checkpoints)') || return 1
        [[ $empty == t ]] || { echo 'Cannot replay migration state on CE' >&2; return 1; }
    fi
    if (( version >= 303 )); then
        # These E7 relations have no reverse mapping. Check the columns added
        # to existing tables and only reference new tables once they exist.
        local -a unmapped=(
            [303]='SELECT restricted FROM public.gitlab_account_imports'
            [304]='SELECT thread_id, updated_at FROM public.commit_comments'
            [305]='SELECT resolved_by, resolved_at FROM public.issue_notes'
            [306]='SELECT FROM public.snippet_notes'
            [307]='SELECT FROM public.review_note_awards'
            [308]='SELECT FROM public.resource_events'
            [309]='SELECT FROM public.review_context_commits'
            [310]='SELECT FROM public.label_subscriptions'
            [311]='SELECT FROM public.release_milestones'
            [315]='SELECT FROM public.ci_pipelines WHERE name IS NOT NULL'
            [316]='SELECT FROM public.ci_jobs WHERE erased_at IS NOT NULL'
            [317]='SELECT 1 FROM public.ci_resource_groups
                   UNION ALL SELECT 1 FROM public.ci_jobs WHERE resource_group_id IS NOT NULL'
            [318]='SELECT last_edited_by FROM public.wiki_notes'
            [320]='SELECT starred_since FROM public.project_stars'
        )
        local i query='SELECT true'
        for i in "${!unmapped[@]}"; do
            (( i <= version )) || continue
            query+=" AND NOT EXISTS (${unmapped[i]})"
        done
        empty=$(source_sql -c "$query") || return 1
        [[ $empty == t ]] || { echo 'Cannot replay additional project data on CE' >&2; return 1; }
    fi
    if (( version >= 319 )); then
        # Migration 319 repairs slugs in place, leaving the table counts unchanged.
        local page
        [[ -n ${3:-} ]] || { echo 'Missing Git project ID for wiki verification' >&2; return 1; }
        [[ ${4:-} =~ ^[0-9a-f]{40}$ ]] || { echo 'Missing wiki commit for verification' >&2; return 1; }
        page=$(source_sql -v project="$3" -v head="$4" <<'SQL'
SELECT (SELECT count(*) FROM public.wiki_commits)=1
   AND (SELECT count(*) FROM public.wiki_edits)=1
   AND EXISTS (
       SELECT FROM public.wiki_edits e JOIN public.wiki_commits c USING (seq,project_id)
       WHERE e.project_id=:'project'::uuid AND c.sha=:'head' AND e.file_path='Guide.md'
           AND e.slug='Guide' AND e.title='Guide' AND NOT e.removed
           AND e.format='markdown' AND e.content='Review steps' AND e.front_matter='{}'::jsonb
   );
SQL
        ) || return 1
        [[ $page == t ]] || { echo 'Cannot replay unexpected wiki page on CE' >&2; return 1; }
    fi
    if (( version > 320 )); then
        check_early_state "$version" || return 1
        check_late_state || return 1
        if [[ $version == 395 ]]; then
            check_current_state || return 1
        fi
    fi
    echo "$count"
}

# Every recorded migration counts, including failures above the last success.
check_sqlx_history() {
    local dir=$1 version=$2 expected actual
    expected=$(cd "$dir" && LC_ALL=C sha384sum [0-9][0-9][0-9][0-9]_*.sql |
        awk -v end="$version" '
            {v=substr($2,1,4)+0}
            v<=end {print v, $1; last=v}
            END {if (last!=end) exit 1}') || return 1
    actual=$(source_sql -F ' ' -c "SELECT version,CASE WHEN success THEN encode(checksum,'hex') END
        FROM _sqlx_migrations ORDER BY version") || return 1
    if [[ -z $expected || $actual != "$expected" ]] || ! check_sqlx_prefix "$version" <<<"$expected"; then
        echo "SQLx migration history does not match the supported GitCrab schema through $version." >&2
        return 1
    fi
    if [[ $version == 387 || $version == 395 ]]; then
        local digest
        digest=$(sha256sum <<<"$expected") || return 1
        case "$version:${digest%% *}" in
            387:691dbc21ebea6e404b96a982adfdac44072db8c7fc2c9b3b2f79e9f25e5419e1) ;;
            395:d2c643c5049b1d94ddfe8277c70128fbd1a8581538ebe27a176d7f8133909996) ;;
            *) echo "Unexpected SQLx $version checksums" >&2; return 1 ;;
        esac
    fi
    wc -l <<<"$expected"
}

# Include every populated table, even if the recorded migration version is older.
source_inventory() {
    source_sql <<'SQL'
SELECT format('select %L, count(*) from %I.%I having count(*)>0', relname,schemaname,relname)
FROM pg_stat_user_tables WHERE schemaname='public' ORDER BY relname COLLATE "C"
\gexec
SQL
}

# Migration 294 added group visits. Older checkpoints store only project visits.
visit_table() {
    if (( $1 >= 294 )); then echo navigation_namespace_visits; else echo navigation_project_visits; fi
}
