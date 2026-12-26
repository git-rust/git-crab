-- Bound each operational sample before aggregating. No payloads, references,
-- identities or URLs leave the database. A full sample is a lower bound.
WITH pending(queue, since, retries) AS (
    (SELECT 'ci', coalesce(pending_at,created_at), 0
       FROM ci_jobs WHERE status='pending' AND bridge_includes IS NULL AND NOT retried
       ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'webhook', available_at, attempts
       FROM pipeline_webhook_deliveries ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'system_webhook', available_at, attempts
       FROM system_webhook_deliveries ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'rebase', queued_at, 0
       FROM review_rebases WHERE completed_at IS NULL ORDER BY queued_at,review_id LIMIT 1001)
), history(queue, failed, retried) AS (
    (SELECT 'ci', status='failed' AND NOT retried, retried FROM ci_jobs
       ORDER BY id DESC LIMIT 1000)
    UNION ALL
    (SELECT 'webhook', response_status !~ '^2[0-9][0-9]$', false
       FROM project_webhook_events ORDER BY id DESC LIMIT 1000)
    UNION ALL
    (SELECT 'system_webhook', response_status !~ '^2[0-9][0-9]$', false
       FROM system_webhook_events ORDER BY id DESC LIMIT 1000)
    UNION ALL
    (SELECT 'rebase', failed, false FROM review_rebases ORDER BY review_id LIMIT 1000)
), backlog AS (
    SELECT queue,count(*) AS depth,min(since) AS oldest,sum(retries) AS retries
      FROM pending GROUP BY queue
), outcomes AS (
    SELECT queue,count(*) FILTER (WHERE failed) AS failures,count(*) FILTER (WHERE retried) AS retries
      FROM history GROUP BY queue
)
SELECT label.queue,coalesce(b.depth,0) AS depth,
       coalesce(b.retries,0)+coalesce(o.retries,0) AS retries,
       coalesce(o.failures,0) AS terminal_failures,
       CASE WHEN b.oldest IS NOT NULL THEN
          greatest(0,floor(extract(epoch FROM statement_timestamp()-b.oldest))::bigint)
       END AS oldest_pending_age_seconds
  FROM (VALUES ('ci'),('webhook'),('system_webhook'),('rebase')) AS label(queue)
  LEFT JOIN backlog b USING(queue)
  LEFT JOIN outcomes o USING(queue)
