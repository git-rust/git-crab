-- Run with psql -X -f tools/e8/test-issue-times.sql on a disposable database.
-- The pre-297 marker has no edit receipt. Replay the 44 state transitions twice.
\set ON_ERROR_STOP on
SET search_path = pg_temp;
SET TIME ZONE 'Asia/Tokyo';
CREATE TEMP TABLE users(id bigint, username text);
INSERT INTO users VALUES (7, 'owner');
CREATE TEMP TABLE issues(id bigint, namespace_id bigint, author_id bigint, created_at timestamp, updated_at timestamp);
INSERT INTO issues VALUES
    (41, 12, 7, '2026-03-01', '2026-03-01'),
    (42, 12, 7, '2026-03-02', '2026-03-02'),
    (43, 13, 7, '2026-03-03', '2026-03-03');
CREATE TEMP TABLE resource_state_events(issue_id bigint, namespace_id bigint, user_id bigint, state integer, created_at timestamp);
CREATE TEMP TABLE notes(id bigint, noteable_id bigint, noteable_type text, author_id bigint, system boolean,
                        created_at timestamp, updated_at timestamp);
CREATE TEMP TABLE system_note_metadata(note_id bigint, action text, created_at timestamp, updated_at timestamp);
CREATE TEMP TABLE internal_ids(usage int, namespace_id bigint, last_value bigint);
INSERT INTO internal_ids VALUES (0, 12, 2), (0, 13, 1);

SELECT json_agg(json_build_object(
    'source', k, 'target', k+40, 'project_id', CASE WHEN k=3 THEN 9 ELSE 8 END,
    'iid', CASE WHEN k=3 THEN 1 ELSE k END, 'last_iid', CASE WHEN k=3 THEN 1 ELSE 3 END,
    'created_at', '2026-01-01T10:00:00+09:00',
    'updated_at', '2026-01-01T10:01:00.123456+09:00'::timestamptz + k*interval '1 second'
)) AS issues FROM generate_series(1,3) k
\gset
SELECT json_agg(json_build_object(
    'issue_id', 1, 'author', 'owner', 'state', CASE WHEN k%2=1 THEN 'closed' ELSE 'reopened' END,
    'created_at', '2026-01-01T10:00:00+09:00'::timestamptz + k*interval '1 second'
) ORDER BY k) AS events FROM generate_series(1,44) k
\gset
\set edit null
\ir reverse/events.sql
\ir reverse/events.sql
DO $$
BEGIN
    IF (SELECT count(*) FROM resource_state_events)<>44 OR
       (SELECT count(*) FROM issues WHERE author_id=7 AND created_at='2026-01-01 01:00:00')<>3
    THEN RAISE EXCEPTION 'Divergent issue creation or history'; END IF;
    IF (SELECT count(*) FROM issues
        WHERE updated_at=timestamp '2026-01-01 01:01:00.123456' + (id-40)*interval '1 second')<>3
    THEN RAISE EXCEPTION 'Reverse recovery lost issue updated_at'; END IF;
END $$;
