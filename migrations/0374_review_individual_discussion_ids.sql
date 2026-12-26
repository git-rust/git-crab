-- Source addresses identify individual notes without making them resolvable.
ALTER TABLE review_comments ADD COLUMN imported_discussion_id text
    CHECK (imported_discussion_id IS NULL OR (
        imported_discussion_id ~ '^[0-9a-f]{40}$' AND position IS NULL
        AND (thread_id IS NULL OR thread_id = imported_discussion_id)));

-- Keep the column order from 0025, before 0323 added legacy_graphql_id.
CREATE OR REPLACE VIEW review_comment_details AS
SELECT c.id,c.review_id,c.author,c.body,c.created_at,c.updated_at,c.thread_id,c.position,c.original_position,
    coalesce(c.thread_id,c.imported_discussion_id,left(encode(sha256(uuid_send(c.review_id)||int8send(c.id)),'hex'),40)) AS discussion_id,
    jsonb_strip_nulls(jsonb_build_object('type',CASE WHEN c.position IS NOT NULL THEN 'DiffNote'
        WHEN c.thread_id IS NOT NULL THEN 'DiscussionNote' END))
    || jsonb_build_object('resolvable',c.thread_id IS NOT NULL)
    || CASE WHEN c.thread_id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object(
        'resolved',t.resolved_at IS NOT NULL,'resolved_at',t.resolved_at,
        'resolved_by',CASE WHEN a.username IS NOT NULL THEN jsonb_build_object(
            'id',a.api_id,'username',a.username,'name',a.username) END) END
    || CASE WHEN c.position IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('position',c.position) END AS attributes
FROM review_comments c LEFT JOIN review_threads t ON (t.review_id,t.id)=(c.review_id,c.thread_id)
LEFT JOIN accounts a ON a.username=t.resolved_by;
