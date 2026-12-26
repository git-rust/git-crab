-- Bound each operational sample before aggregating. No payloads, references,
-- identities or URLs leave the database. A full sample is a lower bound.
WITH pending(queue, since, retries) AS (
    (SELECT 'ci', coalesce(pending_at,created_at), 0
       FROM ci_jobs WHERE status='pending' AND bridge_includes IS NULL AND NOT retried
       ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'ci_child', coalesce(pending_at,created_at), 0 FROM ci_jobs
       WHERE status='pending' AND bridge_includes IS NOT NULL AND NOT retried
         AND downstream_pipeline_id IS NULL ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'ci_delayed', coalesce(scheduled_retry_at,scheduled_at), scheduled_denials
       FROM ci_jobs WHERE status='scheduled' AND NOT retried AND scheduled_denials<4
         AND coalesce(scheduled_retry_at,scheduled_at)<=statement_timestamp()
       ORDER BY coalesce(scheduled_retry_at,scheduled_at),pipeline_id LIMIT 1001)
    UNION ALL
    (SELECT 'ci_merge_request', created_at, 0 FROM ci_merge_request_pipeline_requests
       WHERE finished_at IS NULL ORDER BY created_at,id LIMIT 1001)
    UNION ALL
    (SELECT 'schedule', next_run_at, 0 FROM ci_pipeline_schedules
       WHERE active AND next_run_at<=statement_timestamp() ORDER BY next_run_at,id LIMIT 1001)
    UNION ALL
    (SELECT 'webhook', available_at, attempts
       FROM pipeline_webhook_deliveries ORDER BY available_at,id LIMIT 1001)
    UNION ALL
    (SELECT 'system_webhook', available_at, attempts
       FROM system_webhook_deliveries ORDER BY id LIMIT 1001)
    UNION ALL
    (SELECT 'mail', next_attempt, attempts FROM notification_deliveries
       WHERE next_attempt IS NOT NULL ORDER BY next_attempt,id LIMIT 1001)
    UNION ALL
    (SELECT 'integration', available_at, attempts
       FROM integration_deliveries ORDER BY available_at,id LIMIT 1001)
    UNION ALL
    (SELECT 'rebase', queued_at, 0
       FROM review_rebases WHERE completed_at IS NULL ORDER BY queued_at,review_id LIMIT 1001)
    UNION ALL
    (SELECT 'export', requested_at, 0
       FROM project_exports WHERE completed_at IS NULL ORDER BY requested_at LIMIT 1001)
    UNION ALL
    (SELECT 'housekeeping', due_at, 0 FROM project_repository_tasks
       WHERE due_at<=statement_timestamp() ORDER BY due_at LIMIT 1001)
    UNION ALL
    (SELECT 'removal', queued_at, 0 FROM pending_repository_removals ORDER BY queued_at LIMIT 1001)
    UNION ALL
    (SELECT 'package_cleanup', pending_delete_at, 0 FROM (
        (SELECT pending_delete_at FROM generic_packages WHERE pending_delete_at<=statement_timestamp()
           ORDER BY pending_delete_at,id LIMIT 1001)
        UNION ALL
        (SELECT pending_delete_at FROM generic_package_files WHERE pending_delete_at<=statement_timestamp()
           ORDER BY pending_delete_at,id LIMIT 1001)
    ) due ORDER BY pending_delete_at LIMIT 1001)
    UNION ALL
    (SELECT 'registry_cleanup', run_at, 0 FROM container_registry_cleanups
       WHERE run_at<=statement_timestamp() ORDER BY run_at LIMIT 1001)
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
    UNION ALL
    (SELECT 'export', state='failed', false FROM project_exports
       WHERE completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1000)
    UNION ALL
    (SELECT 'mail', state='failed', false FROM delivery_effects
       WHERE destination='mail' ORDER BY queue_id DESC,part DESC LIMIT 1000)
    UNION ALL
    (SELECT 'integration', state='failed', false FROM delivery_effects
       WHERE destination='integration_mail' ORDER BY queue_id DESC,part DESC LIMIT 1000)
), backlog AS (
    SELECT queue,count(*) AS depth,min(since) AS oldest,sum(retries) AS retries
      FROM pending GROUP BY queue
), outcomes AS (
    SELECT queue,count(*) FILTER (WHERE failed) AS failures,count(*) FILTER (WHERE retried) AS retries
      FROM history GROUP BY queue
), labels(queue,destination) AS (
    VALUES ('ci',NULL),('ci_child',NULL),('ci_delayed',NULL),('ci_merge_request',NULL),
           ('schedule',NULL),('webhook','project_hook'),('system_webhook','system_hook'),
           ('mail','mail'),('integration','integration_mail'),('rebase',NULL),('export',NULL),
           ('housekeeping',NULL),('removal',NULL),('package_cleanup',NULL),('registry_cleanup',NULL)
)
SELECT label.queue,coalesce(b.depth,0) AS depth,
       coalesce(b.retries,0)+coalesce(o.retries,0) AS retries,
       coalesce(o.failures,0) AS terminal_failures,
       CASE WHEN b.oldest IS NOT NULL THEN
          greatest(0,floor(extract(epoch FROM statement_timestamp()-b.oldest))::bigint)
       END AS oldest_pending_age_seconds,
       u.uncertain,
       CASE WHEN u.oldest IS NOT NULL THEN
          greatest(0,floor(extract(epoch FROM statement_timestamp()-u.oldest))::bigint)
       END AS oldest_uncertain_age_seconds,
       CASE WHEN label.queue='ci' THEN
          (SELECT count(*) FROM (SELECT id FROM ci_jobs WHERE status='running' ORDER BY deadline_at LIMIT 1001) jobs)
       ELSE 0 END AS running
  FROM labels label
  LEFT JOIN backlog b USING(queue)
  LEFT JOIN outcomes o USING(queue)
  CROSS JOIN LATERAL (
     SELECT count(*) AS uncertain,min(updated_at) AS oldest FROM (
        SELECT updated_at FROM delivery_effects
         WHERE destination=label.destination AND state='uncertain'
         ORDER BY updated_at LIMIT 1001
     ) attempts
  ) u
