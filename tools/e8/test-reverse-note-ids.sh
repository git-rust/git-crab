#!/usr/bin/env bash
# Run with psql access to an isolated PostgreSQL 17 fixture. All writes are temporary.
set -euo pipefail
probe() {
    psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -c "
        SET search_path=pg_temp;
        CREATE TEMP SEQUENCE issue_notes_id_seq START 7;
        CREATE TEMP TABLE review_comments(id bigint,legacy_graphql_id bigint,review_id uuid);
        CREATE TEMP TABLE issue_notes(id bigint,issue_id bigint);
        CREATE TEMP TABLE wiki_notes(id bigint,project_id uuid,page_id bigint);
        CREATE TEMP TABLE issue_edit_events(id bigint,issue_id bigint);
        CREATE TEMP TABLE issue_design_notes(id bigint,discussion_id uuid);
        CREATE TEMP TABLE issue_review_mentions(id bigint,issue_id bigint,review_id uuid);
        INSERT INTO review_comments VALUES (1,NULL,'00000000-0000-0000-0000-000000000001');
        INSERT INTO issue_notes VALUES (2,10);
        INSERT INTO wiki_notes VALUES (3,'00000000-0000-0000-0000-000000000002',1);
        INSERT INTO issue_edit_events VALUES (4,10);
        INSERT INTO issue_design_notes VALUES (5,'00000000-0000-0000-0000-000000000003');
        INSERT INTO issue_review_mentions VALUES (6,20,'00000000-0000-0000-0000-000000000001');
        $1" -f tools/e8/reverse/source-note-ids.sql
}
reject() {
    local error
    if error=$(probe "$1" 2>&1); then
        echo "Expected refusal for $2" >&2
        exit 1
    fi
    grep -Eq "P0001:[[:space:]]+323 $2$" <<<"$error" || { echo "Wrong refusal for $2" >&2; exit 1; }
}
before=$(probe '')
deleted=$(probe 'DELETE FROM issue_review_mentions')
swapped=$(probe 'UPDATE issue_design_notes SET id=6; UPDATE issue_review_mentions SET id=5')
[[ $before =~ ^6[|]6[|][0-9a-f]{64}$ && $deleted =~ ^6[|]5[|][0-9a-f]{64}$ ]]
[[ $swapped =~ ^6[|]6[|][0-9a-f]{64}$ && $swapped != "$before" ]]
# Both issue IDs and both note IDs survive. Only their association changes.
pair='ALTER SEQUENCE issue_notes_id_seq RESTART WITH 8; INSERT INTO issue_notes VALUES (7,20);'
original=$(probe "$pair")
moved=$(probe "$pair UPDATE issue_notes SET issue_id=CASE issue_id WHEN 10 THEN 20 ELSE 10 END")
[[ $original =~ ^7[|]7[|][0-9a-f]{64}$ && $moved =~ ^7[|]7[|][0-9a-f]{64}$ && $moved != "$original" ]]
reject 'UPDATE issue_design_notes SET id=2' 'ambiguous GraphQL note ID'
reject 'UPDATE issue_review_mentions SET id=5' 'ambiguous GraphQL note ID'
reject 'UPDATE review_comments SET legacy_graphql_id=6' 'ambiguous GraphQL note ID'
reject 'UPDATE review_comments SET legacy_graphql_id=7' 'note sequence behind assigned IDs'
reject 'UPDATE issue_design_notes SET id=7' 'note sequence behind assigned IDs'
reject 'ALTER SEQUENCE issue_notes_id_seq RESTART WITH 6' 'note sequence behind assigned IDs'
reject 'UPDATE review_comments SET legacy_graphql_id=7;
    ALTER SEQUENCE issue_notes_id_seq RESTART WITH 8' 'legacy GraphQL alias requires mapping'
reject 'ALTER SEQUENCE issue_notes_id_seq CACHE 2' 'invalid or exhausted note sequence'
reject 'ALTER SEQUENCE issue_notes_id_seq INCREMENT BY 2' 'invalid or exhausted note sequence'
reject 'ALTER SEQUENCE issue_notes_id_seq MAXVALUE 7; SELECT nextval($$issue_notes_id_seq$$)' 'invalid or exhausted note sequence'
reject 'ALTER SEQUENCE issue_notes_id_seq CYCLE' 'invalid or exhausted note sequence'
reject 'UPDATE issue_review_mentions SET id=0' 'invalid note ID'
