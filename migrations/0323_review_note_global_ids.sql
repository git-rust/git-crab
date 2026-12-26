-- A GraphQL NoteID has no parent, so new review comments must share the
-- sequence used by issues, wiki pages and issue edit events. Keep REST IDs
-- and #note_ anchors intact, including on installations with overlapping IDs.
LOCK TABLE review_comments, issue_notes, wiki_notes, issue_edit_events IN ACCESS EXCLUSIVE MODE;
ALTER TABLE review_comments ADD COLUMN legacy_graphql_id bigint;

DO $$
DECLARE
    issue_high bigint;
    review_high bigint;
BEGIN
    SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END
        INTO issue_high FROM issue_notes_id_seq;
    SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END
        INTO review_high FROM review_comments_id_seq;
    EXECUTE format('ALTER SEQUENCE issue_notes_id_seq RESTART WITH %s',
                   greatest(issue_high, review_high) + 1);

    -- Also reserve IDs of deleted issue/wiki notes. A stale mutation must
    -- never be reinterpreted as an edit to a different comment.
    UPDATE review_comments SET legacy_graphql_id = nextval('issue_notes_id_seq')
        WHERE id <= issue_high;
END $$;

CREATE UNIQUE INDEX review_comments_legacy_graphql_id ON review_comments(legacy_graphql_id)
    WHERE legacy_graphql_id IS NOT NULL;
ALTER TABLE review_comments ALTER COLUMN id DROP IDENTITY;
ALTER TABLE review_comments ALTER COLUMN id SET DEFAULT nextval('issue_notes_id_seq');
