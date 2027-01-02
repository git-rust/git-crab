-- Only stable identifiers, controlled kinds, outcomes and digests leave
-- PostgreSQL. Pending work may not yet have a rendered wire representation.
WITH queued(destination,queue_id,part,source_id,object_kind,object_id,digest,state,receipt) AS (
    SELECT 'project_hook',id,0,event_id::text,event_type,hook_id,
           sha256(convert_to(payload::text,'UTF8')),
           CASE WHEN attempts>0 THEN 'retry' ELSE 'scheduled' END,NULL::text
      FROM pipeline_webhook_deliveries
    UNION ALL
    SELECT 'system_hook',id,0,event_id::text,event_type,hook_id,
           sha256(convert_to(payload::text,'UTF8')),
           CASE WHEN attempts>0 THEN 'retry' ELSE 'scheduled' END,NULL
      FROM system_webhook_deliveries
    UNION ALL
    SELECT CASE WHEN i.slug IN ('emails-on-push','pipelines-email') THEN 'integration_mail' ELSE 'integration' END,
           d.id,d.channel_index,d.event_id::text,d.event_type,d.integration_id,
           sha256(convert_to(d.payload::text,'UTF8')),
           CASE WHEN d.attempts>0 THEN 'retry' ELSE 'scheduled' END,NULL
      FROM integration_deliveries d JOIN integrations i ON i.id=d.integration_id
    UNION ALL
    SELECT 'mail',d.id,0,d.id::text,CASE WHEN issue_iid IS NULL THEN 'merge_request' ELSE 'issue' END,
           coalesce(issue_iid,review_iid),sha256(convert_to(row_to_json(d)::text,'UTF8')),
           CASE WHEN sent_at IS NOT NULL THEN 'delivered'
                WHEN next_attempt IS NULL THEN 'failed'
                WHEN attempts>0 THEN 'retry' ELSE 'scheduled' END,
           CASE WHEN sent_at IS NOT NULL THEN 'sendmail' END
      FROM notification_deliveries d
    UNION ALL
    SELECT 'schedule',s.id,0,s.id||'@'||extract(epoch FROM next_run_at)::text,'project',p.api_id,
           sha256(convert_to(row_to_json(s)::text,'UTF8')),'scheduled',NULL
      FROM ci_pipeline_schedules s JOIN forge_projects p ON p.id=s.project_id WHERE s.active
    UNION ALL
    SELECT 'job',j.id,0,j.id::text,'pipeline',j.pipeline_id,
           sha256(convert_to(row_to_json(j)::text,'UTF8')),
           CASE WHEN j.status='running' THEN 'in_flight' ELSE 'scheduled' END,NULL
      FROM ci_jobs j WHERE j.status IN ('created','pending','running','scheduled') AND NOT retried
), effects AS (
    SELECT e.destination,e.queue_id,e.part,e.source_id,e.object_kind,e.object_id,e.payload_sha256 AS digest,
           'wire' AS digest_kind,e.state,e.receipt
      FROM delivery_effects e
    UNION ALL
    SELECT q.destination,q.queue_id,q.part,q.source_id,q.object_kind,q.object_id,q.digest,
           'queue',q.state,q.receipt
      FROM queued q WHERE NOT EXISTS(
        SELECT FROM delivery_effects e
         WHERE (e.destination,e.queue_id,e.part)=(q.destination,q.queue_id,q.part))
)
SELECT destination,queue_id,part,source_id,object_kind,object_id,
       encode(digest,'hex') AS payload_sha256,digest_kind,state,receipt
  FROM effects ORDER BY destination COLLATE "C",queue_id,part
