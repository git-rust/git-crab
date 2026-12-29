-- Re-read the isolated source after restart. Event IDs determine ordering within
-- each issue but CE allocates its own IDs. Only the aggregate leaves this query.
SELECT encode(sha256(convert_to(jsonb_agg(
    jsonb_build_array(issue_id, author, state, (extract(epoch FROM created_at)*1000000)::bigint)
    ORDER BY issue_id,id)::text, 'UTF8')), 'hex') AS transition_digest
FROM issue_state_events
HAVING count(*)=44
\gset
\echo :transition_digest
