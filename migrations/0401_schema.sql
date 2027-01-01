-- Some SQL functions reference tables and views created later in this transaction.
SET LOCAL check_function_bodies = off;

CREATE FUNCTION public.bump_issue_state_version() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    -- Existing writers can still close/reopen by changing the timestamp.
    IF OLD.is_closed = NEW.is_closed AND (OLD.closed_at IS NULL) <> (NEW.closed_at IS NULL) THEN
        NEW.is_closed := NEW.closed_at IS NOT NULL;
    END IF;
    IF OLD.is_closed <> NEW.is_closed THEN
        NEW.state_version := OLD.state_version + 1;
    END IF;
    RETURN NEW;
END $$;

-- A deployment gets its ID when its job first becomes eligible, which can be
-- later than a deployment from a newer pipeline.
CREATE FUNCTION public.ci_job_has_outdated_deployment(job bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(
        SELECT FROM ci_deployment_details current_deployment
        JOIN public.forge_projects p ON p.id=current_deployment.project_id
        JOIN ci_jobs j ON j.id=current_deployment.job_id
        CROSS JOIN LATERAL (
            SELECT d.id,d.sha
            FROM ci_deployment_details d
            WHERE d.environment_id=current_deployment.environment_id AND d.status='success'
            ORDER BY d.finished_at DESC NULLS LAST,d.id DESC
            LIMIT 1
        ) latest
        WHERE current_deployment.job_id=job
          AND p.ci_forward_deployment_enabled
          AND (NOT p.ci_forward_deployment_rollback_allowed OR j.status NOT IN ('success','failed','canceled','skipped'))
          AND current_deployment.id<latest.id AND current_deployment.sha<>latest.sha
    )
$$;

-- Look ahead to upcoming pipelines for oldest/newest first. Ready-first only
-- considers jobs already pending. Do not impose an order within one pipeline.
CREATE FUNCTION public.ci_resource_available(resource_id bigint, candidate bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT resource_id IS NULL OR NOT EXISTS (
        SELECT FROM ci_jobs j JOIN ci_resource_groups g ON g.id=j.resource_group_id
        WHERE g.id=resource_id AND j.status IN ('created','pending','running','canceling')
          AND (j.status IN ('running','canceling')
            OR (NOT j.retried AND (
                (g.process_mode='oldest_first' AND j.pipeline_id<candidate)
                OR (g.process_mode='newest_first' AND j.pipeline_id>candidate)
                OR (g.process_mode='newest_ready_first' AND j.status='pending' AND j.pipeline_id>candidate)
            )))
    )
$$;

CREATE FUNCTION public.clear_integration_deliveries() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    -- Invalidate inherited deliveries when a project or a subgroup overrides
    -- the destination, even if it later restores inheritance before a retry.
    DELETE FROM integration_deliveries d USING integrations src
    WHERE src.id=d.integration_id AND src.slug=NEW.slug AND (
        src.id=NEW.id OR d.project_id=NEW.project_id OR (
            NEW.group_id IS NOT NULL AND src.group_id IS NOT NULL
            AND EXISTS (SELECT FROM public.forge_projects p JOIN namespaces n ON n.id=p.namespace_id
                        WHERE p.id=d.project_id AND NEW.group_id=ANY(n.traversal_ids))
            AND NOT EXISTS (SELECT FROM project_event_integrations(d.project_id,d.event_type)
                            WHERE id=src.id)
        )
    );
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.enqueue_deployment_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_TABLE_NAME = 'ci_deployments' THEN
        PERFORM enqueue_deployment_webhook(NEW.job_id, false);
    ELSE
        PERFORM enqueue_deployment_webhook(NEW.id, false);
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.enqueue_deployment_webhook(attempt bigint, successful boolean) RETURNS void
    LANGUAGE sql
    AS $$
    SELECT enqueue_deployment_webhook_by_id(id,successful)
    FROM ci_deployments WHERE job_id=attempt;
$$;

CREATE FUNCTION public.enqueue_deployment_webhook_by_id(deployment bigint, successful boolean) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE
    project uuid;
    snapshot jsonb;
    event uuid;
BEGIN
    SELECT project_id INTO project FROM ci_deployments WHERE id=deployment AND deleted_at IS NULL;
    IF NOT EXISTS (SELECT FROM project_webhooks WHERE project_id=project AND deployment_events) THEN
        RETURN;
    END IF;

    SELECT jsonb_build_object(
        'object_kind', 'deployment', 'status', d.status, 'status_changed_at', d.updated_at,
        'deployment_id', d.id, 'deployable_id', d.job_id, 'ref', d.ref,
        'environment', e.name, 'environment_slug', e.slug, 'environment_tier', e.tier,
        'environment_external_url', e.external_url, 'short_sha', left(d.sha, 8),
        'project', jsonb_build_object('id', p.api_id, 'name', coalesce(p.display_name,p.name),
            'description', p.description, 'namespace', n.name, 'default_branch', p.default_branch,
            'visibility_level', CASE p.visibility WHEN 'public' THEN 20 WHEN 'internal' THEN 10 ELSE 0 END,
            'path_with_namespace', p.owner || '/' || p.name),
        'user', jsonb_build_object('id', a.api_id, 'name', a.username, 'username', a.username),
        'sha', d.sha
    ) INTO snapshot
    FROM ci_deployment_details d JOIN ci_environments e ON e.id=d.environment_id
    JOIN public.forge_projects p ON p.id=d.project_id JOIN namespaces n ON n.id=p.namespace_id
    JOIN accounts a ON a.username=d.actor
    WHERE d.id=deployment AND d.status IN ('running','blocked','success','failed','canceled')
      AND (d.status='success')=successful;
    IF snapshot IS NULL THEN
        RETURN;
    END IF;

    event := gen_random_uuid();
    WITH destinations AS MATERIALIZED (
        SELECT id FROM project_webhooks WHERE project_id=project AND deployment_events
        ORDER BY id FOR SHARE
    )
    INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,event_type,payload)
        SELECT id,event,'deployment',snapshot FROM destinations;
END;
$$;

-- A single event can have both destinations. Only service integrations
-- receive the original hook document. Chat rows only store the fields
-- used to render a message, and some updates have no chat message.
-- Chat notifications only contain the final status. Datadog instead receives
-- the regular pipeline hook on every status transition, including retries.
CREATE FUNCTION public.enqueue_integration_event(target uuid, kind text, snapshot jsonb) RETURNS void
    LANGUAGE sql
    AS $$
    -- Lock in ID order, as for project hooks. A concurrent configuration
    -- change must either clear this row or prevent its insertion.
    WITH destinations AS MATERIALIZED (
        SELECT i.id FROM project_event_integrations(target,kind) selected
        JOIN integrations i ON i.id=selected.id AND i.updated_at=selected.updated_at
        WHERE i.slug <> 'datadog'
        ORDER BY i.id FOR SHARE OF i
    )
    INSERT INTO integration_deliveries(integration_id,project_id,event_type,payload)
    SELECT id,target,kind,snapshot FROM destinations
$$;

CREATE FUNCTION public.enqueue_integration_event(target uuid, kind text, snapshot jsonb, hook jsonb) RETURNS void
    LANGUAGE sql
    AS $$
    WITH destinations AS MATERIALIZED (
        SELECT i.id, integration_uses_webhook_payload(i.slug,kind) AS use_hook,
               integration_probes_tracker(i.slug,kind) AS probe
        FROM project_event_integrations(target,kind) selected
        JOIN integrations i ON i.id=selected.id AND i.updated_at=selected.updated_at
        ORDER BY i.id FOR SHARE OF i
    )
    INSERT INTO integration_deliveries(integration_id,project_id,event_type,payload)
    SELECT id,target,kind,CASE WHEN probe THEN '{}'::jsonb WHEN use_hook THEN hook ELSE snapshot END
    FROM destinations WHERE probe OR use_hook OR snapshot IS NOT NULL
$$;

CREATE FUNCTION public.enqueue_job_webhook() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    project uuid;
    snapshot jsonb;
    event uuid;
    datadog boolean;
BEGIN
    IF NEW.bridge_includes IS NOT NULL OR
       (TG_OP = 'UPDATE' AND (NEW.status IS NOT DISTINCT FROM OLD.status OR
          NEW.status NOT IN ('pending', 'running', 'success', 'failed', 'canceled')))
    THEN
        RETURN NEW;
    END IF;

    SELECT project_id INTO project FROM ci_pipelines WHERE id=NEW.pipeline_id;
    SELECT EXISTS (SELECT FROM project_event_integrations(project,'job')
                   WHERE slug='datadog') INTO datadog;
    IF NOT datadog AND NOT EXISTS (
        SELECT FROM project_webhooks WHERE project_id=project AND job_events
    ) THEN
        RETURN NEW;
    END IF;

    event := gen_random_uuid();
    SELECT jsonb_build_object(
        'object_kind', 'build', 'ref', c.branch, 'tag', c.tag, 'before_sha', c.before_sha, 'sha', c.sha,
        'build_id', NEW.id, 'build_name', NEW.name, 'build_stage', NEW.stage, 'build_status', NEW.status,
        'build_created_at', NEW.created_at, 'build_started_at', NEW.started_at,
        'build_finished_at', NEW.finished_at,
        'build_created_at_iso', to_char(NEW.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
        'build_started_at_iso', to_char(NEW.started_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
        'build_finished_at_iso', to_char(NEW.finished_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
        'build_duration', extract(epoch FROM NEW.finished_at-NEW.started_at),
        'build_queued_duration', extract(epoch FROM NEW.started_at-NEW.pending_at),
        'build_allow_failure', NEW.allow_failure,
        'build_failure_reason', coalesce(NEW.failure_reason, 'unknown_failure'),
        'pipeline_id', c.id,
        'retries_count', (SELECT count(*) FROM ci_jobs j WHERE j.pipeline_id=c.id AND j.name=NEW.name
                            AND j.retried AND j.id<NEW.id),
        'runner', CASE WHEN r.id IS NOT NULL THEN jsonb_build_object(
            'id', r.id, 'description', r.description, 'runner_type', 'project_type',
            'active', NOT r.paused, 'is_shared', false, 'tags', r.tags) END,
        'project_id', p.api_id, 'project_name', p.owner || ' / ' || coalesce(p.display_name,p.name),
        'user', jsonb_build_object('id', a.api_id, 'username', a.username, 'name', a.username),
        'commit', jsonb_build_object('id', c.id, 'sha', c.sha),
        'repository', jsonb_build_object('name', coalesce(p.display_name,p.name), 'description', p.description,
            'visibility_level', CASE p.visibility WHEN 'public' THEN 20 WHEN 'internal' THEN 10 ELSE 0 END),
        'project', jsonb_build_object('id', p.api_id, 'name', coalesce(p.display_name,p.name),
            'path_with_namespace', p.owner || '/' || p.name, 'default_branch', p.default_branch),
        'environment', CASE WHEN NEW.environment IS NOT NULL THEN jsonb_build_object(
            'name', NEW.environment->'name', 'action', NEW.environment->'action') END
    ) || CASE WHEN parent.id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object(
        'source_pipeline', jsonb_build_object('pipeline_id', parent.id, 'job_id', bridge.id,
            'project', jsonb_build_object('id', p.api_id, 'path_with_namespace', p.owner || '/' || p.name))
    ) END INTO snapshot
    FROM ci_pipelines c JOIN public.forge_projects p ON p.id=c.project_id
    JOIN accounts a ON a.username=coalesce(NEW.retry_actor,c.actor)
    LEFT JOIN ci_project_runners r ON r.id=NEW.runner_id
    LEFT JOIN ci_jobs bridge ON c.source='parent_pipeline' AND bridge.downstream_pipeline_id=c.id
    LEFT JOIN ci_pipelines parent ON parent.id=bridge.pipeline_id AND parent.project_id=c.project_id
    WHERE c.id=NEW.pipeline_id;

    WITH destinations AS MATERIALIZED (
        SELECT id FROM project_webhooks WHERE project_id=project AND job_events
        ORDER BY id FOR SHARE
    )
    INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,event_type,payload)
        SELECT id,event,'job',snapshot FROM destinations;
    IF datadog THEN
        PERFORM enqueue_integration_event(project,'job',NULL,snapshot);
        -- A trace notification is metadata only. The receiver must authenticate
        -- independently to read the trace using the regular project API.
        IF NEW.status IN ('success','failed','canceled') AND octet_length(NEW.trace)>0 THEN
            PERFORM enqueue_integration_event(project,'archive_trace',NULL,jsonb_build_object(
                'object_kind','archive_trace','build_id',NEW.id,'pipeline_id',NEW.pipeline_id,
                'project',snapshot->'project'));
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.enqueue_pipeline_integration() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    snapshot jsonb;
    previous text;
BEGIN
    IF (TG_OP='UPDATE' AND NEW.status IS NOT DISTINCT FROM OLD.status)
        OR NOT EXISTS (SELECT FROM project_event_integrations(NEW.project_id,'pipeline'))
    THEN
        RETURN NEW;
    END IF;
    -- As in Ci::Ref, a child or an out-of-order completion cannot break
    -- or fix the ref. Both lookups use ci_pipelines_artifact_ref.
    IF NEW.child_depth=0 AND NOT EXISTS (
        SELECT FROM ci_pipelines c WHERE c.project_id=NEW.project_id
            AND c.branch=NEW.branch AND c.tag=NEW.tag AND c.child_depth=0
            AND c.id>NEW.id AND c.status IN ('failed','success','canceled','skipped')
    ) THEN
        previous := coalesce(NEW.previous_terminal_status, (
            SELECT CASE WHEN c.status IN ('failed','success')
                        THEN c.status ELSE c.previous_terminal_status END
            FROM ci_pipelines c WHERE c.project_id=NEW.project_id
                AND c.branch=NEW.branch AND c.tag=NEW.tag AND c.child_depth=0
                AND c.id<NEW.id AND (c.status IN ('failed','success') OR c.previous_terminal_status IS NOT NULL)
            ORDER BY c.id DESC LIMIT 1
        ));
    END IF;
    SELECT jsonb_build_object(
        'ref', NEW.branch, 'tag', NEW.tag, 'protected', NEW.protected_ref,
        'default_branch', p.default_branch, 'name', coalesce(p.display_name,p.name),
        'namespace', n.name, 'path', p.owner || '/' || p.name,
        'username', a.username, 'user', coalesce(a.display_name,a.username), 'user_id', a.api_id,
        'pipeline_id', NEW.id, 'status', NEW.status, 'sha', NEW.sha,
        'commit_title', (SELECT commit_title FROM push_events WHERE receipt=NEW.push_receipt),
        'duration', greatest(0,floor(extract(epoch FROM NEW.updated_at - NEW.created_at))),
        'finished_at', floor(extract(epoch FROM NEW.updated_at)),
        'previous_status', previous,
        'failed_jobs', coalesce((
            SELECT jsonb_agg(jsonb_build_object('id', j.id, 'name', j.name, 'stage', j.stage)
                             ORDER BY j.id DESC)
            FROM ci_commit_statuses j WHERE j.pipeline_id=NEW.id AND j.status='failed'
                AND NOT j.retried AND j.bridge_includes IS NULL
        ),'[]'::jsonb)
    ) INTO snapshot
    FROM public.forge_projects p JOIN namespaces n ON n.id=p.namespace_id
    JOIN accounts a ON a.username=NEW.actor WHERE p.id=NEW.project_id;
    PERFORM enqueue_integration_event(NEW.project_id,'pipeline',snapshot);
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.enqueue_pipeline_webhook() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    snapshot jsonb;
    event uuid;
    datadog boolean;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;
    END IF;
    SELECT EXISTS (SELECT FROM project_event_integrations(NEW.project_id,'pipeline')
                   WHERE slug='datadog') INTO datadog;
    IF NOT datadog AND NOT EXISTS (
        SELECT FROM project_webhooks WHERE project_id=NEW.project_id AND pipeline_events
    ) THEN
        RETURN NEW;
    END IF;
    event := gen_random_uuid();
    SELECT jsonb_build_object(
        'object_kind', 'pipeline',
        'object_attributes', jsonb_build_object(
            'id', NEW.id, 'iid', NEW.iid, 'ref', NEW.branch,
            'ref_status_name', CASE WHEN NEW.tag THEN 'tag' ELSE 'branch' END,
            'tag', NEW.tag, 'sha', NEW.sha, 'before_sha', NEW.before_sha,
            'source', NEW.source, 'status', NEW.status, 'protected_ref', NEW.protected_ref,
            'default_branch', NEW.branch=p.default_branch AND NOT NEW.tag,
            'created_at', NEW.created_at,
            'finished_at', CASE WHEN NEW.status IN ('success','failed','skipped','canceled') THEN NEW.updated_at END,
            'root_pipeline_id', CASE WHEN NEW.source <> 'parent_pipeline' THEN NEW.id END
        ),
        'project', jsonb_build_object('id', p.api_id, 'name', coalesce(p.display_name,p.name),
            'path_with_namespace', p.owner || '/' || p.name, 'default_branch', p.default_branch),
        'user', jsonb_build_object('id', a.api_id, 'username', a.username, 'name', a.username),
        'commit', jsonb_build_object('id', NEW.sha),
        'merge_request', NULL,
        'builds', pipeline_hook_builds(NEW.id,false)
    ) INTO snapshot
    FROM public.forge_projects p JOIN accounts a ON a.username=NEW.actor WHERE p.id=NEW.project_id;
    -- Serialize the snapshot with updates that change the destination or
    -- disable the hook. Those updates clear the old queue while holding the
    -- same hook row lock.
    WITH destinations AS MATERIALIZED (
        SELECT id FROM project_webhooks WHERE project_id=NEW.project_id AND pipeline_events
        ORDER BY id FOR SHARE
    )
    INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,payload)
        SELECT id,event,snapshot FROM destinations;
    IF datadog THEN
        PERFORM enqueue_integration_event(NEW.project_id,'pipeline',NULL,
            snapshot || jsonb_build_object('builds', pipeline_hook_builds(NEW.id,true)));
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.forge_can_read_internal(viewer text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(SELECT FROM accounts WHERE username=viewer AND external IS DISTINCT FROM true)
$$;

CREATE FUNCTION public.forge_can_read_internal_issue_notes(viewer text, pid uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(SELECT FROM project_access a WHERE a.id=pid AND a.actor=viewer
        AND greatest(a.direct_level,a.group_level)>=20)
$$;

CREATE FUNCTION public.forge_can_read_issue_upload(viewer text, pid uuid, issue bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $_$
    SELECT issue IS NULL OR (
        forge_can_read_internal_issue_notes(viewer,pid)
        AND EXISTS(SELECT FROM forge_readable_issues(viewer,pid) i WHERE i.id=$3)
    )
$_$;

CREATE FUNCTION public.forge_check_assignee() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE who text := coalesce(NEW.member_name,NEW.owner_name);
BEGIN
    PERFORM 1 FROM accounts WHERE username=who FOR NO KEY UPDATE;
    IF NOT EXISTS(SELECT FROM project_access WHERE id=NEW.project_id AND actor=who) THEN
        RAISE EXCEPTION 'assignee lost access' USING ERRCODE='foreign_key_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_check_issue_assignee() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE who text := coalesce(NEW.member_name,NEW.owner_name);
BEGIN
    PERFORM 1 FROM accounts WHERE username=who FOR NO KEY UPDATE;
    IF NOT EXISTS(SELECT FROM project_membership WHERE id=NEW.project_id AND actor=who) THEN
        RAISE EXCEPTION 'assignee lost access' USING ERRCODE='foreign_key_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_check_planning_label() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE allowed boolean;
BEGIN
    IF NEW.label_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME='project_board_lists' AND NEW.project_id IS NULL THEN
        SELECT EXISTS (
            SELECT FROM project_labels l JOIN namespaces g ON g.id=NEW.group_id
            WHERE l.id=NEW.label_id AND g.traversal_ids @> ARRAY[l.group_id]
        ) INTO allowed;
    ELSE
        SELECT EXISTS (SELECT FROM project_labels l WHERE l.id=NEW.label_id
            AND forge_planning_scope(NEW.project_id,l.project_id,l.group_id)) INTO allowed;
    END IF;
    IF NOT allowed THEN
        RAISE EXCEPTION 'Label is outside the planning scope' USING ERRCODE='23503';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_check_planning_milestone() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.milestone_id IS NOT NULL AND NOT EXISTS (
        SELECT FROM project_milestones m WHERE m.id=NEW.milestone_id
            AND forge_planning_scope(NEW.project_id,m.project_id,m.group_id)
    ) THEN
        RAISE EXCEPTION 'Milestone is outside the planning scope' USING ERRCODE='23503';
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_check_profile_emails() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    address TEXT;
BEGIN
    IF TG_TABLE_NAME = 'accounts' THEN
        IF TG_OP = 'UPDATE' AND NEW.primary_email IS NOT DISTINCT FROM OLD.primary_email THEN
            RETURN NEW;
        END IF;
        address := lower(NEW.primary_email);
        NEW.primary_email_verified_at := CASE WHEN address IS NOT NULL THEN clock_timestamp() END;
        IF address IS NULL THEN
            RETURN NEW;
        END IF;
    ELSE
        address := lower(NEW.email);
    END IF;
    PERFORM pg_advisory_xact_lock(41032, hashtext(address));
    DELETE FROM account_secondary_emails
        WHERE lower(email) = address AND confirmed_at IS NULL
          AND created_at <= clock_timestamp() - interval '3 days';
    IF TG_TABLE_NAME = 'accounts' THEN
        IF EXISTS(SELECT FROM account_secondary_emails WHERE lower(email) = address) THEN
            RAISE unique_violation USING MESSAGE = 'Email address has already been taken';
        END IF;
    ELSIF EXISTS(SELECT FROM accounts WHERE lower(primary_email) = address)
       OR EXISTS(SELECT FROM account_registrations WHERE lower(email) = address) THEN
        RAISE unique_violation USING MESSAGE = 'Email address has already been taken';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.forge_ci_artifacts_released(pipeline_id bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    WITH RECURSIVE parents(id, project_id, branch, tag, child_depth, status,
                           keep_latest_artifact, push_receipt, created_at, effective_ref) AS (
        SELECT id, project_id, branch, tag, child_depth, status,
               keep_latest_artifact, push_receipt, created_at, coalesce(merge_request_ref, branch)
        FROM ci_pipelines WHERE id=pipeline_id
        UNION ALL
        SELECT p.id, p.project_id, p.branch, p.tag, p.child_depth, p.status,
               p.keep_latest_artifact, p.push_receipt, p.created_at, coalesce(p.merge_request_ref, p.branch)
        FROM parents child
        JOIN ci_jobs bridge ON bridge.downstream_pipeline_id=child.id
        JOIN ci_pipelines p ON p.id=bridge.pipeline_id
        WHERE p.project_id=child.project_id AND p.child_depth=child.child_depth-1
    )
    SELECT EXISTS (
        SELECT FROM parents root WHERE root.child_depth=0 AND (
            NOT root.keep_latest_artifact OR EXISTS (
                SELECT FROM push_events deleted
                WHERE deleted.project_id=root.project_id AND deleted.branch=root.branch
                  AND root.effective_ref=root.branch
                  AND deleted.tag=root.tag AND deleted.new_oid IS NULL AND deleted.old_oid IS NOT NULL
                  AND deleted.created_at>=coalesce(
                      (SELECT pushed.created_at FROM push_events pushed WHERE pushed.receipt=root.push_receipt),
                      root.created_at
                  )
            ) OR EXISTS (
                SELECT FROM ci_pipelines newer
                WHERE newer.project_id=root.project_id AND newer.branch=root.branch AND newer.tag=root.tag
                  AND coalesce(newer.merge_request_ref, newer.branch)=root.effective_ref
                  AND newer.id>root.id AND newer.child_depth=0
                  AND newer.status IN ('success','failed','canceled','skipped','manual')
                  AND root.status IN ('success','failed','canceled','skipped','manual')
                  AND (root.status<>'success' OR newer.status='success')
            )
        )
    );
$$;

-- A newly claimed namespace must not route a Git client to projects left by
-- the previous owner. Match a whole path segment, including literal underscores.
CREATE FUNCTION public.forge_claim_project_path() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM project_redirects WHERE full_path=NEW.full_path;
    IF NEW.namespace_id IS NOT NULL THEN
        DELETE FROM project_redirects WHERE starts_with(full_path,NEW.full_path||'/');
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_cleanup_assignments() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM forge_prune_assignments(OLD.username);
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_cutover_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'cutover is frozen' USING ERRCODE='25006';
END;
$$;

CREATE FUNCTION public.forge_default_group_creation() RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT can_create_group FROM instance_settings
$$;

CREATE FUNCTION public.forge_default_projects_limit() RETURNS integer
    LANGUAGE sql STABLE
    AS $$
    SELECT default_projects_limit FROM instance_settings
$$;

CREATE FUNCTION public.forge_default_syntax_highlighting_theme() RETURNS bigint
    LANGUAGE sql STABLE
    AS $$
    SELECT default_syntax_highlighting_theme::bigint FROM instance_settings WHERE singleton
$$;

CREATE FUNCTION public.forge_deletion_days() RETURNS integer
    LANGUAGE sql STABLE
    AS $$
    SELECT deletion_adjourned_period FROM instance_settings
$$;

CREATE FUNCTION public.forge_discussion_id() RETURNS text
    LANGUAGE sql
    AS $$
    SELECT left(encode(sha256(uuid_send(gen_random_uuid())), 'hex'), 40)
$$;

-- Lifecycle events are snapshotted at mutation time, before the actor, path or role changes again.
CREATE FUNCTION public.forge_enqueue_system_lifecycle(payload jsonb) RETURNS void
    LANGUAGE sql
    AS $$
    INSERT INTO system_webhook_deliveries(hook_id,payload)
    SELECT id,payload FROM system_webhooks ORDER BY id FOR SHARE;
$$;

CREATE SEQUENCE public.projects_id_seq;

CREATE TABLE public.projects (
    storage_id uuid DEFAULT gen_random_uuid() NOT NULL,
    owner text NOT NULL,
    path character varying NOT NULL,
    ready boolean DEFAULT false NOT NULL,
    id bigint DEFAULT nextval('public.projects_id_seq'::regclass) NOT NULL,
    default_branch text DEFAULT 'main' NOT NULL,
    import_digest bytea,
    name character varying,
    description text DEFAULT '' NOT NULL,
    seed_readme boolean DEFAULT false NOT NULL,
    require_resolved_discussions boolean DEFAULT false NOT NULL,
    namespace_id bigint NOT NULL,
    squash_option text DEFAULT 'default_off' NOT NULL,
    -- NULL leaves the merge strategy to the individual request.
    merge_method text,
    visibility text DEFAULT 'private' NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_activity_at timestamp with time zone DEFAULT now() NOT NULL,
    topics text[] DEFAULT '{}'::text[] NOT NULL,
    pipeline_variable_role text DEFAULT 'developer' NOT NULL,
    packages_enabled boolean DEFAULT true NOT NULL,
    package_registry_level text DEFAULT 'enabled' NOT NULL,
    archived boolean DEFAULT false NOT NULL,
    deletion_marked_at timestamp with time zone,
    original_slug text,
    original_title text,
    wiki_access_level text DEFAULT 'enabled' NOT NULL,
    build_timeout integer,
    snippets_access_level text DEFAULT 'enabled' NOT NULL,
    public_jobs boolean,
    builds_access_level text,
    merge_requests_access_level text,
    repository_access_level text DEFAULT 'enabled',
    releases_access_level text DEFAULT 'enabled' NOT NULL,
    container_registry_access_level text DEFAULT 'enabled' NOT NULL,
    ci_allow_fork_pipelines_to_run_in_parent_project boolean DEFAULT true NOT NULL,
    ci_separated_caches boolean DEFAULT true NOT NULL,
    jobs_cache_index integer,
    keep_latest_artifact boolean DEFAULT true NOT NULL,
    ci_forward_deployment_enabled boolean DEFAULT true NOT NULL,
    ci_forward_deployment_rollback_allowed boolean DEFAULT true NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    -- Repository creation and import use non-null text even when the API returns null.
    description_is_null boolean DEFAULT false NOT NULL,
    issues_access_level text DEFAULT 'enabled' NOT NULL,
    deletion_marked_by text,
    purge_requested boolean DEFAULT false NOT NULL,
    pages_access_level text DEFAULT 'private' NOT NULL,
    pages_unique_domain_enabled boolean DEFAULT true NOT NULL,
    pages_suffix text DEFAULT "left"(replace((gen_random_uuid())::text, '-'::text, ''::text), 12) NOT NULL,
    pages_https_only boolean DEFAULT false NOT NULL,
    -- A NULL project follows its immediate namespace. CE subgroups have their
    -- own default, independent of their parent's LFS preference.
    lfs_enabled boolean,
    feature_flags_minimum_role text DEFAULT 'developer' NOT NULL,
    shared_runners_enabled boolean DEFAULT true NOT NULL,
    remove_source_branch_after_merge boolean DEFAULT true NOT NULL,
    request_access_enabled boolean DEFAULT true NOT NULL,
    skip_branch_pipelines_for_mrs boolean DEFAULT false NOT NULL,
    group_runners_enabled boolean DEFAULT true NOT NULL
);

ALTER SEQUENCE public.projects_id_seq OWNED BY public.projects.id;

CREATE VIEW public.forge_projects WITH (security_invoker = true) AS
 SELECT storage_id AS id,
    owner,
    path AS name,
    ready,
    id AS api_id,
    default_branch,
    import_digest,
    name AS display_name,
    description,
    seed_readme,
    require_resolved_discussions,
    namespace_id,
    squash_option,
    merge_method,
    visibility,
    created_at,
    last_activity_at,
    topics,
    pipeline_variable_role,
    packages_enabled,
    package_registry_level,
    archived,
    deletion_marked_at,
    original_slug,
    original_title,
    wiki_access_level,
    build_timeout,
    snippets_access_level,
    public_jobs,
    builds_access_level,
    merge_requests_access_level,
    repository_access_level,
    releases_access_level,
    container_registry_access_level,
    ci_allow_fork_pipelines_to_run_in_parent_project,
    ci_separated_caches,
    jobs_cache_index,
    keep_latest_artifact,
    ci_forward_deployment_enabled,
    ci_forward_deployment_rollback_allowed,
    updated_at,
    description_is_null,
    issues_access_level,
    deletion_marked_by,
    purge_requested,
    pages_access_level,
    pages_unique_domain_enabled,
    pages_suffix,
    pages_https_only,
    lfs_enabled,
    feature_flags_minimum_role,
    shared_runners_enabled,
    remove_source_branch_after_merge,
    request_access_enabled,
    skip_branch_pipelines_for_mrs,
    group_runners_enabled
   FROM public.projects;

CREATE FUNCTION public.forge_enqueue_system_project_snapshot(item public.projects, kind text, previous_path text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql
    AS $$
DECLARE scope namespaces%ROWTYPE;
DECLARE payload jsonb;
DECLARE owner_name text;
DECLARE owner_email text;
DECLARE owners jsonb;
BEGIN
    IF NOT item.ready OR NOT EXISTS(SELECT FROM system_webhooks) THEN RETURN; END IF;
    SELECT * INTO scope FROM namespaces WHERE id=item.namespace_id;
    IF scope.kind='user' THEN
        SELECT coalesce(display_name,username),coalesce(nullif(public_email,''),'[REDACTED]')
        INTO owner_name,owner_email FROM accounts WHERE username=scope.personal_owner;
    ELSE
        owner_name := scope.name;
        owner_email := '';
    END IF;
    SELECT coalesce(jsonb_agg(jsonb_build_object('name',coalesce(a.display_name,a.username),
        'email',coalesce(nullif(a.public_email,''),'[REDACTED]')) ORDER BY a.api_id),'[]'::jsonb)
    INTO owners FROM namespace_membership m JOIN accounts a ON a.username=m.actor
    WHERE m.namespace_id=item.namespace_id AND m.access_level=50;
    payload := jsonb_build_object('event_name',kind,'name',coalesce(item.name,item.path),
        'path',item.path,'path_with_namespace',item.owner||'/'||item.path,'project_id',item.id,
        'project_namespace_id',item.namespace_id,'owner_name',owner_name,'owner_email',owner_email,
        'owners',owners,'project_visibility',item.visibility,'created_at',forge_system_hook_time(item.created_at),
        'updated_at',forge_system_hook_time(statement_timestamp()));
    IF previous_path IS NOT NULL THEN
        payload := payload||jsonb_build_object('old_path_with_namespace',previous_path);
    END IF;
    PERFORM forge_enqueue_system_lifecycle(payload);
END $$;

CREATE TABLE public.ci_project_runners (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_project_runners_id_seq),
    project_id uuid NOT NULL,
    creator text NOT NULL,
    uuid uuid DEFAULT gen_random_uuid() NOT NULL,
    token_digest bytea NOT NULL,
    description text NOT NULL,
    tags text[] DEFAULT '{}'::text[] NOT NULL,
    paused boolean DEFAULT false NOT NULL,
    run_untagged boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    maximum_timeout integer,
    access_level text DEFAULT 'not_protected' NOT NULL
);

CREATE FUNCTION public.forge_filtered_project_runners(project uuid, paused_filter boolean, status_filter text) RETURNS SETOF public.ci_project_runners
    LANGUAGE sql STABLE
    AS $$
    SELECT r.* FROM ci_project_runners r
    WHERE r.project_id=project AND (paused_filter IS NULL OR r.paused=paused_filter)
      AND CASE
        WHEN status_filter IS NULL THEN true
        WHEN status_filter='active' THEN NOT r.paused
        WHEN status_filter='paused' THEN r.paused
        ELSE (SELECT CASE status_filter
            WHEN 'online' THEN m.seen>now()-interval '2 hours'
            WHEN 'offline' THEN m.seen<=now()-interval '2 hours'
            WHEN 'never_contacted' THEN m.seen IS NULL
            WHEN 'stale' THEN greatest(r.created_at,m.seen)<=now()-interval '7 days'
            ELSE false END
            FROM (SELECT max(contacted_at) seen FROM ci_runner_managers WHERE runner_id=r.id) m)
      END
$$;

CREATE FUNCTION public.forge_group_archived(group_id bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(SELECT FROM namespaces n JOIN namespaces ancestor ON ancestor.id=ANY(n.traversal_ids)
        WHERE n.id=group_id AND ancestor.archived)
$$;

-- A reader of a membership list needs the end date of the effective role.
-- Equal roles last until the latest grant ends, and a permanent grant wins a tie.
CREATE FUNCTION public.forge_group_member_term(scope_id bigint, who text) RETURNS TABLE(level integer, until_date date)
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$
    SELECT access_level,expires_at FROM forge_group_grants
    WHERE namespace_id=scope_id AND actor=who
    ORDER BY access_level DESC,expires_at DESC NULLS FIRST LIMIT 1
$$;

CREATE FUNCTION public.forge_group_pending_deletion(group_id bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(
        SELECT FROM namespaces n JOIN namespaces ancestor ON ancestor.id=ANY(n.traversal_ids)
        WHERE n.id=group_id AND ancestor.deletion_marked_at IS NOT NULL
    )
$$;

-- The CE home widget includes authored and assigned MRs in its first tab.
CREATE FUNCTION public.forge_home_review_candidates(viewer text) RETURNS TABLE(project_id uuid, id uuid, iid bigint, source_branch text, target_branch text, assigned boolean, requested boolean, approved_sha text)
    LANGUAGE sql STABLE
    AS $$
    SELECT r.project_id,r.id,r.iid,r.source_branch,r.target_branch,
        r.author=viewer OR coalesce(a.member_name,a.owner_name,'')=viewer,
        v.username IS NOT NULL,ap.head_sha
    FROM reviews r JOIN project_access p ON p.id=r.project_id AND p.actor=viewer
    LEFT JOIN review_assignees a ON a.project_id=r.project_id AND a.review_iid=r.iid
    LEFT JOIN review_reviewers v ON v.project_id=r.project_id AND v.review_iid=r.iid AND v.username=viewer
    LEFT JOIN review_approvals ap ON ap.review_id=r.id AND ap.username=v.username
    WHERE r.author=viewer OR coalesce(a.member_name,a.owner_name,'')=viewer OR v.username IS NOT NULL
$$;

-- Match the latest action at or before the requested version, also for
-- unchanged files, without confusing a deletion with an earlier revision.
CREATE FUNCTION public.forge_issue_designs(viewer text, pid uuid, issue bigint, version bigint) RETURNS TABLE(design_id bigint, filename text, iid bigint, event text, sha text, base_sha text, action_version bigint, position_value integer)
    LANGUAGE sql STABLE
    AS $$
    WITH selected AS (
        SELECT v.id,v.sha,v.parent_sha,v.issue_id,i.iid
        FROM forge_readable_issues(viewer,pid) i
        JOIN issue_design_versions v ON v.issue_id=i.id
        WHERE i.id=issue AND (version IS NULL OR v.id=version)
        ORDER BY v.id DESC LIMIT 1
    )
    SELECT d.id,d.filename,s.iid,
        CASE WHEN a.version_id=s.id THEN a.event ELSE 'none' END,
        s.sha,coalesce(s.parent_sha,(SELECT p.sha FROM issue_design_versions p WHERE p.issue_id=s.issue_id
            AND p.id<s.id ORDER BY p.id DESC LIMIT 1),repeat('0',40)),
        a.version_id,d.relative_position
    FROM selected s JOIN issue_designs d ON d.issue_id=s.issue_id
    JOIN LATERAL (
        SELECT da.version_id,da.event FROM issue_design_actions da
        WHERE da.design_id=d.id AND da.version_id<=s.id ORDER BY da.version_id DESC LIMIT 1
    ) a ON a.event<>'deletion'
$$;

-- An individual note keeps the same ID when the first reply turns it into a thread.
CREATE FUNCTION public.forge_issue_discussion_id(issue bigint, note bigint) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT
    AS $$
    SELECT left(encode(sha256(int8send(issue) || int8send(note)), 'hex'), 40)
$$;

-- Callers also check project visibility. Membership includes Guests, nested
-- groups, and revocation without relying on a previously loaded role.
CREATE FUNCTION public.forge_issues_available(pid uuid, viewer text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(
        SELECT FROM public.forge_projects p WHERE p.id=pid AND p.ready AND
        (p.issues_access_level='enabled' OR (p.issues_access_level='private'
            AND EXISTS(SELECT FROM project_membership m WHERE m.id=pid AND m.actor=viewer)))
    )
$$;

CREATE FUNCTION public.forge_job_has_online_runner(pipeline_project uuid, protected_ref boolean, job_tags text[]) RETURNS boolean
    LANGUAGE sql STABLE STRICT
    AS $$
    SELECT EXISTS (
        SELECT FROM ci_project_runners r WHERE r.project_id=pipeline_project AND NOT r.paused
            AND job_tags<@r.tags AND (r.run_untagged OR cardinality(job_tags)>0)
            AND (r.access_level='not_protected' OR protected_ref)
            AND EXISTS (
                SELECT FROM ci_runner_managers m WHERE m.runner_id=r.id AND m.contacted_at>now()-interval '2 hours'
            )
    )
$$;

CREATE FUNCTION public.forge_lfs_enabled(project uuid) RETURNS boolean
    LANGUAGE sql STABLE STRICT
    AS $_$
    SELECT coalesce(p.lfs_enabled, n.lfs_enabled)
    FROM public.forge_projects p JOIN namespaces n ON n.id = p.namespace_id
    WHERE p.id = $1
$_$;

CREATE FUNCTION public.forge_live_ci_pipeline(pipeline bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS (SELECT FROM ci_pipelines WHERE id = pipeline AND NOT imported_history)
$$;

-- If a grant expires during the night and is renewed before cleanup runs, do
-- the missed cleanup under the account lock, while the old ACL is still visible.
CREATE FUNCTION public.forge_lock_grant() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        PERFORM 1 FROM accounts WHERE username=OLD.username FOR NO KEY UPDATE;
        RETURN OLD;
    END IF;
    PERFORM 1 FROM accounts WHERE username=NEW.username FOR NO KEY UPDATE;
    IF EXISTS(SELECT FROM members WHERE username=NEW.username AND expires_at <= (statement_timestamp() AT TIME ZONE 'UTC')::date)
        OR EXISTS(SELECT FROM group_members WHERE username=NEW.username AND expires_at <= (statement_timestamp() AT TIME ZONE 'UTC')::date) THEN
        PERFORM forge_prune_assignments(NEW.username);
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_mail_address(viewer text, pid uuid, issue bigint, review bigint, actor text, action text, mentioned boolean) RETURNS text
    LANGUAGE sql STABLE
    AS $$
    SELECT prefs.address FROM forge_notification_settings(viewer,pid) prefs JOIN accounts u ON u.username=viewer
    LEFT JOIN thread_subscriptions sub ON sub.username=viewer AND sub.project_id=pid
       AND (sub.issue_iid=issue OR sub.review_iid=review)
    WHERE (viewer<>actor OR prefs.own_activity)
       AND ((lower(u.primary_email)=lower(prefs.address) AND u.primary_email_verified_at IS NOT NULL)
           OR EXISTS(SELECT FROM account_secondary_emails e WHERE e.username=viewer
               AND e.confirmed_at IS NOT NULL AND lower(e.email)=lower(prefs.address)))
       AND (sub.subscribed OR (prefs.level<>'disabled' AND
           (mentioned OR (sub.subscribed IS NULL AND (prefs.level='watch'
               OR (prefs.level='custom' AND prefs.events->>action='true')
               OR (prefs.level IN ('participating','custom') AND forge_thread_subscribed(viewer,pid,issue,review)))))))
$$;

-- Use the UTC date of the permission check, including statements in a transaction
-- opened before midnight. A NULL expiry represents membership without an end date.
CREATE FUNCTION public.forge_membership_active(expiry date) RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$
    SELECT expiry IS NULL OR expiry > (statement_timestamp() AT TIME ZONE 'UTC')::date
$$;

CREATE FUNCTION public.forge_merge_requests_available(project uuid, viewer text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $_$
    SELECT CASE p.merge_requests_access_level
        WHEN 'disabled' THEN false
        WHEN 'private' THEN EXISTS (
            SELECT FROM project_access a WHERE a.id=p.id AND a.actor=$2
                AND greatest(a.direct_level,a.group_level)>=20
        )
        ELSE true
    END FROM public.forge_projects p WHERE p.id=$1
$_$;

CREATE FUNCTION public.forge_move_group_route() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    UPDATE namespace_routes SET full_path=NEW.full_path WHERE namespace_id=NEW.id;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_move_project_route() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF (OLD.owner,OLD.path) IS DISTINCT FROM (NEW.owner,NEW.path) THEN
        UPDATE namespace_routes SET full_path=NEW.owner||'/'||NEW.path WHERE project_id=NEW.storage_id;
        INSERT INTO project_redirects(full_path,project_id) VALUES(OLD.owner||'/'||OLD.path,NEW.storage_id)
        ON CONFLICT(full_path) DO UPDATE SET project_id=EXCLUDED.project_id;
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_namespace_path() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE parent namespaces%ROWTYPE;
BEGIN
    IF NEW.parent_id IS NULL THEN
        NEW.full_path := NEW.path;
        NEW.traversal_ids := ARRAY[NEW.id];
    ELSE
        SELECT * INTO STRICT parent FROM namespaces WHERE id=NEW.parent_id AND kind='group';
        NEW.full_path := parent.full_path || '/' || NEW.path;
        NEW.traversal_ids := parent.traversal_ids || NEW.id;
    END IF;
    RETURN NEW;
END $$;

-- Project settings override the closest group with a non-global level.
-- Email addresses can be overridden on a group independently of the level.
CREATE FUNCTION public.forge_notification_settings(viewer text, pid uuid) RETURNS TABLE(level text, events jsonb, address text, own_activity boolean)
    LANGUAGE sql STABLE
    AS $$
    WITH RECURSIVE ancestors AS (
        SELECT namespace_id AS id,1 AS depth FROM public.forge_projects WHERE id=pid
        UNION ALL
        SELECT n.parent_id,a.depth+1 FROM ancestors a JOIN namespaces n ON n.id=a.id WHERE n.parent_id IS NOT NULL
    ), scoped AS (
        SELECT s.*,coalesce(a.depth,0) AS depth FROM account_scoped_notification_settings s
        LEFT JOIN ancestors a ON a.id=s.namespace_id
        WHERE s.username=viewer AND (s.project_id=pid OR a.id IS NOT NULL)
    )
    SELECT coalesce(s.level,nullif(g.level,'global'),'participating'),coalesce(s.events,g.events,'{}'),
       coalesce((SELECT notification_email FROM scoped WHERE notification_email IS NOT NULL ORDER BY depth LIMIT 1),
          u.notification_email,u.primary_email),u.notified_of_own_activity
    FROM accounts u LEFT JOIN account_notification_settings g USING(username)
    LEFT JOIN (SELECT level,events FROM scoped WHERE level<>'global' ORDER BY depth LIMIT 1) s ON true
    WHERE u.username=viewer AND (u.login_locked_until IS NULL OR u.login_locked_until<=statement_timestamp())
$$;

CREATE FUNCTION public.forge_package_cleanup_at() RETURNS timestamp with time zone
    LANGUAGE sql STABLE
    AS $$
    SELECT date_trunc('hour', statement_timestamp() - interval '20 minutes') + interval '80 minutes';
$$;

CREATE FUNCTION public.forge_personal_namespace() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NOT NEW.resource_bot THEN
        INSERT INTO namespaces(kind,path,name,personal_owner) VALUES('user',NEW.username,NEW.username,NEW.username);
    END IF;
    RETURN NEW;
END $$;

-- Only personal namespaces count against this quota. Include reservations to serialize
-- concurrent project initialization; the same path can resume its own reservation.
CREATE FUNCTION public.forge_personal_project_allowed(owner_name text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT NOT EXISTS (
        SELECT FROM accounts a WHERE a.username=owner_name
        AND a.projects_limit <= (SELECT count(*) FROM public.forge_projects p WHERE p.owner=owner_name)
    )
$$;

CREATE FUNCTION public.forge_planning_scope(pid uuid, project uuid, owner_group bigint) RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$
    SELECT coalesce(pid=project,forge_project_in_group(pid,owner_group))
$$;

CREATE FUNCTION public.forge_project_for_route(owner_path text, project_slug text) RETURNS uuid
    LANGUAGE sql STABLE
    AS $$
    SELECT project_id FROM namespace_routes WHERE full_path=owner_path||'/'||project_slug
    UNION ALL
    SELECT project_id FROM project_redirects WHERE full_path=owner_path||'/'||project_slug
        AND NOT EXISTS(SELECT FROM namespace_routes WHERE full_path=owner_path||'/'||project_slug)
$$;

CREATE FUNCTION public.forge_project_in_group(project uuid, owner_group bigint) RETURNS boolean
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$
    SELECT EXISTS (SELECT FROM public.forge_projects p JOIN namespaces n ON n.id=p.namespace_id
                   WHERE p.id=project AND n.traversal_ids @> ARRAY[owner_group])
$$;

-- Cap each underlying membership separately. Two memberships with different
-- levels can tie at the link's cap and remain valid for different durations.
CREATE FUNCTION public.forge_project_member_expiry(pid uuid, who text, inherited boolean) RETURNS date
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$
    WITH scope AS (
        SELECT n.id,n.kind,n.personal_owner FROM public.forge_projects p
        JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=pid AND p.ready
    ), terms(level,until_date) AS (
        SELECT 50,NULL::date FROM scope WHERE personal_owner=who
        UNION ALL
        SELECT forge_project_member_level(m.role),m.expires_at
        FROM members m WHERE m.project_id=pid AND m.username=who AND forge_membership_active(m.expires_at)
        UNION ALL
        SELECT g.level,g.until_date FROM scope n
        CROSS JOIN LATERAL forge_group_member_term(n.id,who) g
        WHERE inherited AND n.kind='group'
        UNION ALL
        SELECT least(m.access_level,l.group_access),least(m.expires_at,l.expires_at)
        FROM project_group_links l JOIN namespaces n ON n.id=l.group_id
        JOIN group_members m ON m.namespace_id=ANY(n.traversal_ids)
        WHERE inherited AND l.project_id=pid AND m.username=who
          AND forge_membership_active(m.expires_at) AND forge_membership_active(l.expires_at)
          AND NOT forge_group_pending_deletion(l.group_id)
    )
    SELECT until_date FROM terms ORDER BY level DESC,until_date DESC NULLS FIRST LIMIT 1
$$;

CREATE FUNCTION public.forge_project_member_level(role text) RETURNS integer
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$
    SELECT CASE role WHEN 'guest' THEN 10 WHEN 'planner' THEN 15 WHEN 'reader' THEN 20
        WHEN 'writer' THEN 30 WHEN 'maintainer' THEN 40 END
$$;

CREATE FUNCTION public.forge_project_namespace() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.owner IS NULL OR (TG_OP='UPDATE' AND NEW.owner IS NOT DISTINCT FROM OLD.owner
                             AND NEW.namespace_id IS DISTINCT FROM OLD.namespace_id) THEN
        SELECT full_path INTO STRICT NEW.owner FROM public.namespaces WHERE id=NEW.namespace_id;
    ELSE
        IF NEW.namespace_id IS NOT NULL AND (TG_OP='INSERT' OR NEW.namespace_id IS DISTINCT FROM OLD.namespace_id)
           AND NOT EXISTS (SELECT FROM public.namespaces WHERE id=NEW.namespace_id AND full_path=NEW.owner) THEN
            RAISE EXCEPTION 'inconsistent owner and namespace' USING ERRCODE='23514';
        END IF;
        SELECT id INTO STRICT NEW.namespace_id FROM public.namespaces WHERE full_path=NEW.owner;
    END IF;
    RETURN NEW;
END $$;

-- Project.openIssuesCount and the REST project summary use CE's shared
-- non-confidential count. A sidebar has a separate per-user counter.
CREATE FUNCTION public.forge_project_open_issues_count(pid uuid, viewer text) RETURNS bigint
    LANGUAGE sql STABLE
    AS $$
    SELECT CASE WHEN forge_issues_available(pid,viewer) THEN
        (SELECT count(*) FROM issues WHERE project_id=pid AND NOT is_closed AND NOT confidential)
    END
$$;

-- GitLab ranks search hits by the Jaccard similarity of padded word trigrams.
-- A schema-only restore role cannot install extensions at database scope.
CREATE FUNCTION public.forge_project_similarity(value text, term text) RETURNS real
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$
    WITH grams AS (
        SELECT DISTINCT side, substr('  ' || word || ' ', n, 3) AS gram
        FROM (VALUES (1, value), (2, term)) AS input(side, words)
        CROSS JOIN LATERAL regexp_split_to_table(lower(words),'[^[:alnum:]]+') AS word
        CROSS JOIN LATERAL generate_series(1, char_length(word) + 1) AS n
        WHERE word <> ''
    )
    SELECT coalesce(count(*) FILTER (WHERE occurrences=2)::real / nullif(count(*),0), 0)
    FROM (SELECT count(*) AS occurrences FROM grams GROUP BY gram) AS matches
$$;

-- CE applies inherited runner changes in bulk without touching project edit times.
CREATE FUNCTION public.forge_project_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.shared_runners_enabled IS DISTINCT FROM NEW.shared_runners_enabled
        AND current_setting('forge.inherit_shared_runners', true) = 'on' THEN
        RETURN NEW;
    END IF;
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_project_visibility() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.visibility := forge_project_visibility_for(NEW.owner,NEW.visibility);
    RETURN NEW;
END $$;

-- CE limits creation and transfer to the destination namespace's visibility.
CREATE FUNCTION public.forge_project_visibility_for(namespace_path text, requested text) RETURNS text
    LANGUAGE sql STABLE
    AS $$
    SELECT CASE WHEN n.kind='group' AND n.visibility='private' THEN 'private'
        WHEN n.kind='group' AND n.visibility='internal' AND requested='public' THEN 'internal'
        ELSE requested END FROM namespaces n WHERE n.full_path=namespace_path
$$;

CREATE FUNCTION public.forge_prune_assignments(who text) RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM issue_assignees x WHERE coalesce(x.member_name,x.owner_name)=who
        AND NOT EXISTS(SELECT FROM project_membership a WHERE a.id=x.project_id AND a.actor=who);
    DELETE FROM review_assignees x WHERE coalesce(x.member_name,x.owner_name)=who
        AND NOT EXISTS(SELECT FROM project_access a WHERE a.id=x.project_id AND a.actor=who);
    DELETE FROM review_reviewers x WHERE x.username=who
        AND NOT EXISTS(SELECT FROM forge_readable_projects(who) p WHERE p.id=x.project_id);
END $$;

CREATE FUNCTION public.forge_queue_ci_schedule_owner_check() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    -- The membership write holds the account lock. Only enqueue work here.
    INSERT INTO ci_schedule_owner_checks(owner)
    SELECT username FROM accounts WHERE username=OLD.username
        AND EXISTS (SELECT FROM ci_pipeline_schedules WHERE owner=OLD.username AND active)
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_queue_repository_measurement() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO project_repository_tasks (project_id,kind,due_at)
    VALUES(NEW.project_id,'measure',now()+interval '30 seconds')
    ON CONFLICT(project_id,kind) DO UPDATE SET generation=project_repository_tasks.generation+1;
    RETURN NEW;
END;
$$;

CREATE SEQUENCE public.account_email_ids;

CREATE TABLE public.accounts (
    username text NOT NULL,
    token_digest bytea NOT NULL,
    api_id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.accounts_api_id_seq),
    password_hash text,
    primary_email text,
    display_name text,
    webauthn_handle uuid DEFAULT gen_random_uuid() NOT NULL,
    instance_admin boolean DEFAULT false NOT NULL,
    use_primary_commit_email boolean DEFAULT false NOT NULL,
    profile_details jsonb,
    -- A verified primary email remains private until its owner chooses to publish it.
    public_email text,
    external boolean DEFAULT false,
    primary_email_id bigint DEFAULT nextval('public.account_email_ids'::regclass) NOT NULL,
    primary_email_verified_at timestamp with time zone,
    secondary_email_window timestamp with time zone,
    secondary_email_requests integer DEFAULT 0 NOT NULL,
    selected_commit_email text,
    notification_email text,
    notified_of_own_activity boolean DEFAULT false NOT NULL,
    pending_primary_email text,
    primary_email_confirmation bytea,
    primary_email_confirmation_expires_at timestamp with time zone,
    resource_bot boolean DEFAULT false NOT NULL,
    login_failed_attempts integer DEFAULT 0 NOT NULL,
    login_locked_until timestamp with time zone,
    login_unlock_digest bytea,
    group_mfa_grace_started_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL,
    blocked boolean DEFAULT false NOT NULL,
    projects_limit integer DEFAULT public.forge_default_projects_limit() NOT NULL,
    can_create_group boolean DEFAULT public.forge_default_group_creation() NOT NULL,
    -- Existing sessions cannot reconstruct the time of a past sign-in.
    current_sign_in_at timestamp with time zone,
    last_sign_in_at timestamp with time zone,
    sign_ins_tracked_from_creation boolean DEFAULT true NOT NULL,
    -- Account confirmation can differ from the time an email address was verified.
    account_confirmed_at timestamp with time zone,
    -- A local user inherits the current setting at creation.
    color_scheme_id bigint DEFAULT public.forge_default_syntax_highlighting_theme(),
    -- A user's last active day is independent of interactive sign-in timestamps.
    last_activity_on date,
    updated_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL
);

CREATE TABLE public.group_group_links (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.group_group_links_id_seq),
    source_id bigint NOT NULL,
    invited_id bigint NOT NULL,
    group_access integer NOT NULL,
    expires_at date
);

CREATE TABLE public.group_members (
    namespace_id bigint NOT NULL,
    username text NOT NULL,
    access_level integer NOT NULL,
    expires_at date,
    created_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL
);

CREATE TABLE public.namespaces (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.namespaces_id_seq),
    kind text NOT NULL,
    path text NOT NULL,
    name text NOT NULL,
    parent_id bigint,
    personal_owner text,
    full_path text NOT NULL,
    traversal_ids bigint[] NOT NULL,
    project_creation_level text DEFAULT 'maintainer' NOT NULL,
    subgroup_creation_level text DEFAULT 'owner' NOT NULL,
    visibility text DEFAULT 'private' NOT NULL,
    archived boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    setup_for_company boolean,
    jobs_to_be_done text,
    require_two_factor_authentication boolean DEFAULT false NOT NULL,
    two_factor_grace_period integer DEFAULT 48 NOT NULL,
    allow_mfa_for_subgroups boolean DEFAULT true NOT NULL,
    description text,
    deletion_marked_at timestamp with time zone,
    deletion_marked_by text,
    deletion_original_path text,
    deletion_original_name text,
    purge_requested boolean DEFAULT false NOT NULL,
    lfs_enabled boolean DEFAULT true NOT NULL,
    shared_runners_enabled boolean DEFAULT true NOT NULL,
    allow_descendants_override_disabled_shared_runners boolean DEFAULT false NOT NULL,
    request_access_enabled boolean DEFAULT true NOT NULL,
    default_branch_name text
);

-- Only direct members of the invited group receive a grant. Resolve it from
-- live memberships so a nested share cannot pass on somebody else's access.
CREATE VIEW public.forge_group_grants AS
 SELECT n.id AS namespace_id,
    g.username AS actor,
    g.access_level,
    g.expires_at
   FROM (public.namespaces n
     JOIN public.group_members g ON ((g.namespace_id = ANY (n.traversal_ids))))
  WHERE ((n.kind = 'group'::text) AND public.forge_membership_active(g.expires_at))
UNION ALL
 SELECT n.id AS namespace_id,
    g.username AS actor,
    LEAST(l.group_access, g.access_level) AS access_level,
    LEAST(l.expires_at, g.expires_at) AS expires_at
   FROM ((public.namespaces n
     JOIN public.group_group_links l ON ((l.source_id = ANY (n.traversal_ids))))
     JOIN public.group_members g ON ((g.namespace_id = l.invited_id)))
  WHERE ((n.kind = 'group'::text) AND public.forge_membership_active(l.expires_at) AND public.forge_membership_active(g.expires_at) AND (NOT public.forge_group_pending_deletion(l.invited_id)));

-- CE supports one assignee per issue. Deleting a membership removes its
-- assignments. Re-granting access cannot revive an obsolete assignment.
-- An assignee may be a member through several ancestors and direct grants.
-- Serialize assignment and membership changes for that account, and clear
-- assignments only when the last effective grant goes away.
CREATE TABLE public.issue_assignees (
    project_id uuid NOT NULL,
    issue_iid bigint NOT NULL,
    member_name text,
    owner_name text
);

CREATE TABLE public.issue_notes (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_notes_id_seq),
    issue_id bigint NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    internal boolean DEFAULT false NOT NULL,
    thread_id text,
    last_edited_by_id bigint,
    resolved_by text,
    resolved_at timestamp with time zone,
    -- A CE discussion address on an individual note does not make it a thread.
    -- Existing URLs keep the generated address until a reply promotes the note.
    imported_discussion_id text
);

CREATE TABLE public.issues (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issues_id_seq),
    project_id uuid NOT NULL,
    iid bigint NOT NULL,
    title text NOT NULL,
    description text DEFAULT '' NOT NULL,
    author text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    closed_at timestamp with time zone,
    closed_by text,
    -- Distinguish a manually reopened issue from the same open issue seen at review time.
    state_version bigint DEFAULT 0 NOT NULL,
    milestone_id bigint,
    -- Historical exports can carry a closed state without recording a time or actor.
    is_closed boolean DEFAULT false NOT NULL,
    due_date date,
    -- A pending push must not re-close an issue reopened after that push.
    last_state_change timestamp with time zone,
    confidential boolean DEFAULT false NOT NULL,
    issue_type text DEFAULT 'issue' NOT NULL,
    time_estimate integer DEFAULT 0 NOT NULL,
    -- NULL means the discussion has never been locked. An explicit unlock returns false.
    discussion_locked boolean,
    -- REST distinguishes a missing description from an explicitly empty string.
    description_is_null boolean DEFAULT false NOT NULL,
    start_date date,
    author_id bigint
);

CREATE FUNCTION public.issue_author_pair() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_ARGV[0] = 'mismatch' THEN
        RAISE foreign_key_violation USING MESSAGE='Conflicting issue author and author_id';
    END IF;
    IF TG_OP='UPDATE' THEN
        IF NEW.author IS NULL OR NEW.author_id IS NULL THEN
            RAISE not_null_violation USING MESSAGE='An issue still requires an author';
        END IF;
        IF NEW.author IS NOT DISTINCT FROM OLD.author AND NEW.author_id IS NOT DISTINCT FROM OLD.author_id THEN
            RETURN NEW;
        ELSIF NEW.author IS NOT DISTINCT FROM OLD.author THEN
            NEW.author := NULL;
        ELSIF NEW.author_id IS NOT DISTINCT FROM OLD.author_id THEN
            NEW.author_id := NULL;
        END IF;
    END IF;

    IF NEW.author IS NULL AND NEW.author_id IS NULL THEN
        RETURN NEW;
    ELSIF NEW.author IS NULL THEN
        SELECT username INTO NEW.author FROM public.accounts WHERE api_id=NEW.author_id FOR KEY SHARE;
    ELSIF NEW.author_id IS NULL THEN
        SELECT api_id INTO NEW.author_id FROM public.accounts WHERE username=NEW.author FOR KEY SHARE;
    ELSE
        PERFORM FROM public.accounts WHERE username=NEW.author AND api_id=NEW.author_id FOR KEY SHARE;
    END IF;
    IF NOT FOUND THEN
        RAISE foreign_key_violation USING MESSAGE='No matching issue author';
    END IF;
    RETURN NEW;
END $$;

-- Issue views without a viewer expose only the ordinary note count.
CREATE VIEW public.issue_core AS
 SELECT i.id,
    i.project_id,
    i.iid,
    i.title,
    i.description,
    i.author,
    i.created_at,
    i.updated_at,
    i.closed_at,
    i.closed_by,
    a.api_id AS author_id,
    c.api_id AS closer_id,
    ( SELECT count(*) AS count
           FROM public.issue_notes n
          WHERE ((n.issue_id = i.id) AND (NOT n.internal))) AS note_count
   FROM ((public.issues i
     JOIN public.accounts a ON ((a.username = i.author)))
     LEFT JOIN public.accounts c ON ((c.username = i.closed_by)));

CREATE TABLE public.issue_labels (
    project_id uuid NOT NULL,
    issue_iid bigint NOT NULL,
    label_id bigint NOT NULL
);

CREATE TABLE public.project_labels (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_labels_id_seq),
    project_id uuid,
    name text NOT NULL,
    color text DEFAULT '#6699cc'::text NOT NULL,
    description text DEFAULT '' NOT NULL,
    archived boolean DEFAULT false NOT NULL,
    priority integer,
    group_id bigint,
    description_provided boolean DEFAULT true NOT NULL
);

CREATE VIEW public.labeled_issues AS
 SELECT id,
    project_id,
    iid,
    title,
    description,
    author,
    created_at,
    updated_at,
    closed_at,
    closed_by,
    author_id,
    closer_id,
    note_count,
    ARRAY( SELECT l.name
           FROM (public.issue_labels x
             JOIN public.project_labels l ON ((l.id = x.label_id)))
          WHERE ((x.project_id = i.project_id) AND (x.issue_iid = i.iid) AND public.forge_planning_scope(i.project_id, l.project_id, l.group_id))
          ORDER BY (l.name COLLATE "C")) AS labels
   FROM public.issue_core i;

CREATE TABLE public.members (
    project_id uuid NOT NULL,
    username text NOT NULL,
    role text NOT NULL,
    expires_at date,
    created_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL,
    -- Imported grants may lack a local grantor.
    created_by_id bigint
);

CREATE VIEW public.namespace_membership AS
 SELECT n.id AS namespace_id,
    n.personal_owner AS actor,
    50 AS access_level
   FROM public.namespaces n
  WHERE (n.personal_owner IS NOT NULL)
UNION ALL
 SELECT forge_group_grants.namespace_id,
    forge_group_grants.actor,
    max(forge_group_grants.access_level) AS access_level
   FROM public.forge_group_grants
  GROUP BY forge_group_grants.namespace_id, forge_group_grants.actor;

-- A share confers access to this project only. Resolve membership at read time
-- so expiry, demotion and revocation also apply to Git and existing sessions.
CREATE TABLE public.project_group_links (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_group_links_id_seq),
    project_id uuid NOT NULL,
    group_id bigint NOT NULL,
    group_access integer NOT NULL,
    expires_at date,
    created_at timestamp with time zone DEFAULT now()
);

-- An unrelated project invited to a group must not become readable through
-- a second invitation. Match the grants used by forge_project_member_expiry.
CREATE VIEW public.project_grants AS
 SELECT p.storage_id AS id,
    p.owner AS actor,
    50 AS direct_level,
    NULL::integer AS group_level
   FROM (public.projects p
     JOIN public.namespaces n ON ((n.id = p.namespace_id)))
  WHERE ((n.kind = 'user'::text) AND p.ready)
UNION ALL
 SELECT p.storage_id AS id,
    m.username AS actor,
    public.forge_project_member_level(m.role) AS direct_level,
    NULL::integer AS group_level
   FROM (public.projects p
     JOIN public.members m ON ((m.project_id = p.storage_id)))
  WHERE (p.ready AND public.forge_membership_active(m.expires_at))
UNION ALL
 SELECT p.storage_id AS id,
    a.actor,
    NULL::integer AS direct_level,
    a.access_level AS group_level
   FROM ((public.projects p
     JOIN public.namespaces n ON (((n.id = p.namespace_id) AND (n.kind = 'group'::text))))
     JOIN public.namespace_membership a ON ((a.namespace_id = n.id)))
  WHERE p.ready
UNION ALL
 SELECT p.storage_id AS id,
    m.username AS actor,
    NULL::integer AS direct_level,
    LEAST(l.group_access, m.access_level) AS group_level
   FROM (((public.project_group_links l
     JOIN public.projects p ON ((p.storage_id = l.project_id)))
     JOIN public.namespaces n ON ((n.id = l.group_id)))
     JOIN public.group_members m ON ((m.namespace_id = ANY (n.traversal_ids))))
  WHERE (p.ready AND public.forge_membership_active(l.expires_at) AND public.forge_membership_active(m.expires_at) AND (NOT public.forge_group_pending_deletion(l.group_id)));

CREATE VIEW public.project_membership AS
 SELECT p.id,
    p.api_id,
    p.name,
    p.owner,
    p.default_branch,
    g.actor,
        CASE GREATEST(g.direct_level, g.group_level)
            WHEN 50 THEN 'owner'::text
            WHEN 40 THEN 'maintainer'::text
            WHEN 30 THEN 'writer'::text
            WHEN 20 THEN 'reader'::text
            WHEN 15 THEN 'planner'::text
            WHEN 10 THEN 'guest'::text
            ELSE NULL::text
        END AS role,
    COALESCE(p.display_name, p.name) AS display_name,
    p.description,
    p.require_resolved_discussions,
    p.namespace_id,
    g.direct_level,
    g.group_level,
    p.squash_option,
    p.merge_method,
    p.visibility
   FROM (public.forge_projects p
     JOIN ( SELECT project_grants.id,
            project_grants.actor,
            max(project_grants.direct_level) AS direct_level,
            max(project_grants.group_level) AS group_level
           FROM public.project_grants
          GROUP BY project_grants.id, project_grants.actor) g ON ((g.id = p.id)));

CREATE VIEW public.assigned_issues AS
 SELECT i.id,
    i.project_id,
    i.iid,
    i.title,
    i.description,
    i.author,
    i.created_at,
    i.updated_at,
    i.closed_at,
    i.closed_by,
    i.author_id,
    i.closer_id,
    i.note_count,
    i.labels,
    a.username AS assignee_name,
    a.api_id AS assignee_id
   FROM ((public.labeled_issues i
     LEFT JOIN public.issue_assignees x ON (((x.project_id = i.project_id) AND (x.issue_iid = i.iid))))
     LEFT JOIN public.accounts a ON (((a.username = COALESCE(x.member_name, x.owner_name)) AND (EXISTS ( SELECT
           FROM public.project_membership p
          WHERE ((p.id = x.project_id) AND (p.actor = a.username)))))));

CREATE TABLE public.gitlab_issue_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_issue bigint NOT NULL,
    issue_id bigint,
    fingerprint bytea NOT NULL,
    -- Keep the optional resource receipt independent of the legacy issue digest.
    -- Once applied, a removed Zoom link must stay removed on retries.
    resources_fingerprint bytea,
    -- NULL means the export provided no provenance.
    imported_from text
);

CREATE TABLE public.issue_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_awards_id_seq),
    issue_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_milestones (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_milestones_id_seq),
    project_id uuid,
    iid bigint NOT NULL,
    title text NOT NULL,
    description text DEFAULT '' NOT NULL,
    state text DEFAULT 'active' NOT NULL,
    start_date date,
    due_date date,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    group_id bigint
);

CREATE VIEW public.milestone_details AS
 SELECT m.id,
    m.project_id,
    m.iid,
    m.title,
    m.description,
    m.state,
    m.start_date,
    m.due_date,
    m.created_at,
    m.updated_at,
    ((((to_jsonb(m.*) - 'project_id'::text) - 'group_id'::text) ||
        CASE
            WHEN (m.group_id IS NULL) THEN jsonb_build_object('project_id', p.id)
            ELSE jsonb_build_object('group_id', m.group_id, 'group_path', g.full_path)
        END) || jsonb_build_object('expired', COALESCE((m.due_date < ((now() AT TIME ZONE 'UTC'::text))::date), false))) AS data,
    m.group_id
   FROM ((public.project_milestones m
     LEFT JOIN public.projects p ON ((p.storage_id = m.project_id)))
     LEFT JOIN public.namespaces g ON ((g.id = m.group_id)));

CREATE VIEW public.issue_details AS
 SELECT a.id,
    a.project_id,
    a.iid,
    a.title,
    a.description,
    a.author,
    a.created_at,
    a.updated_at,
    a.closed_at,
    a.closed_by,
    a.author_id,
    a.closer_id,
    a.note_count,
    a.labels,
    a.assignee_name,
    a.assignee_id,
    i.milestone_id,
    m.title AS milestone_title,
    m.data AS milestone,
    i.is_closed,
    i.due_date,
    i.confidential,
    ( SELECT count(*) AS count
           FROM public.issue_awards w
          WHERE ((w.issue_id = i.id) AND (w.name = 'thumbsup'::text))) AS upvotes,
    ( SELECT count(*) AS count
           FROM public.issue_awards w
          WHERE ((w.issue_id = i.id) AND (w.name = 'thumbsdown'::text))) AS downvotes,
    i.issue_type,
    i.discussion_locked,
    i.description_is_null,
        CASE
            WHEN (r.issue_id IS NULL) THEN 'none'::text
            ELSE COALESCE(r.imported_from, 'gitlab_project'::text)
        END AS imported_from,
    i.start_date
   FROM (((public.assigned_issues a
     JOIN public.issues i ON ((i.id = a.id)))
     LEFT JOIN public.milestone_details m ON ((m.id = i.milestone_id)))
     LEFT JOIN public.gitlab_issue_imports r ON (((r.target_project = i.project_id) AND (r.issue_id = i.id))));

CREATE FUNCTION public.forge_readable_issues(viewer text, pid uuid) RETURNS SETOF public.issue_details
    LANGUAGE sql STABLE
    AS $$
    SELECT i.id,i.project_id,i.iid,i.title,i.description,i.author,i.created_at,i.updated_at,i.closed_at,i.closed_by,
           i.author_id,i.closer_id,i.note_count+CASE WHEN forge_can_read_internal_issue_notes(viewer,pid)
               THEN (SELECT count(*) FROM issue_notes n WHERE n.issue_id=i.id AND n.internal) ELSE 0 END,
           i.labels,i.assignee_name,i.assignee_id,i.milestone_id,i.milestone_title,i.milestone,
           i.is_closed,i.due_date,i.confidential,i.upvotes,i.downvotes,i.issue_type,i.discussion_locked,i.description_is_null,
           i.imported_from,i.start_date
    FROM issue_details i JOIN forge_visible_projects(viewer) p ON p.id=i.project_id
    WHERE i.project_id=pid AND forge_issues_available(pid,viewer)
      AND (NOT i.confidential OR i.author=viewer OR i.assignee_name=viewer
        OR greatest(p.direct_level,p.group_level)>=15)
$$;

-- Guest grants alone must not expose a private repository.
CREATE VIEW public.project_access AS
 SELECT id,
    api_id,
    name,
    owner,
    default_branch,
    actor,
    role,
    display_name,
    description,
    require_resolved_discussions,
    namespace_id,
    direct_level,
    group_level,
    squash_option,
    merge_method,
    visibility
   FROM public.project_membership
  WHERE (GREATEST(direct_level, group_level) >= 20);

-- Evaluate visibility for one viewer without adding public visitors to the membership view.
CREATE FUNCTION public.forge_readable_projects(viewer text) RETURNS SETOF public.project_access
    LANGUAGE sql STABLE
    AS $$
    SELECT p.id,p.api_id,p.name,p.owner,p.default_branch,viewer,coalesce(a.role,'reader'),
           coalesce(p.display_name,p.name),p.description,p.require_resolved_discussions,
           p.namespace_id,a.direct_level,a.group_level,p.squash_option,p.merge_method,p.visibility
    FROM public.forge_projects p LEFT JOIN project_access a ON a.id=p.id AND a.actor=viewer
    WHERE p.ready AND (p.visibility='public' OR a.id IS NOT NULL
        OR (p.visibility='internal' AND forge_can_read_internal(viewer)))
$$;

-- GitLab derives draft status from the title. Existing requests are classified on read.
CREATE FUNCTION public.forge_ready_title(original text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$
    SELECT regexp_replace(original COLLATE "C", '^((\[draft\]|\(draft\)|draft:)[[:space:]]*)+', '', 'i')
$$;

-- Keep only stable identifiers in visit history. Re-resolve the live title and
-- destination using the viewer's current permissions, including feature policy.
CREATE FUNCTION public.forge_recent_item(viewer text, pid uuid, item_kind text, number bigint) RETURNS TABLE(title text, project_path text, suffix text)
    LANGUAGE sql STABLE
    AS $$
    WITH readable AS (
        SELECT a.id,a.owner||'/'||a.name AS path,
            greatest(a.direct_level,a.group_level) IS NOT NULL AS member,p.wiki_access_level
        FROM forge_readable_projects(viewer) a JOIN public.forge_projects p ON p.id=a.id WHERE a.id=pid
    )
    SELECT i.title,p.path,'/-/work_items/'||i.iid FROM readable p
        JOIN LATERAL forge_readable_issues(viewer,p.id) i ON i.iid=number WHERE item_kind='issue'
    UNION ALL
    SELECT r.title,p.path,'/-/merge_requests/'||r.iid FROM readable p
        JOIN reviews r ON r.project_id=p.id AND r.iid=number WHERE item_kind='review' AND p.member
    UNION ALL
    SELECT w.title,p.path,'/-/wikis/'||w.slug FROM readable p JOIN LATERAL (
        SELECT coalesce(nullif(e.front_matter->>'title',''),e.title) AS title,e.slug
        FROM wiki_edits e WHERE e.project_id=p.id AND e.page_id=number AND NOT e.removed
            AND NOT EXISTS (SELECT FROM wiki_edits later WHERE later.project_id=e.project_id
                AND later.slug=e.slug AND later.seq>e.seq)
        ORDER BY e.seq DESC LIMIT 1
    ) w ON true WHERE item_kind='wiki' AND (p.wiki_access_level='enabled' OR (p.wiki_access_level='private' AND p.member))
$$;

CREATE FUNCTION public.forge_record_project_activity() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    UPDATE public.forge_projects SET last_activity_at=greatest(last_activity_at,statement_timestamp()) WHERE id=NEW.project_id;
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_repository_code_enabled(project uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $_$
    SELECT EXISTS (
        SELECT FROM public.forge_projects p WHERE p.id=$1 AND p.ready
            AND p.repository_access_level IS DISTINCT FROM 'disabled'
    )
$_$;

CREATE FUNCTION public.forge_repository_code_readable(project uuid, viewer text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $_$
    SELECT EXISTS (
        SELECT FROM public.forge_projects p WHERE p.id=$1 AND p.ready
            AND p.repository_access_level IS DISTINCT FROM 'disabled'
            AND (p.visibility='public'
                OR (p.visibility='internal' AND forge_can_read_internal($2))
                OR EXISTS (SELECT FROM project_access a WHERE a.id=p.id AND a.actor=$2))
            AND (p.repository_access_level IS DISTINCT FROM 'private'
                OR EXISTS (SELECT FROM project_grants g WHERE g.id=p.id AND g.actor=$2))
    )
$_$;

CREATE FUNCTION public.forge_reserve_route() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_TABLE_NAME='namespaces' THEN
        INSERT INTO namespace_routes(full_path,namespace_id) VALUES(NEW.full_path,NEW.id);
    ELSE
        INSERT INTO namespace_routes(full_path,project_id) VALUES(NEW.owner||'/'||NEW.path,NEW.storage_id);
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_resource_bot_grant() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NOT EXISTS(SELECT FROM accounts WHERE username=NEW.username AND resource_bot) THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME='members' THEN
        IF EXISTS(SELECT FROM resource_token_bots WHERE username=NEW.username AND project_id=NEW.project_id) THEN
            RETURN NEW;
        END IF;
    ELSE
        IF EXISTS(SELECT FROM resource_token_bots WHERE username=NEW.username AND namespace_id=NEW.namespace_id) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE check_violation USING MESSAGE='Resource bot membership is outside its namespace';
END $$;

-- Only the MR's numeric ID crosses processes. PostgreSQL queues NOTIFY until
-- commit and folds identical messages from the same transaction, e.g. when
-- withdrawing approval also changes the reviewer's unapproved_sha.
CREATE FUNCTION public.forge_reviewers_changed() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    mr_id bigint;
BEGIN
    IF TG_TABLE_NAME = 'review_reviewers' THEN
        SELECT api_id INTO mr_id FROM reviews
        WHERE project_id = coalesce(NEW.project_id, OLD.project_id)
          AND iid = coalesce(NEW.review_iid, OLD.review_iid);
    ELSE
        -- An approval changes the sidebar only for the assigned reviewer.
        SELECT r.api_id INTO mr_id
        FROM reviews r JOIN review_reviewers v ON v.project_id = r.project_id AND v.review_iid = r.iid
        WHERE r.id = coalesce(NEW.review_id, OLD.review_id)
          AND v.username = coalesce(NEW.username, OLD.username);
    END IF;
    IF mr_id IS NOT NULL THEN
        PERFORM pg_notify('forge_mr_reviewers', mr_id::text);
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.forge_revoke_password_reset() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  DELETE FROM account_password_resets WHERE username = NEW.username;
  RETURN NEW;
END;
$$;

CREATE FUNCTION public.forge_runner_details(r public.ci_project_runners, origin text) RETURNS jsonb
    LANGUAGE sql STABLE STRICT
    AS $$
    SELECT forge_runner_entity(r, origin) || jsonb_build_object(
        'maximum_timeout',r.maximum_timeout,'tag_list',r.tags,'run_untagged',r.run_untagged,
        'access_level',r.access_level,'token_expires_at',NULL)
$$;

CREATE FUNCTION public.forge_runner_entity(r public.ci_project_runners, origin text) RETURNS jsonb
    LANGUAGE sql STABLE STRICT
    AS $$
    SELECT jsonb_build_object(
        'id',r.id,'uuid',r.uuid,'created_at',r.created_at,
        'created_by',jsonb_build_object('id',u.api_id,'username',u.username,'name',u.username,
            'state','active','locked',false,'avatar_url',origin||'api/v4/users/'||u.api_id||'/avatar',
            'web_url',origin||'?profile='||u.api_id),
        'description',nullif(r.description,''),'runner_type','project_type','active',NOT r.paused,
        'paused',r.paused,'is_shared',false,'ip_address',NULL,'name',NULL,
        'job_execution_status',CASE WHEN EXISTS(SELECT FROM ci_jobs WHERE runner_id=r.id AND status='running')
            THEN 'active' ELSE 'idle' END,
        'online',m.seen>now()-interval '2 hours',
        'status',CASE
            WHEN greatest(r.created_at,m.seen)<=now()-interval '7 days' THEN 'stale'
            WHEN m.seen IS NULL THEN 'never_contacted'
            WHEN r.paused THEN 'paused'
            WHEN m.seen>now()-interval '2 hours' THEN 'online'
            ELSE 'offline' END)
    FROM accounts u CROSS JOIN (SELECT max(contacted_at) seen FROM ci_runner_managers WHERE runner_id=r.id) m
    WHERE u.username=r.creator
$$;

CREATE FUNCTION public.forge_same_fork_network(first_id uuid, second_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    WITH RECURSIVE ancestors(origin,id) AS (
        VALUES(first_id,first_id),(second_id,second_id)
        UNION SELECT a.origin,f.parent_id FROM ancestors a JOIN project_forks f ON f.project_id=a.id
    )
    SELECT EXISTS(SELECT FROM ancestors a JOIN ancestors b USING(id)
                  WHERE a.origin=first_id AND b.origin=second_id)
$$;

CREATE FUNCTION public.forge_system_group_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE item namespaces%ROWTYPE;
DECLARE kind text;
DECLARE payload jsonb;
BEGIN
    IF NOT EXISTS(SELECT FROM system_webhooks) THEN RETURN NULL; END IF;
    IF TG_OP='DELETE' THEN
        item := OLD;
        kind := 'group_destroy';
    ELSE
        item := NEW;
        IF TG_OP='INSERT' THEN
            kind := 'group_create';
        ELSIF NEW.path IS DISTINCT FROM OLD.path THEN
            kind := 'group_rename';
        ELSE
            RETURN NULL;
        END IF;
    END IF;
    IF item.kind<>'group' THEN RETURN NULL; END IF;
    payload := jsonb_build_object('event_name',kind,'name',item.name,'path',item.path,'full_path',item.full_path,
        'group_id',item.id,'created_at',forge_system_hook_time(item.created_at),
        'updated_at',forge_system_hook_time(item.updated_at));
    IF kind='group_rename' THEN
        payload := payload||jsonb_build_object('old_path',OLD.path,'old_full_path',OLD.full_path);
    END IF;
    PERFORM forge_enqueue_system_lifecycle(payload);
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_system_hook_access_name(level integer) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT
    AS $$
    SELECT CASE level WHEN 10 THEN 'Guest' WHEN 15 THEN 'Planner' WHEN 20 THEN 'Reporter' WHEN 30 THEN 'Developer'
        WHEN 40 THEN 'Maintainer' WHEN 50 THEN 'Owner' END;
$$;

CREATE FUNCTION public.forge_system_hook_time(value timestamp with time zone) RETURNS text
    LANGUAGE sql STABLE STRICT
    AS $$
    SELECT to_char(value AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"');
$$;

CREATE FUNCTION public.forge_system_key_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE item ssh_keys%ROWTYPE;
DECLARE kind text;
BEGIN
    IF NOT EXISTS(SELECT FROM system_webhooks) THEN RETURN NULL; END IF;
    IF TG_OP='DELETE' THEN item := OLD; kind := 'key_destroy'; ELSE item := NEW; kind := 'key_create'; END IF;
    IF item.deploy OR item.public_key IS NULL THEN RETURN NULL; END IF;
    PERFORM forge_enqueue_system_lifecycle(jsonb_build_object('event_name',kind,'key',item.public_key,
        'id',item.api_id,'username',item.username,'created_at',forge_system_hook_time(item.created_at),
        'updated_at',forge_system_hook_time(item.created_at)));
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_system_membership_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE item record;
DECLARE actor accounts%ROWTYPE;
DECLARE p public.forge_projects%ROWTYPE;
DECLARE g namespaces%ROWTYPE;
DECLARE kind text;
DECLARE payload jsonb;
BEGIN
    IF NOT EXISTS(SELECT FROM system_webhooks) THEN RETURN NULL; END IF;
    IF TG_OP='DELETE' THEN item := OLD; ELSE item := NEW; END IF;
    SELECT * INTO actor FROM accounts WHERE username=item.username;
    IF NOT FOUND OR actor.resource_bot THEN RETURN NULL; END IF;
    IF TG_TABLE_NAME='group_members' THEN
        SELECT * INTO g FROM namespaces WHERE id=item.namespace_id;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF TG_OP='UPDATE' AND (OLD.access_level,OLD.expires_at) IS NOT DISTINCT FROM (NEW.access_level,NEW.expires_at) THEN
            RETURN NULL;
        END IF;
        kind := CASE TG_OP WHEN 'INSERT' THEN 'user_add_to_group' WHEN 'UPDATE' THEN 'user_update_for_group' ELSE 'user_remove_from_group' END;
        payload := jsonb_build_object('group_name',g.name,'group_path',g.path,'group_id',g.id,
            'group_access',forge_system_hook_access_name(item.access_level),'expires_at',item.expires_at);
    ELSE
        SELECT * INTO p FROM public.forge_projects WHERE id=item.project_id AND ready;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF TG_OP='UPDATE' AND (OLD.role,OLD.expires_at) IS NOT DISTINCT FROM (NEW.role,NEW.expires_at) THEN
            RETURN NULL;
        END IF;
        kind := CASE TG_OP WHEN 'INSERT' THEN 'user_add_to_team' WHEN 'UPDATE' THEN 'user_update_for_team' ELSE 'user_remove_from_team' END;
        payload := jsonb_build_object('project_name',coalesce(p.display_name,p.name),'project_path',p.name,
            'project_path_with_namespace',p.owner||'/'||p.name,'project_id',p.api_id,'project_visibility',p.visibility,
            'access_level',forge_system_hook_access_name(forge_project_member_level(item.role)));
    END IF;
    PERFORM forge_enqueue_system_lifecycle(payload||jsonb_build_object('event_name',kind,
        'user_username',actor.username,'user_name',coalesce(actor.display_name,actor.username),
        'user_email',coalesce(nullif(actor.public_email,''),'[REDACTED]'),'user_id',actor.api_id,
        'created_at',forge_system_hook_time(item.created_at),'updated_at',forge_system_hook_time(statement_timestamp())));
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_system_project_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        PERFORM forge_enqueue_system_project_snapshot(OLD,'project_destroy');
    ELSIF TG_OP='INSERT' OR NOT OLD.ready THEN
        PERFORM forge_enqueue_system_project_snapshot(NEW,'project_create');
    ELSIF NEW.namespace_id IS DISTINCT FROM OLD.namespace_id THEN
        PERFORM forge_enqueue_system_project_snapshot(NEW,'project_transfer',OLD.owner||'/'||OLD.path);
    ELSIF NEW.archived IS DISTINCT FROM OLD.archived THEN
        PERFORM forge_enqueue_system_project_snapshot(NEW,'project_update');
    END IF;
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_system_user_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE item accounts%ROWTYPE;
DECLARE kind text;
DECLARE payload jsonb;
BEGIN
    IF NOT EXISTS(SELECT FROM system_webhooks) THEN RETURN NULL; END IF;
    IF TG_OP='DELETE' THEN
        item := OLD;
        kind := 'user_destroy';
    ELSE
        item := NEW;
        IF TG_OP='INSERT' THEN
            kind := 'user_create';
        ELSIF NEW.username IS DISTINCT FROM OLD.username THEN
            kind := 'user_rename';
        ELSE
            RETURN NULL;
        END IF;
    END IF;
    IF item.resource_bot THEN RETURN NULL; END IF;
    payload := jsonb_build_object('event_name',kind,'name',coalesce(item.display_name,item.username),
        'username',item.username,'user_id',item.api_id,'email',item.primary_email,
        'created_at',forge_system_hook_time(item.created_at),'updated_at',forge_system_hook_time(statement_timestamp()));
    IF kind='user_rename' THEN payload := payload||jsonb_build_object('old_username',OLD.username); END IF;
    PERFORM forge_enqueue_system_lifecycle(payload);
    RETURN NULL;
END $$;

CREATE FUNCTION public.forge_thread_subscribed(viewer text, pid uuid, issue bigint, review bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT coalesce(
        (SELECT subscribed FROM thread_subscriptions WHERE username=viewer AND project_id=pid
           AND issue_iid IS NOT DISTINCT FROM issue AND review_iid IS NOT DISTINCT FROM review),
        EXISTS(SELECT FROM personal_todos t LEFT JOIN issue_notes n ON n.id=t.issue_note_id
          WHERE t.username=viewer AND t.project_id=pid AND (t.issue_iid=issue OR t.review_iid=review)
            AND t.action IN ('mentioned','directly_addressed')
            AND (n.internal IS NOT TRUE OR forge_can_read_internal_issue_notes(viewer,pid)))
        OR EXISTS(SELECT FROM issues i WHERE i.project_id=pid AND i.iid=issue AND (
            i.author=viewer
            OR EXISTS(SELECT FROM issue_assignees a WHERE a.project_id=pid AND a.issue_iid=issue AND coalesce(a.member_name,a.owner_name)=viewer)
            OR EXISTS(SELECT FROM issue_notes n WHERE n.issue_id=i.id AND n.author=viewer
              AND (NOT n.internal OR forge_can_read_internal_issue_notes(viewer,pid)))))
        OR EXISTS(SELECT FROM reviews r WHERE r.project_id=pid AND r.iid=review AND (
            r.author=viewer
            OR EXISTS(SELECT FROM review_assignees a WHERE a.project_id=pid AND a.review_iid=review AND coalesce(a.member_name,a.owner_name)=viewer)
            OR EXISTS(SELECT FROM review_comments n WHERE n.review_id=r.id AND n.author=viewer)
            OR EXISTS(SELECT FROM review_reviewers x WHERE x.project_id=pid AND x.review_iid=review AND x.username=viewer)
            OR EXISTS(SELECT FROM review_approvals a WHERE a.review_id=r.id AND a.username=viewer))))
$$;

-- Recheck the account and project lifecycle on every read, retry and reply.
CREATE FUNCTION public.forge_thread_visible(viewer text, pid uuid, issue bigint, review bigint, note bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(
        SELECT FROM accounts a JOIN public.forge_projects p ON p.id=pid
        WHERE a.username=viewer AND NOT a.blocked AND p.ready
          AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
    ) AND CASE WHEN issue IS NOT NULL THEN
        EXISTS(SELECT FROM forge_readable_issues(viewer,pid) i WHERE i.iid=issue AND
            (note IS NULL OR EXISTS(SELECT FROM issue_notes n WHERE n.id=note AND n.issue_id=i.id
               AND (NOT n.internal OR forge_can_read_internal_issue_notes(viewer,pid)))))
        ELSE EXISTS(SELECT FROM forge_readable_projects(viewer) p JOIN reviews r ON r.project_id=p.id
             WHERE p.id=pid AND r.iid=review AND forge_merge_requests_available(pid,viewer)) END
$$;

CREATE FUNCTION public.forge_touch_account() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_touch_namespace() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW IS DISTINCT FROM OLD THEN NEW.updated_at = clock_timestamp(); END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION public.forge_touch_personal_token(token_id bigint, peer text) RETURNS void
    LANGUAGE sql
    AS $$
    UPDATE personal_access_tokens t SET
        last_used_at=CASE WHEN t.last_used_at IS NULL OR t.last_used_at < CURRENT_TIMESTAMP-interval '10 minutes'
            THEN clock_timestamp() ELSE t.last_used_at END,
        last_used_ips=CASE WHEN peer IS NOT NULL AND NOT peer=ANY(t.last_used_ips)
              AND (t.last_used_at IS NULL OR t.last_used_at < CURRENT_TIMESTAMP-interval '1 minute')
            THEN array_prepend(peer,t.last_used_ips[1:4]) ELSE t.last_used_ips END
    WHERE t.id=token_id AND t.revoked_at IS NULL
      AND (t.last_used_at IS NULL OR t.last_used_at < CURRENT_TIMESTAMP-interval '10 minutes'
        OR (peer IS NOT NULL AND NOT peer=ANY(t.last_used_ips)
            AND t.last_used_at < CURRENT_TIMESTAMP-interval '1 minute'))
$$;

CREATE FUNCTION public.forge_touch_review_activity() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    UPDATE reviews SET updated_at=greatest(updated_at, NEW.created_at) WHERE id=NEW.review_id;
    RETURN NEW;
END
$$;

CREATE FUNCTION public.forge_unshare_group() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM forge_prune_assignments(g.username)
    FROM group_members g WHERE g.namespace_id=OLD.invited_id;
    RETURN OLD;
END $$;

-- Keep assignees that have another grant. A deleted share must never make
-- obsolete assignments reappear after a later invitation to the same group.
CREATE FUNCTION public.forge_unshare_project() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM forge_prune_assignments(a.actor)
    FROM (
        SELECT coalesce(member_name,owner_name) AS actor FROM issue_assignees WHERE project_id=OLD.project_id
        UNION
        SELECT coalesce(member_name,owner_name) FROM review_assignees WHERE project_id=OLD.project_id
        UNION
        SELECT username FROM review_reviewers WHERE project_id=OLD.project_id
    ) a;
    RETURN OLD;
END $$;

CREATE FUNCTION public.forge_verified_email(actor text, address text) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
    SELECT EXISTS(SELECT FROM accounts WHERE username=actor AND primary_email=address)
        OR EXISTS(SELECT FROM account_secondary_emails WHERE username=actor AND email=address
                  AND confirmed_at IS NOT NULL)
$$;

CREATE FUNCTION public.forge_visible_projects(viewer text) RETURNS SETOF public.project_membership
    LANGUAGE sql STABLE
    AS $$
    SELECT p.id,p.api_id,p.name,p.owner,p.default_branch,viewer,coalesce(a.role,'reader'),
           coalesce(p.display_name,p.name),p.description,p.require_resolved_discussions,
           p.namespace_id,a.direct_level,a.group_level,p.squash_option,p.merge_method,p.visibility
    FROM public.forge_projects p LEFT JOIN project_membership a ON a.id=p.id AND a.actor=viewer
    WHERE p.ready AND (p.visibility='public' OR a.id IS NOT NULL
        OR (p.visibility='internal' AND forge_can_read_internal(viewer)))
$$;

CREATE FUNCTION public.integration_probes_tracker(slug text, event text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT event='push' AND slug IN (
        'bugzilla','clickup','custom-issue-tracker','ewm','linear','phorge','redmine','youtrack'
    )
$$;

CREATE TABLE public.integrations (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.integrations_id_seq),
    project_id uuid,
    group_id bigint,
    slug text NOT NULL,
    active boolean NOT NULL,
    inherited boolean DEFAULT false NOT NULL,
    events jsonb NOT NULL,
    properties bytea,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

-- Resolve the nearest setting before filtering events. A disabled project
-- override must not fall through to a group's active webhook. Never copy a
-- group's credentials to descendants, including when a project moves.
CREATE FUNCTION public.integration_sources(target uuid, owner_group bigint) RETURNS SETOF public.integrations
    LANGUAGE sql STABLE
    AS $$
    WITH ancestors AS (
        SELECT traversal_ids AS ids FROM namespaces
        WHERE id = coalesce(owner_group, (SELECT namespace_id FROM public.forge_projects WHERE id=target))
    ), candidates AS (
        SELECT i AS setting, coalesce(array_position(a.ids,i.group_id), 21) AS depth
        FROM ancestors a JOIN integrations i
          ON i.project_id=target OR i.group_id=ANY(a.ids)
    )
    SELECT DISTINCT ON ((setting).slug) (setting).* FROM candidates c
    WHERE NOT (setting).inherited
       -- Disabling an inherited entry lasts until the parent changes.
       OR (NOT (setting).active AND NOT EXISTS (
           SELECT FROM candidates p WHERE p.depth < c.depth
           AND (p.setting).slug=(c.setting).slug
           AND NOT (p.setting).inherited AND (p.setting).updated_at > (c.setting).updated_at
       ))
    ORDER BY (setting).slug, depth DESC
$$;

-- Issue and merge request hooks use singular event names, but their API
-- settings are plural. An ordinary subscription never authorizes private data.
CREATE FUNCTION public.integration_uses_webhook_payload(slug text, event text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT CASE
        WHEN slug='jira' THEN event IN ('push','merge_request','issue','note')
        WHEN slug='datadog' THEN event IN
            ('push','tag_push','merge_request','note','pipeline','job','archive_trace')
        WHEN slug IN ('jenkins','drone-ci','packagist','buildkite')
            THEN event IN ('push','tag_push','merge_request')
        WHEN slug='teamcity' THEN event IN ('push','merge_request')
        WHEN slug IN ('asana','assembla','pivotaltracker','bamboo','irker') THEN event='push'
        WHEN slug='squash-tm' THEN event IN ('issue','confidential_issue')
        ELSE false
    END
$$;

-- Do not restore an old event after a project temporarily overrides a group
-- integration. In-place credential key re-encryption leaves updated_at alone.
CREATE FUNCTION public.invalidate_integration_hook_logs() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM integration_hook_logs h USING integrations source
    WHERE source.id=h.integration_id AND source.slug=NEW.slug AND (
        source.id=NEW.id OR h.project_id=NEW.project_id OR
        (NEW.group_id IS NOT NULL AND source.group_id IS NOT NULL AND EXISTS (
            SELECT FROM public.forge_projects p JOIN namespaces n ON n.id=p.namespace_id
            WHERE p.id=h.project_id AND NEW.group_id=ANY(n.traversal_ids)
        ) AND NOT EXISTS (
            SELECT FROM integration_sources(h.project_id,NULL)
            WHERE id=source.id AND active
        )));
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.invalidate_issue_hook_logs() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP='UPDATE' AND NEW.confidential=OLD.confidential THEN
        RETURN NULL;
    END IF;
    DELETE FROM integration_hook_logs WHERE project_id=OLD.project_id AND (
        (event_type IN ('issue','confidential_issue') AND payload#>>'{object_attributes,id}'=OLD.id::text)
        OR (event_type='note' AND payload#>>'{issue,id}'=OLD.id::text));
    RETURN NULL;
END;
$$;

-- Changing the token, disabling the service or adding an override invalidates
-- both existing approvals and unconsumed links. A later re-enable starts fresh.
CREATE FUNCTION public.invalidate_mattermost_command_accounts() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM mattermost_command_accounts c
    WHERE c.integration_id=NEW.id OR c.project_id=NEW.project_id
       OR (NEW.group_id IS NOT NULL AND EXISTS (
           SELECT FROM public.forge_projects p JOIN namespaces n ON n.id=p.namespace_id
           WHERE p.id=c.project_id AND NEW.group_id=ANY(n.traversal_ids)
       ) AND NOT EXISTS (
           SELECT FROM integration_sources(c.project_id,NULL)
           WHERE id=c.integration_id AND active
       ));
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.pipeline_hook_builds(target_pipeline bigint, include_retries boolean) RETURNS jsonb
    LANGUAGE sql STABLE
    AS $$
    SELECT coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'id', j.id, 'name', j.name, 'stage', j.stage, 'status', j.status,
        'created_at', j.created_at, 'started_at', j.started_at, 'finished_at', j.finished_at,
        'allow_failure', j.allow_failure, 'manual', j.manual_job
      ) ORDER BY j.id)
      FROM ci_jobs j WHERE j.pipeline_id=target_pipeline AND (include_retries OR NOT j.retried) AND j.bridge_includes IS NULL
    ), '[]'::jsonb)
$$;

CREATE FUNCTION public.project_event_integrations(target uuid, event text) RETURNS SETOF public.integrations
    LANGUAGE sql STABLE
    AS $$
    SELECT * FROM integration_sources(target,NULL)
    WHERE active AND (
        slug IN ('slack','mattermost','discord','microsoft-teams',
                 'pumble','hangouts-chat','webex-teams','unify-circuit','matrix','telegram')
        OR (slug IN ('pushover','campfire') AND event='push')
        OR (slug='emails-on-push' AND event IN ('push','tag_push'))
        OR (slug='pipelines-email' AND event='pipeline')
        OR integration_uses_webhook_payload(slug,event)
        OR integration_probes_tracker(slug,event)
    )
      -- Jira cross-references have their own flags. Closing an external issue
      -- is independent of whether mentioning it should create a comment.
      AND (slug='jira' OR events -> (CASE event
          WHEN 'issue' THEN 'issues_events'
          WHEN 'confidential_issue' THEN 'confidential_issues_events'
          WHEN 'merge_request' THEN 'merge_requests_events'
          ELSE event || '_events' END) = 'true'::jsonb)
$$;

CREATE TABLE public.project_webhooks (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_webhooks_id_seq),
    project_id uuid NOT NULL,
    url text NOT NULL,
    name character varying(255),
    description character varying(2048),
    pipeline_events boolean NOT NULL,
    enable_ssl_verification boolean NOT NULL,
    encrypted_token bytea,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    job_events boolean DEFAULT false NOT NULL,
    deployment_events boolean DEFAULT false NOT NULL,
    encrypted_signing_token bytea,
    issues_events boolean DEFAULT false NOT NULL,
    confidential_issues_events boolean DEFAULT false NOT NULL,
    extra_events text[] DEFAULT '{}'::text[] NOT NULL,
    push_events_branch_filter text,
    branch_filter_strategy text DEFAULT 'wildcard' NOT NULL
);

CREATE FUNCTION public.project_webhook_subscribed(h public.project_webhooks, event_type text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT CASE event_type
        WHEN 'pipeline' THEN h.pipeline_events
        WHEN 'job' THEN h.job_events
        WHEN 'deployment' THEN h.deployment_events
        WHEN 'issue' THEN h.issues_events
        WHEN 'confidential_issue' THEN h.confidential_issues_events
        ELSE event_type = ANY(h.extra_events)
    END;
$$;

CREATE FUNCTION public.register_project_topic_ids() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO project_topic_ids(name)
    SELECT DISTINCT t.name FROM unnest(NEW.topics) AS t(name)
    ORDER BY t.name ON CONFLICT (name) DO NOTHING;
    RETURN NEW;
END
$$;

CREATE FUNCTION public.remember_pipeline_result() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.previous_terminal_status := OLD.status;
    RETURN NEW;
END;
$$;

-- Do not replay an old public snapshot after the issue becomes confidential.
CREATE FUNCTION public.revoke_public_issue_deliveries() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM integration_deliveries
    WHERE project_id=NEW.project_id AND event_type IN ('issue','note')
        AND ((payload->>'target'='issue' AND payload->>'iid'=NEW.iid::text)
          OR (event_type='note' AND payload#>>'{issue,iid}'=NEW.iid::text)
          OR (event_type='issue' AND payload#>>'{object_attributes,iid}'=NEW.iid::text));
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.track_last_state_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.state_version <> OLD.state_version THEN
        NEW.last_state_change := clock_timestamp();
    END IF;
    RETURN NEW;
END $$;

CREATE TABLE public.account_avatars (
    username text NOT NULL,
    content_type text NOT NULL,
    content bytea NOT NULL
);

CREATE TABLE public.account_notification_settings (
    username text NOT NULL,
    level text NOT NULL,
    events jsonb NOT NULL
);

CREATE TABLE public.account_passkeys (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.account_passkeys_id_seq),
    username text NOT NULL,
    credential_id bytea NOT NULL,
    passkey jsonb NOT NULL,
    sign_count bigint DEFAULT 0 NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    last_used_at timestamp with time zone
);

CREATE TABLE public.account_password_resets (
    username text NOT NULL,
    token_digest bytea NOT NULL,
    requested_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.account_personal_token_feeds (
    username text NOT NULL,
    token text NOT NULL,
    calendar_digest bytea NOT NULL
);

CREATE TABLE public.account_registrations (
    username text NOT NULL,
    email text NOT NULL,
    first_name text NOT NULL,
    last_name text NOT NULL,
    password_hash text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.account_scoped_notification_settings (
    username text NOT NULL,
    namespace_id bigint,
    project_id uuid,
    level text DEFAULT 'global' NOT NULL,
    events jsonb DEFAULT '{}'::jsonb NOT NULL,
    notification_email text
);

CREATE TABLE public.account_secondary_emails (
    id bigint DEFAULT nextval('public.account_email_ids'::regclass) NOT NULL,
    username text NOT NULL,
    email text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    confirmed_at timestamp with time zone,
    confirmation_sent_at timestamp with time zone,
    confirmation_digest bytea
);

CREATE TABLE public.account_totp (
    id bigint NOT NULL,
    secret bytea NOT NULL,
    last_counter bigint,
    recovery_hashes bytea[] DEFAULT '{}'::bytea[] NOT NULL
);

CREATE TABLE public.account_totp_challenges (
    digest bytea NOT NULL,
    account_id bigint NOT NULL,
    password_fingerprint bytea NOT NULL,
    remember boolean NOT NULL,
    expires_at timestamp with time zone NOT NULL
);

CREATE TABLE public.ssh_keys (
    id uuid NOT NULL,
    username text NOT NULL,
    title text NOT NULL,
    fingerprint text NOT NULL,
    api_id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ssh_keys_api_id_seq),
    public_key text,
    created_at timestamp with time zone DEFAULT now(),
    last_used_at timestamp with time zone,
    expires_at timestamp with time zone,
    usage_type text DEFAULT 'auth_and_signing' NOT NULL,
    deploy boolean DEFAULT false NOT NULL
);

CREATE VIEW public.authenticating_ssh_keys AS
 SELECT id,
    username,
    title,
    fingerprint,
    api_id,
    public_key,
    created_at,
    last_used_at,
    expires_at,
    usage_type,
    deploy
   FROM public.ssh_keys k
  WHERE ((NOT deploy) AND (usage_type = ANY (ARRAY['auth'::text, 'auth_and_signing'::text])) AND ((expires_at IS NULL) OR (expires_at > clock_timestamp())) AND (EXISTS ( SELECT
           FROM public.accounts a
          WHERE ((a.username = k.username) AND (NOT a.blocked)))));

CREATE TABLE public.badges (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.badges_id_seq),
    project_id uuid,
    group_id bigint,
    name character varying(255),
    link_url text NOT NULL,
    image_url text NOT NULL
);

CREATE TABLE public.board_issue_positions (
    board_id bigint NOT NULL,
    issue_id bigint NOT NULL,
    "position" bigint NOT NULL
);

-- CE stores the board selector history and collapsed columns per user.
CREATE TABLE public.board_visits (
    username text NOT NULL,
    board_id bigint NOT NULL,
    visited_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.browser_remember_tokens (
    digest bytea NOT NULL,
    username text NOT NULL,
    expires_at timestamp with time zone NOT NULL
);

CREATE TABLE public.browser_sessions (
    digest bytea NOT NULL,
    username text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    public_id uuid DEFAULT gen_random_uuid() NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP,
    ip_address text,
    user_agent text,
    last_seen_at timestamp with time zone,
    profile_flash jsonb,
    group_mfa_grace_skipped_until timestamp with time zone
);

CREATE TABLE public.ci_artifact_settings (
    singleton boolean DEFAULT true NOT NULL,
    keep_latest_artifact boolean DEFAULT true NOT NULL,
    default_artifacts_expire_in text DEFAULT '30 days' NOT NULL
);

CREATE TABLE public.ci_catalog_projects (
    project_id uuid NOT NULL
);

CREATE TABLE public.ci_catalog_versions (
    project_id uuid NOT NULL,
    release_id uuid NOT NULL,
    major integer NOT NULL,
    minor integer NOT NULL,
    patch integer NOT NULL,
    prerelease text,
    version text NOT NULL
);

CREATE TABLE public.ci_jobs (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_jobs_id_seq),
    pipeline_id bigint NOT NULL,
    name text NOT NULL,
    stage text NOT NULL,
    stage_index integer NOT NULL,
    script text[] NOT NULL,
    after_script text[] NOT NULL,
    tags text[] NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    runner_id bigint,
    manager_system_id text,
    job_token_digest bytea,
    deadline_at timestamp with time zone,
    failure_reason text,
    trace bytea DEFAULT '\x'::bytea NOT NULL,
    -- Measure only the time a job was eligible for pickup.
    pending_at timestamp with time zone,
    artifact_paths text[] DEFAULT '{}'::text[] NOT NULL,
    dependencies text[],
    graceful_cancel boolean DEFAULT false NOT NULL,
    retried boolean DEFAULT false NOT NULL,
    retry_actor text,
    yaml_variables jsonb DEFAULT '{}'::jsonb NOT NULL,
    manual_job boolean DEFAULT false NOT NULL,
    allow_failure boolean DEFAULT false NOT NULL,
    image jsonb,
    -- NULL retains classic stage ordering. An empty array opts out of stage barriers.
    needs text[],
    environment jsonb,
    downstream_pipeline_id bigint,
    bridge_canceled boolean DEFAULT false NOT NULL,
    bridge_forward_yaml boolean DEFAULT true NOT NULL,
    bridge_forward_pipeline boolean DEFAULT false NOT NULL,
    bridge_strategy text,
    bridge_includes jsonb,
    cross_pipeline_needs jsonb DEFAULT '[]'::jsonb NOT NULL,
    artifact_expire_in text,
    artifacts_expire_at timestamp with time zone,
    artifact_access smallint DEFAULT 0 NOT NULL,
    environment_id bigint,
    environment_auto_stop_seconds double precision,
    timeout_seconds integer,
    node_index integer,
    node_total integer DEFAULT 1 NOT NULL,
    delayed_seconds double precision,
    scheduled_at timestamp with time zone,
    scheduled_retry_at timestamp with time zone,
    scheduled_denials smallint DEFAULT 0 NOT NULL,
    artifact_dotenv_paths text[] DEFAULT '{}'::text[] NOT NULL,
    allow_failure_exit_codes integer[],
    run_when text DEFAULT 'on_success' NOT NULL,
    trace_watched_until timestamp with time zone,
    job_input_spec jsonb DEFAULT '[]'::jsonb NOT NULL,
    job_input_values bytea,
    debug_trace_enabled boolean DEFAULT false NOT NULL,
    artifact_junit_paths text[] DEFAULT '{}'::text[] NOT NULL,
    artifact_codequality_paths text[] DEFAULT '{}'::text[] NOT NULL,
    artifact_when text DEFAULT 'on_success' NOT NULL,
    cache jsonb DEFAULT '[]'::jsonb NOT NULL,
    artifact_coverage_format text,
    artifact_coverage_path text,
    artifact_annotations_paths text[] DEFAULT '{}'::text[] NOT NULL,
    job_annotations jsonb DEFAULT '[]'::jsonb NOT NULL,
    -- NULL means an ordinary job. An empty string uses the implicit public/ directory.
    pages_publish text,
    erased_at timestamp with time zone,
    resource_group_id bigint,
    services jsonb DEFAULT '[]'::jsonb NOT NULL,
    retry_remaining smallint DEFAULT 0 NOT NULL
);

-- CE assigns builds and generic statuses IDs from one sequence. External statuses
-- participate in pipeline results but must never become runnable by a Runner.
CREATE TABLE public.ci_external_statuses (
    id bigint DEFAULT nextval('public.ci_jobs_id_seq'::regclass) NOT NULL,
    pipeline_id bigint NOT NULL,
    name text NOT NULL,
    actor text NOT NULL,
    status text NOT NULL,
    target_url character varying(255),
    description character varying(255),
    coverage double precision,
    retried boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone
);

CREATE VIEW public.ci_commit_statuses AS
 SELECT ci_jobs.id,
    ci_jobs.pipeline_id,
    ci_jobs.name,
    ci_jobs.retry_actor AS actor,
    ci_jobs.status,
    ci_jobs.stage,
    ci_jobs.stage_index,
    ci_jobs.allow_failure,
    ci_jobs.retried,
    ci_jobs.created_at,
    ci_jobs.started_at,
    ci_jobs.finished_at,
    ci_jobs.scheduled_at,
    ci_jobs.bridge_strategy,
    ci_jobs.downstream_pipeline_id,
    ci_jobs.bridge_includes,
    NULL::text AS target_url,
    NULL::text AS description,
    NULL::double precision AS coverage
   FROM public.ci_jobs
UNION ALL
 SELECT ci_external_statuses.id,
    ci_external_statuses.pipeline_id,
    ci_external_statuses.name,
    ci_external_statuses.actor,
    ci_external_statuses.status,
    'external'::text AS stage,
    1000000 AS stage_index,
    false AS allow_failure,
    ci_external_statuses.retried,
    ci_external_statuses.created_at,
    ci_external_statuses.started_at,
    ci_external_statuses.finished_at,
    NULL::timestamp with time zone AS scheduled_at,
    NULL::text AS bridge_strategy,
    NULL::bigint AS downstream_pipeline_id,
    NULL::jsonb AS bridge_includes,
    ci_external_statuses.target_url,
    ci_external_statuses.description,
    ci_external_statuses.coverage
   FROM public.ci_external_statuses;

CREATE TABLE public.ci_deployment_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE TABLE public.ci_deployments (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_deployments_id_seq),
    iid bigint NOT NULL,
    project_id uuid NOT NULL,
    environment_id bigint NOT NULL,
    job_id bigint,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    api_ref text,
    api_sha text,
    api_tag boolean,
    api_actor text,
    api_status text,
    api_updated_at timestamp with time zone,
    api_finished_at timestamp with time zone,
    deleted_at timestamp with time zone
);

CREATE TABLE public.ci_pipelines (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_pipelines_id_seq),
    iid bigint NOT NULL,
    project_id uuid NOT NULL,
    push_receipt uuid,
    sha text NOT NULL,
    before_sha text,
    branch text NOT NULL,
    actor text NOT NULL,
    status text NOT NULL,
    config_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    checkout_id uuid NOT NULL,
    source text DEFAULT 'push' NOT NULL,
    tag boolean DEFAULT false NOT NULL,
    protected_ref boolean DEFAULT false NOT NULL,
    schedule_id bigint,
    child_depth smallint DEFAULT 0 NOT NULL,
    merge_request_id uuid,
    merge_request_ref text,
    merge_request_variables jsonb,
    open_merge_requests text,
    keep_latest_artifact boolean DEFAULT true NOT NULL,
    imported_history boolean DEFAULT false NOT NULL,
    -- A retry reuses its pipeline ID. Preserve the last result across pending
    -- and running so that repeated failures don't look like a new broken ref.
    previous_terminal_status text,
    name text,
    history_started_at timestamp with time zone,
    history_finished_at timestamp with time zone,
    trigger_id bigint
);

-- Keep the deployment status and timestamps consistent with the current attempt.
-- A job that is canceling still has a running deployment (CE has no canceling deployment).
CREATE VIEW public.ci_deployment_details AS
 SELECT d.id,
    d.iid,
    d.project_id,
    d.environment_id,
    d.job_id,
    COALESCE(d.api_ref, c.branch) AS ref,
    COALESCE(d.api_sha, c.sha) AS sha,
    d.created_at,
    COALESCE(d.api_updated_at, GREATEST(d.created_at, j.finished_at, j.started_at, j.pending_at)) AS updated_at,
    COALESCE(d.api_finished_at, j.finished_at) AS finished_at,
    COALESCE(d.api_actor, j.retry_actor, c.actor) AS actor,
    COALESCE(d.api_status,
        CASE j.status
            WHEN 'manual'::text THEN 'blocked'::text
            WHEN 'pending'::text THEN 'created'::text
            WHEN 'scheduled'::text THEN 'created'::text
            WHEN 'canceling'::text THEN 'running'::text
            ELSE j.status
        END) AS status,
    COALESCE(d.api_tag, c.tag) AS tag
   FROM ((public.ci_deployments d
     LEFT JOIN public.ci_jobs j ON ((j.id = d.job_id)))
     LEFT JOIN public.ci_pipelines c ON ((c.id = j.pipeline_id)))
  WHERE (d.deleted_at IS NULL);

CREATE TABLE public.ci_environments (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_environments_id_seq),
    project_id uuid NOT NULL,
    name character varying(255) NOT NULL,
    slug character varying(24) NOT NULL,
    tier text NOT NULL,
    external_url character varying(255),
    description character varying(10000),
    state text DEFAULT 'available' NOT NULL,
    auto_stop_setting text DEFAULT 'always' NOT NULL,
    auto_stop_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_ci_job_finished_at timestamp with time zone,
    last_ci_job_id bigint
);

CREATE VIEW public.ci_environment_stop_jobs AS
 SELECT DISTINCT e.id AS environment_id,
    stop.id AS job_id,
    p.id AS pipeline_id,
    p.branch,
    p.tag,
    COALESCE(stop.retry_actor, p.actor) AS actor
   FROM ((((public.ci_environments e
     JOIN LATERAL ( SELECT d.job_id
           FROM public.ci_deployment_details d
          WHERE ((d.environment_id = e.id) AND (d.project_id = e.project_id) AND (d.status = ANY (ARRAY['success'::text, 'failed'::text, 'canceled'::text])))
          ORDER BY d.finished_at DESC NULLS LAST, d.id DESC
         LIMIT 1) recent ON (true))
     JOIN public.ci_jobs latest ON ((latest.id = recent.job_id)))
     JOIN public.ci_pipelines p ON (((p.id = latest.pipeline_id) AND (p.project_id = e.project_id))))
     JOIN public.ci_jobs stop ON (((stop.pipeline_id = p.id) AND (stop.environment_id = e.id) AND stop.manual_job AND (NOT stop.retried) AND ((stop.environment ->> 'action'::text) = 'stop'::text) AND (stop.status = ANY (ARRAY['manual'::text, 'success'::text, 'failed'::text, 'canceled'::text, 'skipped'::text])))))
  WHERE (EXISTS ( SELECT
           FROM (public.ci_deployment_details d
             JOIN public.ci_jobs deploy ON ((deploy.id = d.job_id)))
          WHERE ((d.environment_id = e.id) AND (d.project_id = e.project_id) AND (deploy.pipeline_id = p.id) AND (NOT deploy.retried) AND (d.status = ANY (ARRAY['success'::text, 'failed'::text, 'canceled'::text])) AND ((deploy.environment ->> 'on_stop'::text) = stop.name))));

CREATE TABLE public.ci_environment_stop_requests (
    environment_id bigint NOT NULL
);

CREATE TABLE public.ci_freeze_periods (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_freeze_periods_id_seq),
    project_id uuid NOT NULL,
    freeze_start character varying(200) NOT NULL,
    freeze_end character varying(200) NOT NULL,
    cron_timezone character varying(255) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.ci_group_variables (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_group_variables_id_seq),
    group_id bigint NOT NULL,
    key text NOT NULL,
    encrypted_value bytea NOT NULL,
    variable_type text NOT NULL,
    protected boolean NOT NULL,
    raw boolean NOT NULL,
    masked boolean NOT NULL,
    hidden boolean NOT NULL,
    description text,
    environment_scope text NOT NULL
);

CREATE TABLE public.ci_instance_variables (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_instance_variables_id_seq),
    instance_owner boolean DEFAULT true NOT NULL,
    key text NOT NULL,
    encrypted_value bytea NOT NULL,
    variable_type text NOT NULL,
    protected boolean NOT NULL,
    raw boolean NOT NULL,
    masked boolean NOT NULL,
    hidden boolean NOT NULL,
    description text,
    environment_scope text DEFAULT '*'::text NOT NULL
);

CREATE TABLE public.ci_job_cross_artifact_sources (
    consumer bigint NOT NULL,
    producer bigint NOT NULL
);

CREATE VIEW public.ci_job_local_dependencies AS
 SELECT consumer.id AS consumer,
    prior.id AS producer
   FROM (public.ci_jobs consumer
     JOIN public.ci_jobs prior ON (((prior.pipeline_id = consumer.pipeline_id) AND (((consumer.needs IS NULL) AND (prior.stage_index < consumer.stage_index)) OR ((consumer.needs IS NOT NULL) AND (prior.name = ANY (consumer.needs)))))))
  WHERE ((NOT prior.retried) AND ((consumer.dependencies IS NULL) OR (prior.name = ANY (consumer.dependencies))));

CREATE VIEW public.ci_job_artifact_sources AS
 SELECT source.consumer,
    source.producer
   FROM (public.ci_job_local_dependencies source
     JOIN public.ci_jobs prior ON ((prior.id = source.producer)))
  WHERE (prior.status = 'success'::text)
UNION ALL
 SELECT ci_job_cross_artifact_sources.consumer,
    ci_job_cross_artifact_sources.producer
   FROM public.ci_job_cross_artifact_sources;

CREATE TABLE public.ci_job_artifacts (
    job_id bigint NOT NULL,
    filename text NOT NULL,
    data bytea NOT NULL,
    digest bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    file_type text DEFAULT 'archive' NOT NULL
);

CREATE TABLE public.ci_job_dotenv_reports (
    job_id bigint NOT NULL,
    filename text NOT NULL,
    size integer NOT NULL,
    digest bytea NOT NULL,
    encrypted_variables bytea NOT NULL,
    expires_at timestamp with time zone
);

CREATE TABLE public.ci_job_token_group_allowlist (
    destination_id uuid NOT NULL,
    group_id bigint NOT NULL
);

CREATE TABLE public.ci_job_token_project_allowlist (
    destination_id uuid NOT NULL,
    job_project_id uuid NOT NULL
);

CREATE TABLE public.ci_job_triggered_pipelines (
    pipeline_id bigint NOT NULL,
    source_job_id bigint NOT NULL
);

CREATE TABLE public.ci_junit_failures (
    project_id uuid NOT NULL,
    job_id bigint NOT NULL,
    test_key bytea NOT NULL,
    failed_at timestamp with time zone NOT NULL
);

CREATE TABLE public.ci_junit_history_queue (
    pipeline_id bigint NOT NULL
);

CREATE TABLE public.ci_manual_job_variables (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.ci_manual_job_variables_id_seq),
    job_id bigint NOT NULL,
    key text NOT NULL,
    encrypted_value bytea NOT NULL,
    variable_type text NOT NULL
);

CREATE TABLE public.ci_merge_request_pipeline_requests (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    target_project_id uuid NOT NULL,
    merge_request_id uuid NOT NULL,
    actor text NOT NULL,
    branch text NOT NULL,
    sha text NOT NULL,
    payload bytea,
    visible_in_merge_request boolean NOT NULL,
    user_initiated boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    finished_at timestamp with time zone,
    pipeline_id bigint,
    error text
);

CREATE TABLE public.ci_pipeline_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE TABLE public.ci_pipeline_schedule_plays (
    schedule_id bigint NOT NULL,
    actor text NOT NULL,
    played_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.ci_pipeline_schedule_variables (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_pipeline_schedule_variables_id_seq),
    schedule_id bigint NOT NULL,
    key text NOT NULL,
    encrypted_value bytea NOT NULL,
    variable_type text NOT NULL
);

CREATE TABLE public.ci_pipeline_schedules (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_pipeline_schedules_id_seq),
    project_id uuid NOT NULL,
    owner text NOT NULL,
    description text NOT NULL,
    reference text NOT NULL,
    cron text NOT NULL,
    cron_timezone text DEFAULT 'UTC' NOT NULL,
    active boolean DEFAULT true NOT NULL,
    next_run_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    encrypted_inputs bytea
);

CREATE TABLE public.ci_pipeline_triggers (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.ci_pipeline_triggers_id_seq),
    project_id uuid NOT NULL,
    owner text NOT NULL,
    description character varying(2048),
    token_digest bytea NOT NULL,
    encrypted_token bytea NOT NULL,
    short_token character varying(4) NOT NULL,
    expires_at timestamp with time zone,
    last_used timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.ci_pipeline_variables (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_pipeline_variables_id_seq),
    pipeline_id bigint NOT NULL,
    key text NOT NULL,
    encrypted_value bytea,
    variable_type text NOT NULL,
    raw boolean NOT NULL
);

CREATE TABLE public.ci_project_variables (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_project_variables_id_seq),
    project_id uuid NOT NULL,
    key text NOT NULL,
    encrypted_value bytea NOT NULL,
    variable_type text NOT NULL,
    protected boolean NOT NULL,
    raw boolean NOT NULL,
    masked boolean NOT NULL,
    hidden boolean NOT NULL,
    description text,
    environment_scope text NOT NULL
);

CREATE TABLE public.ci_resource_groups (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_resource_groups_id_seq),
    project_id uuid NOT NULL,
    key text NOT NULL,
    process_mode text DEFAULT 'unordered' NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.ci_runner_managers (
    runner_id bigint NOT NULL,
    system_id text NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    contacted_at timestamp with time zone DEFAULT now() NOT NULL,
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.ci_runner_managers_id_seq),
    version text,
    revision text,
    platform text,
    architecture text,
    ip_address inet
);

CREATE TABLE public.ci_schedule_owner_checks (
    owner text NOT NULL,
    queued_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.ci_secure_files (
    project_id uuid NOT NULL,
    id bigint NOT NULL,
    name text NOT NULL,
    checksum bytea NOT NULL,
    ciphertext bytea,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    metadata jsonb,
    source_instance text,
    source_project bigint
);

CREATE TABLE public.ci_variable_key_state (
    singleton boolean NOT NULL,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.collapsed_board_lists (
    username text NOT NULL,
    list_id bigint NOT NULL
);

CREATE TABLE public.commit_comments (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.commit_comments_id_seq),
    project_id uuid NOT NULL,
    commit_sha text NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    path text,
    line integer,
    line_type text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    thread_id text,
    updated_at timestamp with time zone
);

CREATE VIEW public.commit_comment_details AS
 SELECT id,
    project_id,
    commit_sha,
    author,
    body,
    path,
    line,
    line_type,
    created_at,
    thread_id,
    updated_at,
    COALESCE(thread_id, "left"(encode(sha256((int8send(id) || uuid_send(project_id))), 'hex'::text), 40)) AS discussion_id
   FROM public.commit_comments n;

CREATE TABLE public.container_registry_cleanups (
    repository_id bigint NOT NULL,
    actor text,
    parameters jsonb NOT NULL,
    run_at timestamp with time zone DEFAULT now() NOT NULL,
    scheduled boolean NOT NULL
);

CREATE TABLE public.container_registry_expiration_policies (
    project_id uuid NOT NULL,
    settings jsonb NOT NULL,
    next_run_at timestamp with time zone NOT NULL
);

CREATE TABLE public.container_registry_repositories (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.container_registry_repositories_id_seq),
    project_id uuid NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cleanup_requested_at timestamp with time zone
);

CREATE TABLE public.container_registry_tag_rules (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.container_registry_tag_rules_id_seq),
    project_id uuid NOT NULL,
    tag_name_pattern text NOT NULL,
    minimum_access_level_for_push smallint NOT NULL,
    minimum_access_level_for_delete smallint NOT NULL
);

CREATE TABLE public.custom_emoji (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.custom_emoji_id_seq),
    namespace_id bigint NOT NULL,
    name text NOT NULL,
    file text NOT NULL,
    creator text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- An outbound process or peer can accept a request while the queue transaction
-- rolls back. Keep the claim independently durable and free of payloads/URLs.
CREATE TABLE public.delivery_effects (
    destination text NOT NULL,
    queue_id bigint NOT NULL,
    part integer DEFAULT 0 NOT NULL,
    source_id text NOT NULL,
    object_kind text NOT NULL,
    object_id bigint,
    payload_sha256 bytea NOT NULL,
    state text NOT NULL,
    receipt text,
    reply_digest bytea,
    unsubscribe_digest bytea,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.deploy_tokens (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.deploy_tokens_id_seq),
    project_id uuid,
    namespace_id bigint,
    name text NOT NULL,
    username text,
    digest bytea NOT NULL,
    scopes text[] NOT NULL,
    expires_at timestamp with time zone,
    revoked boolean DEFAULT false NOT NULL
);

CREATE TABLE public.feature_flag_scopes (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.feature_flag_scopes_id_seq),
    strategy_id bigint NOT NULL,
    environment_scope character varying(255) NOT NULL
);

CREATE TABLE public.feature_flag_strategies (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.feature_flag_strategies_id_seq),
    project_id uuid NOT NULL,
    flag_id bigint NOT NULL,
    name text NOT NULL,
    parameters jsonb NOT NULL,
    user_list_id bigint
);

CREATE TABLE public.feature_flag_user_list_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE TABLE public.feature_flag_user_lists (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.feature_flag_user_lists_id_seq),
    project_id uuid NOT NULL,
    iid bigint NOT NULL,
    name character varying(255) NOT NULL,
    user_xids text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

-- The checkpoint and table guards travel with a frozen instance's pg_dump.
-- The service never takes a row lock here. Only the offline command writes it.
CREATE TABLE public.forge_cutover (
    singleton boolean DEFAULT true NOT NULL,
    checkpoint uuid NOT NULL,
    origin text NOT NULL,
    watermarks jsonb NOT NULL,
    frozen_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.generic_package_files (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.generic_package_files_id_seq),
    package_id bigint NOT NULL,
    path text NOT NULL,
    pipeline_id bigint,
    data bytea NOT NULL,
    sha256 text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    sha1 text,
    pending_delete_at timestamp with time zone,
    -- A version can contain several wheels, chart channels or recipe revisions.
    -- Keep the protocol metadata with the exact bytes that it describes.
    metadata jsonb
);

CREATE TABLE public.generic_packages (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.generic_packages_id_seq),
    project_id uuid NOT NULL,
    name text NOT NULL,
    version text NOT NULL,
    status text NOT NULL,
    latest_pipeline_id bigint,
    creator text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    last_downloaded_at timestamp with time zone,
    package_type text DEFAULT 'generic' NOT NULL,
    npm_manifest jsonb,
    pending_delete_at timestamp with time zone,
    composer_metadata jsonb
);

CREATE TABLE public.gitlab_account_imports (
    source_instance text NOT NULL,
    source_user bigint NOT NULL,
    username text NOT NULL,
    -- A restricted source account exists on the target only as an author. Imports never give it access.
    restricted boolean DEFAULT false NOT NULL
);

CREATE TABLE public.gitlab_ci_pipeline_imports (
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_partition bigint NOT NULL,
    source_id bigint NOT NULL,
    source_digest bytea NOT NULL,
    pipeline_id bigint,
    job_ids jsonb NOT NULL,
    encrypted_variable_snapshot bytea
);

CREATE TABLE public.gitlab_ci_schedule_imports (
    target_project uuid NOT NULL,
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_schedule bigint NOT NULL,
    source_active boolean NOT NULL,
    schedule_id bigint,
    encrypted_fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_ci_variable_imports (
    target_project uuid NOT NULL,
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    variable_key text NOT NULL,
    environment_scope text NOT NULL,
    variable_id bigint
);

CREATE TABLE public.gitlab_deploy_key_grant_imports (
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_key bigint NOT NULL,
    can_push boolean NOT NULL
);

CREATE TABLE public.gitlab_deploy_key_import_projects (
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    target_project uuid
);

CREATE TABLE public.gitlab_deploy_key_imports (
    source_instance text NOT NULL,
    source_key bigint NOT NULL,
    source_user bigint NOT NULL,
    fingerprint text NOT NULL,
    owner_username text NOT NULL,
    title text NOT NULL,
    expires_at timestamp with time zone,
    key_id uuid
);

-- Keep migration receipts independently of project_forks so replay preserves a later unlink.
CREATE TABLE public.gitlab_fork_imports (
    project_id uuid NOT NULL,
    parent_id uuid NOT NULL,
    source_child bigint NOT NULL,
    source_parent bigint NOT NULL
);

CREATE TABLE public.gitlab_generic_package_file_imports (
    target_project uuid NOT NULL,
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_package bigint NOT NULL,
    source_file bigint NOT NULL,
    file_id bigint
);

CREATE TABLE public.gitlab_generic_package_imports (
    target_project uuid NOT NULL,
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_package bigint NOT NULL,
    package_id bigint,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_group_imports (
    namespace_id bigint NOT NULL,
    source_root bigint NOT NULL,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_group_nodes (
    root_namespace_id bigint NOT NULL,
    source_group bigint NOT NULL,
    namespace_id bigint NOT NULL
);

CREATE TABLE public.gitlab_issue_note_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_issue bigint NOT NULL,
    source_note bigint NOT NULL,
    note_id bigint,
    internal_fingerprint bytea
);

CREATE TABLE public.gitlab_label_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_label bigint NOT NULL,
    label_id bigint,
    fingerprint bytea NOT NULL
);

-- Record imported Guest grants at their source level, including after local revocation.
CREATE TABLE public.gitlab_member_imports (
    namespace_id bigint,
    project_id uuid,
    source_container bigint NOT NULL,
    source_member bigint NOT NULL,
    source_user bigint NOT NULL,
    username text NOT NULL,
    access_level integer NOT NULL,
    expires_at date,
    -- Undated inputs carry no source time. Do not infer it from live grants.
    source_created_at timestamp with time zone,
    group_source_created_at timestamp with time zone
);

CREATE TABLE public.gitlab_milestone_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_milestone bigint NOT NULL,
    milestone_id bigint,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_project_merge_settings (
    project_id uuid NOT NULL,
    source_project bigint NOT NULL,
    squash_option text,
    require_resolved_discussions boolean,
    merge_method text
);

CREATE TABLE public.gitlab_project_policy_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    package_registry_level text,
    pipeline_variable_role text,
    packages_enabled boolean,
    container_expiration_policy jsonb,
    container_registry_access_level text,
    lfs_enabled boolean
);

CREATE TABLE public.gitlab_project_webhook_imports (
    source_instance text NOT NULL,
    source_project bigint NOT NULL,
    source_id bigint NOT NULL,
    target_project uuid,
    target_hook bigint,
    snapshot_sha256 bytea NOT NULL
);

CREATE TABLE public.gitlab_release_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_tag text NOT NULL,
    release_id uuid,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_repository_import_projects (
    source_id bigint NOT NULL,
    source_instance text NOT NULL,
    target_project uuid
);

-- CE exports the reviewer and timestamp but omits the reviewed commit.
CREATE TABLE public.gitlab_review_approvals (
    review_id uuid NOT NULL,
    source_user bigint NOT NULL,
    username text NOT NULL,
    approved_at timestamp with time zone NOT NULL
);

-- A CE state event has its own identity and creation time, independent of
-- the closure metric. Keep the receipt if a local deletion removes the event.
CREATE TABLE public.gitlab_review_closures (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_review bigint NOT NULL,
    source_event bigint NOT NULL,
    fingerprint bytea NOT NULL,
    event_id bigint
);

CREATE TABLE public.gitlab_review_external_diffs (
    version_id bigint NOT NULL,
    fingerprint bytea NOT NULL,
    sha256 bytea NOT NULL,
    blob bytea NOT NULL,
    metadata jsonb NOT NULL
);

CREATE TABLE public.gitlab_review_history (
    review_id uuid NOT NULL,
    base_sha text,
    start_sha text,
    head_sha text,
    merge_sha text,
    squash_sha text,
    closed_at timestamp with time zone,
    merged_at timestamp with time zone,
    patch bytea,
    commits jsonb
);

CREATE TABLE public.gitlab_review_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_review bigint NOT NULL,
    review_id uuid,
    source_updated_at timestamp with time zone NOT NULL,
    fingerprint bytea NOT NULL
);

CREATE TABLE public.gitlab_review_note_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_review bigint NOT NULL,
    source_note bigint NOT NULL,
    comment_id bigint,
    fingerprint bytea,
    -- The review import fingerprint covers the body independently of thread membership.
    thread_fingerprint bytea
);

CREATE TABLE public.gitlab_ssh_key_imports (
    source_instance text NOT NULL,
    source_key bigint NOT NULL,
    source_user bigint NOT NULL,
    fingerprint text NOT NULL,
    key_id uuid
);

CREATE TABLE public.gitlab_upload_imports (
    project_id uuid NOT NULL,
    secret text NOT NULL,
    filename text NOT NULL,
    sha256 bytea NOT NULL,
    upload_id bigint,
    source_upload_id bigint,
    source_metadata_sha256 bytea
);

CREATE TABLE public.gitlab_wiki_imports (
    target_project uuid NOT NULL,
    source_project bigint NOT NULL,
    source_sha text NOT NULL,
    source_level text NOT NULL
);

CREATE TABLE public.group_milestone_counters (
    group_id bigint NOT NULL,
    last_iid bigint NOT NULL
);

-- Recheck permissions in the worker. A deleted destination must never turn a
-- request to move into a group into a request to create a top-level namespace.
CREATE TABLE public.group_transfer_requests (
    namespace_id bigint NOT NULL,
    requested_by text NOT NULL,
    new_parent_id bigint,
    requested_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.incoming_note_messages (
    username text NOT NULL,
    message_digest bytea NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL
);

-- An immutable actor snapshot and field names suffice. Never store password or token values.
CREATE TABLE public.instance_admin_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.instance_admin_events_id_seq),
    actor_id bigint NOT NULL,
    actor text NOT NULL,
    subject_id bigint,
    action text NOT NULL,
    fields text[] DEFAULT '{}'::text[] NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.instance_settings (
    singleton boolean DEFAULT true NOT NULL,
    signup_enabled boolean DEFAULT true NOT NULL,
    can_create_group boolean DEFAULT true NOT NULL,
    top_level_group_creation_enabled boolean DEFAULT true NOT NULL,
    default_projects_limit integer DEFAULT 100000 NOT NULL,
    minimum_password_length integer DEFAULT 8 NOT NULL,
    deletion_adjourned_period integer DEFAULT 30 NOT NULL,
    -- CE stores the syntax scheme separately from the interface theme.
    default_syntax_highlighting_theme integer DEFAULT 1 NOT NULL
);

-- Destinations and credentials stay encrypted in integrations. The queue
-- stores only the event and progress through the configured channel list.
CREATE TABLE public.integration_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.integration_deliveries_id_seq),
    integration_id bigint NOT NULL,
    project_id uuid NOT NULL,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    event_id uuid DEFAULT gen_random_uuid() NOT NULL,
    channel_index integer DEFAULT 0 NOT NULL,
    attempts smallint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    available_at timestamp with time zone DEFAULT now() NOT NULL,
    -- The cursor advances only after a confirmed write to Jira. It contains
    -- an issue id, the number of completed transitions and a comment flag.
    jira_progress jsonb,
    manual_retry boolean DEFAULT false NOT NULL
);

-- Keep only the queued event for an explicit resend. Never keep the endpoint,
-- outbound headers, credentials, or the remote server's response body here.
CREATE TABLE public.integration_hook_logs (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.integration_hook_logs_id_seq),
    integration_id bigint NOT NULL,
    project_id uuid NOT NULL,
    event_type text NOT NULL,
    event_id uuid NOT NULL,
    payload jsonb NOT NULL,
    attempt smallint NOT NULL,
    response_status text NOT NULL,
    execution_duration double precision NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE VIEW public.issue_discussion_notes AS
 SELECT id,
    issue_id,
    author,
    body,
    created_at,
    updated_at,
    internal,
    thread_id,
    COALESCE(thread_id, imported_discussion_id, public.forge_issue_discussion_id(issue_id, id)) AS discussion_id
   FROM public.issue_notes n;

-- Issue title and description changes are system notes, not mutable comments.
-- Share the note sequence so a system note can never address a real comment.
CREATE TABLE public.issue_edit_events (
    id bigint DEFAULT nextval('public.issue_notes_id_seq'::regclass) NOT NULL,
    issue_id bigint NOT NULL,
    author text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    old_title text,
    new_title text
);

CREATE TABLE public.issue_state_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_state_events_id_seq),
    issue_id bigint NOT NULL,
    author text NOT NULL,
    state text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    gitlab_source_id bigint,
    -- Only an attested imported closure can carry a source commit.
    source_commit text
);

-- State events are displayed as synthetic notes, separate from ordinary REST notes.
CREATE VIEW public.issue_activity AS
 SELECT n.id,
    n.issue_id,
    n.author,
    n.body,
    n.created_at,
    n.updated_at,
    false AS system,
    n.internal,
    n.discussion_id,
        CASE
            WHEN (n.thread_id IS NULL) THEN n.id
            ELSE ( SELECT r.id
               FROM public.issue_discussion_notes r
              WHERE ((r.issue_id = n.issue_id) AND (r.discussion_id = n.discussion_id) AND (r.internal = n.internal))
              ORDER BY r.id
             LIMIT 1)
        END AS discussion_root_id
   FROM public.issue_discussion_notes n
UNION ALL
 SELECT (- issue_state_events.id) AS id,
    issue_state_events.issue_id,
    issue_state_events.author,
    issue_state_events.state AS body,
    issue_state_events.created_at,
    issue_state_events.created_at AS updated_at,
    true AS system,
    false AS internal,
    NULL::text AS discussion_id,
    NULL::bigint AS discussion_root_id
   FROM public.issue_state_events
UNION ALL
 SELECT issue_edit_events.id,
    issue_edit_events.issue_id,
    issue_edit_events.author,
    COALESCE(((('changed title from '::text || issue_edit_events.old_title) || ' to '::text) || issue_edit_events.new_title), 'changed the description'::text) AS body,
    issue_edit_events.created_at,
    issue_edit_events.created_at AS updated_at,
    true AS system,
    false AS internal,
    public.forge_issue_discussion_id(issue_edit_events.issue_id, issue_edit_events.id) AS discussion_id,
    NULL::bigint AS discussion_root_id
   FROM public.issue_edit_events;

-- A mention belongs to the issue's history even after the MR text changes.
CREATE TABLE public.issue_review_mentions (
    id bigint DEFAULT nextval('public.issue_notes_id_seq'::regclass) NOT NULL,
    issue_id bigint NOT NULL,
    review_id uuid NOT NULL,
    author text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.reviews (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    author text NOT NULL,
    title text NOT NULL,
    source_branch text NOT NULL,
    target_branch text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    api_id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.reviews_api_id_seq),
    iid bigint NOT NULL,
    description text DEFAULT '' NOT NULL,
    milestone_id bigint,
    remove_source_branch boolean DEFAULT false NOT NULL,
    imported_state text,
    squash boolean DEFAULT false NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    retarget_diff_refs jsonb,
    updated_by_id bigint,
    last_edited_by_id bigint,
    last_edited_at timestamp with time zone,
    time_estimate integer DEFAULT 0 NOT NULL,
    description_is_null boolean DEFAULT false NOT NULL
);

-- Only readers with access to both issues and merge requests may use this view.
CREATE VIEW public.issue_activity_with_reviews AS
 SELECT issue_activity.id,
    issue_activity.issue_id,
    issue_activity.author,
    issue_activity.body,
    issue_activity.created_at,
    issue_activity.updated_at,
    issue_activity.system,
    issue_activity.internal,
    issue_activity.discussion_id,
    issue_activity.discussion_root_id
   FROM public.issue_activity
UNION ALL
 SELECT m.id,
    m.issue_id,
    m.author,
    ('mentioned in merge request !'::text || r.iid) AS body,
    m.created_at,
    m.created_at AS updated_at,
    true AS system,
    false AS internal,
    public.forge_issue_discussion_id(m.issue_id, m.id) AS discussion_id,
    NULL::bigint AS discussion_root_id
   FROM ((public.issue_review_mentions m
     JOIN public.issues i ON ((i.id = m.issue_id)))
     JOIN public.reviews r ON (((r.id = m.review_id) AND (r.project_id = i.project_id))));

CREATE TABLE public.issue_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE TABLE public.issue_design_actions (
    issue_id bigint NOT NULL,
    version_id bigint NOT NULL,
    design_id bigint NOT NULL,
    event text NOT NULL,
    oid text,
    content bytea
);

-- The position belongs to the discussion. Removing the first note must not
-- discard another author's replies or their anchor on the original version.
CREATE TABLE public.issue_design_discussions (
    id uuid NOT NULL,
    issue_id bigint NOT NULL,
    design_id bigint NOT NULL,
    version_id bigint NOT NULL,
    x integer NOT NULL,
    y integer NOT NULL,
    width integer NOT NULL,
    height integer NOT NULL,
    resolved_by text,
    resolved_at timestamp with time zone,
    source_thread text,
    had_old_path boolean DEFAULT false NOT NULL,
    original_x integer,
    original_y integer,
    original_width integer,
    original_height integer
);

-- GraphQL NoteID is global across all noteables, including migrated reviews.
CREATE TABLE public.issue_design_notes (
    id bigint DEFAULT nextval('public.issue_notes_id_seq'::regclass) NOT NULL,
    discussion_id uuid NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    editor text,
    imported boolean DEFAULT false NOT NULL,
    last_edited_at timestamp with time zone
);

CREATE TABLE public.issue_design_versions (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_design_versions_id_seq),
    issue_id bigint NOT NULL,
    sha text NOT NULL,
    author text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    -- A project's private design Git history can alternate between issues.
    parent_sha text
);

CREATE TABLE public.issue_designs (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_designs_id_seq),
    issue_id bigint NOT NULL,
    iid bigint NOT NULL,
    filename text NOT NULL,
    relative_position integer,
    -- Native uploads set this explicitly when they first introduce a filename.
    imported boolean DEFAULT true NOT NULL
);

CREATE TABLE public.issue_email_participants (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_email_participants_id_seq),
    issue_id bigint NOT NULL,
    email text NOT NULL
);

CREATE TABLE public.issue_links (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_links_id_seq),
    source_id bigint NOT NULL,
    target_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.issue_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.issue_note_awards_id_seq),
    note_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE VIEW public.issue_note_details AS
 SELECT n.id,
    n.issue_id,
    n.author,
    n.body,
    n.created_at,
    n.updated_at,
    a.api_id AS author_id
   FROM (public.issue_notes n
     JOIN public.accounts a ON ((a.username = n.author)))
  WHERE (NOT n.internal);

-- The issue timeline also contains system notes, which have no resolution state.
CREATE VIEW public.issue_note_resolution AS
 SELECT n.id,
    jsonb_build_object('type', 'DiscussionNote', 'resolvable', true, 'resolved', (n.resolved_at IS NOT NULL), 'resolved_at', n.resolved_at, 'resolved_by',
        CASE
            WHEN (a.username IS NOT NULL) THEN jsonb_build_object('id', a.api_id, 'username', a.username, 'name', COALESCE(a.display_name, a.username))
            ELSE NULL::jsonb
        END) AS attributes
   FROM (public.issue_notes n
     LEFT JOIN public.accounts a ON ((a.username = n.resolved_by)))
  WHERE (n.thread_id IS NOT NULL);

CREATE TABLE public.issue_zoom_meetings (
    issue_id bigint NOT NULL,
    url text NOT NULL
);

-- A group subscription covers the label in all projects. A project subscription
-- is local to that project, including when its label is inherited or promoted.
CREATE TABLE public.label_subscriptions (
    label_id bigint NOT NULL,
    username text NOT NULL,
    project_id uuid
);

-- One scope per chat identity, project and effective service configuration.
-- Applications hold a scoped integration lock before changing the binding.
CREATE TABLE public.mattermost_command_accounts (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.mattermost_command_accounts_id_seq),
    project_id uuid NOT NULL,
    integration_id bigint NOT NULL,
    team_id text NOT NULL,
    chat_id text NOT NULL,
    team_domain text NOT NULL,
    chat_name text NOT NULL,
    username text,
    challenge_digest bytea,
    expires_at timestamp with time zone,
    can_execute boolean DEFAULT false NOT NULL
);

CREATE TABLE public.membership_invitations (
    group_id bigint,
    project_id uuid,
    invite_email text NOT NULL,
    token_digest bytea NOT NULL,
    invited_by text NOT NULL,
    access_level integer NOT NULL,
    expires_at date,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    -- Use a numeric action ID to keep invitation credentials out of URLs.
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.membership_invitations_id_seq)
);

-- A pending request is not a grant. Only an explicit approval adds a member.
CREATE TABLE public.membership_requests (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.membership_requests_id_seq),
    group_id bigint,
    project_id uuid,
    user_id bigint NOT NULL,
    requested_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL
);

CREATE TABLE public.merge_closing_links (
    review_id uuid NOT NULL,
    issue_id bigint NOT NULL
);

CREATE TABLE public.merge_issue_jobs (
    id uuid NOT NULL,
    review_id uuid NOT NULL,
    actor text NOT NULL,
    guarded boolean DEFAULT false NOT NULL,
    prepared_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.merge_issue_targets (
    job_id uuid NOT NULL,
    issue_id bigint NOT NULL,
    state_version bigint NOT NULL
);

-- A stage without a row is repeated on resume. Importers recognize their own receipts.
CREATE TABLE public.migration_checkpoints (
    source_instance text NOT NULL,
    object text NOT NULL,
    stage text NOT NULL,
    input_sha256 text NOT NULL,
    result_sha256 text,
    completed_at timestamp with time zone DEFAULT now() NOT NULL
);

-- One coordinated migration per source instance. The row pins everything a resume depends on.
CREATE TABLE public.migration_runs (
    source_instance text NOT NULL,
    manifest_sha256 text NOT NULL,
    build_sha256 text NOT NULL,
    storage text NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.milestone_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE VIEW public.namespace_access AS
 SELECT namespace_id,
    actor,
    access_level
   FROM public.namespace_membership
  WHERE (access_level >= 20);

CREATE TABLE public.namespace_package_settings (
    namespace_id bigint,
    project_id uuid,
    generic_duplicates_allowed boolean DEFAULT true NOT NULL,
    generic_duplicate_exception_regex text DEFAULT '' NOT NULL,
    npm_package_requests_forwarding boolean,
    lock_npm_package_requests_forwarding boolean DEFAULT false NOT NULL,
    npm_allow_packages_in_multiple_projects boolean,
    pypi_package_requests_forwarding boolean,
    lock_pypi_package_requests_forwarding boolean DEFAULT false NOT NULL
);

-- Reserve one canonical path across both tables, including unpublished projects.
CREATE TABLE public.namespace_routes (
    full_path text NOT NULL,
    namespace_id bigint,
    project_id uuid
);

-- A CE namespace visit records one project or group, even without a visible project.
CREATE TABLE public.navigation_namespace_visits (
    username text NOT NULL,
    project_id uuid,
    visited_at timestamp with time zone NOT NULL,
    group_id bigint
);

CREATE TABLE public.navigation_pins (
    username text NOT NULL,
    panel text NOT NULL,
    item_ids text[] NOT NULL
);

-- References, not snapshots: deletion cancels delivery, retry reads the current visible text.
CREATE TABLE public.notification_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.notification_deliveries_id_seq),
    project_id uuid NOT NULL,
    issue_iid bigint,
    review_iid bigint,
    issue_note_id bigint,
    review_note_id bigint,
    author text NOT NULL,
    username text NOT NULL,
    event text NOT NULL,
    revision timestamp with time zone NOT NULL,
    mentioned boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt timestamp with time zone DEFAULT now(),
    sent_at timestamp with time zone,
    reply_digest bytea,
    unsubscribe_digest bytea
);

CREATE TABLE public.npm_package_tags (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.npm_package_tags_id_seq),
    project_id uuid NOT NULL,
    package_name text NOT NULL,
    tag text NOT NULL,
    package_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.oauth_applications (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.oauth_applications_id_seq),
    name text NOT NULL,
    client_id text NOT NULL,
    secret_digest bytea NOT NULL,
    redirect_uris text[] NOT NULL,
    scopes text[] NOT NULL,
    confidential boolean NOT NULL
);

CREATE TABLE public.oauth_authorization_codes (
    digest bytea NOT NULL,
    application_id bigint NOT NULL,
    username text NOT NULL,
    redirect_uri text NOT NULL,
    scopes text[] NOT NULL,
    challenge text,
    expires_at timestamp with time zone DEFAULT (statement_timestamp() + '00:10:00'::interval) NOT NULL
);

CREATE TABLE public.oauth_grants (
    digest bytea NOT NULL,
    refresh_digest bytea NOT NULL,
    application_id bigint NOT NULL,
    username text NOT NULL,
    scopes text[] NOT NULL,
    created_at timestamp with time zone DEFAULT statement_timestamp() NOT NULL,
    expires_at timestamp with time zone DEFAULT (statement_timestamp() + '02:00:00'::interval) NOT NULL
);

CREATE TABLE public.package_protection_rules (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.package_protection_rules_id_seq),
    project_id uuid NOT NULL,
    package_type text NOT NULL,
    package_name_pattern text NOT NULL,
    minimum_access_level_for_push smallint,
    minimum_access_level_for_delete smallint
);

-- A deployment survives pipeline, job and artifact cleanup. Pending rows contain
-- the immutable upload. The worker keeps only files beneath the publish root.
CREATE TABLE public.pages_deployments (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.pages_deployments_id_seq),
    project_id uuid NOT NULL,
    job_id bigint NOT NULL,
    pipeline_id bigint NOT NULL,
    actor text NOT NULL,
    root_directory text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    status text DEFAULT 'pending' NOT NULL,
    archive bytea,
    delete_at timestamp with time zone,
    archive_size integer DEFAULT 0 NOT NULL,
    file_count integer DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.pages_files (
    deployment_id bigint NOT NULL,
    path text NOT NULL,
    data bytea NOT NULL
);

-- Never send a Forge login cookie to user-controlled content.
CREATE TABLE public.pages_sessions (
    digest bytea NOT NULL,
    project_id uuid NOT NULL,
    session_digest bytea NOT NULL,
    ticket boolean NOT NULL,
    expires_at timestamp with time zone NOT NULL
);

-- A repository cannot be removed before its database transaction commits.
-- Retain only the immutable storage identifier until the filesystem catches up.
CREATE TABLE public.pending_repository_removals (
    project_id uuid NOT NULL,
    queued_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.personal_access_tokens (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.personal_access_tokens_id_seq),
    username text NOT NULL,
    name text NOT NULL,
    description text DEFAULT '' NOT NULL,
    digest bytea NOT NULL,
    scopes text[] NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    expires_at date NOT NULL,
    last_used_at timestamp with time zone,
    revoked_at timestamp with time zone,
    -- An omitted description differs from an explicitly empty one.
    description_provided boolean DEFAULT true NOT NULL,
    last_used_ips text[] DEFAULT '{}'::text[] NOT NULL,
    granular_scopes jsonb
);

CREATE VIEW public.personal_targets AS
 SELECT issues.project_id,
    'Issue'::text AS kind,
    issues.id AS target_id,
    issues.iid,
    issues.title,
    issues.description,
    issues.created_at,
    ('?issue='::text || issues.iid) AS query
   FROM public.issues
UNION ALL
 SELECT reviews.project_id,
    'MergeRequest'::text AS kind,
    reviews.api_id AS target_id,
    reviews.iid,
    reviews.title,
    reviews.description,
    reviews.created_at,
    ('?review='::text || reviews.id) AS query
   FROM public.reviews;

CREATE TABLE public.personal_todos (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.personal_todos_id_seq),
    username text NOT NULL,
    project_id uuid NOT NULL,
    issue_iid bigint,
    review_iid bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    done_at timestamp with time zone,
    action text DEFAULT 'marked' NOT NULL,
    author_name text NOT NULL,
    issue_note_id bigint,
    review_note_id bigint,
    -- A snoozed item remains pending and reappears automatically at this instant.
    snoozed_until timestamp with time zone
);

CREATE TABLE public.pipeline_webhook_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.pipeline_webhook_deliveries_id_seq),
    hook_id bigint NOT NULL,
    event_id uuid NOT NULL,
    payload jsonb NOT NULL,
    attempts smallint DEFAULT 0 NOT NULL,
    available_at timestamp with time zone DEFAULT now() NOT NULL,
    event_type text DEFAULT 'pipeline' NOT NULL
);

CREATE TABLE public.project_avatars (
    project_id uuid NOT NULL,
    content_type text NOT NULL,
    content bytea NOT NULL
);

CREATE TABLE public.project_board_lists (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_board_lists_id_seq),
    project_id uuid,
    board_id bigint NOT NULL,
    label_id bigint,
    "position" bigint,
    kind text DEFAULT 'label' NOT NULL,
    group_id bigint
);

CREATE TABLE public.project_boards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_boards_id_seq),
    project_id uuid,
    name text NOT NULL,
    hide_backlog_list boolean DEFAULT false NOT NULL,
    hide_closed_list boolean DEFAULT false NOT NULL,
    group_id bigint
);

CREATE TABLE public.project_daily_fetches (
    project_id uuid NOT NULL,
    day date NOT NULL,
    fetches bigint NOT NULL
);

CREATE TABLE public.project_deploy_keys (
    project_id uuid NOT NULL,
    key_id uuid NOT NULL,
    can_push boolean DEFAULT false NOT NULL
);

-- Design objects are never reachable via the code repository or project LFS API.
CREATE TABLE public.project_design_bundles (
    project_id uuid NOT NULL,
    bundle bytea NOT NULL,
    versions integer NOT NULL
);

CREATE TABLE public.project_export_requests (
    project_id uuid NOT NULL,
    actor text NOT NULL,
    download boolean NOT NULL,
    requested_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.project_exports (
    project_id uuid NOT NULL,
    actor text NOT NULL,
    requested_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    description text,
    excluded text[] NOT NULL,
    state text DEFAULT 'queued' NOT NULL,
    completed_at timestamp with time zone,
    archive bytea
);

CREATE TABLE public.project_feature_flags (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_feature_flags_id_seq),
    project_id uuid NOT NULL,
    name character varying(63) NOT NULL,
    description character varying(255),
    active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_forks (
    project_id uuid NOT NULL,
    parent_id uuid NOT NULL,
    creator text NOT NULL,
    selected_branch text,
    copied_repository boolean DEFAULT true NOT NULL
);

CREATE TABLE public.project_redirects (
    full_path text NOT NULL,
    project_id uuid NOT NULL
);

CREATE TABLE public.project_releases (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    tag_name text NOT NULL,
    name text NOT NULL,
    description text NOT NULL,
    author text,
    commit_sha text NOT NULL,
    released_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    api_id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.project_releases_api_id_seq)
);

CREATE TABLE public.project_repository_health (
    project_id uuid NOT NULL,
    generated_at timestamp with time zone[] NOT NULL,
    report jsonb
);

CREATE TABLE public.project_repository_tasks (
    project_id uuid NOT NULL,
    kind text NOT NULL,
    job_id text DEFAULT substr(replace((gen_random_uuid())::text, '-'::text, ''::text), 1, 24) NOT NULL,
    generation bigint DEFAULT 1 NOT NULL,
    due_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_repository_usage (
    project_id uuid NOT NULL,
    repository_size bigint NOT NULL,
    commit_count bigint NOT NULL,
    lfs_objects_size bigint NOT NULL,
    measured_at timestamp with time zone DEFAULT now() NOT NULL,
    wiki_size bigint DEFAULT 0 NOT NULL
);

CREATE TABLE public.project_stars (
    project_id uuid NOT NULL,
    username text NOT NULL,
    starred_since timestamp with time zone DEFAULT now()
);

-- Topic names remain on projects. Allocate a permanent numeric REST identifier
-- independently of project order, visibility and the lifetime of an assignment.
CREATE TABLE public.project_topic_ids (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_topic_ids_id_seq),
    name text NOT NULL
);

CREATE TABLE public.project_upload_chunks (
    upload_id bigint NOT NULL,
    chunk_no integer NOT NULL,
    contents bytea NOT NULL
);

-- Group and project Markdown attachments use the same chunk store. Every
-- upload belongs to exactly one scope, with internal issue links project-only.
CREATE TABLE public.project_uploads (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_uploads_id_seq),
    project_id uuid,
    secret text NOT NULL,
    filename text NOT NULL,
    uploaded_by text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    size bigint DEFAULT 0 NOT NULL,
    sha256 bytea,
    file_header bytea DEFAULT '\x'::bytea NOT NULL,
    internal_issue_id bigint,
    group_id bigint
);

CREATE TABLE public.project_webhook_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.project_webhook_events_id_seq),
    hook_id bigint NOT NULL,
    url text NOT NULL,
    trigger text NOT NULL,
    request_headers jsonb NOT NULL,
    request_data jsonb NOT NULL,
    response_headers jsonb NOT NULL,
    response_body text NOT NULL,
    execution_duration double precision NOT NULL,
    response_status text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.project_webhook_resend_limits (
    project_id uuid NOT NULL,
    actor text NOT NULL,
    window_started timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    attempts smallint DEFAULT 1 NOT NULL
);

CREATE TABLE public.push_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.push_events_id_seq),
    receipt uuid NOT NULL,
    project_id uuid NOT NULL,
    actor text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    branch text NOT NULL,
    old_oid text,
    new_oid text,
    commit_count bigint NOT NULL,
    commit_title text,
    tag boolean DEFAULT false NOT NULL
);

CREATE TABLE public.recently_viewed_items (
    username text NOT NULL,
    project_id uuid NOT NULL,
    kind text NOT NULL,
    target_number bigint NOT NULL,
    viewed_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.release_links (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.release_links_id_seq),
    release_id uuid NOT NULL,
    name text NOT NULL,
    url text NOT NULL,
    link_type text NOT NULL,
    filepath text
);

-- Promoting a milestone preserves the ID used by existing releases. Apply
-- the same planning scope check as issue and merge request assignments.
CREATE TABLE public.release_milestones (
    project_id uuid NOT NULL,
    release_id uuid NOT NULL,
    milestone_id bigint NOT NULL
);

CREATE TABLE public.release_pin_journal (
    release_id uuid NOT NULL,
    project_id uuid NOT NULL
);

CREATE TABLE public.resource_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.resource_events_id_seq),
    issue_id bigint,
    review_id bigint,
    author text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    kind text NOT NULL,
    action text NOT NULL,
    label_id bigint,
    milestone_id bigint,
    milestone_state text
);

CREATE TABLE public.resource_token_bots (
    username text NOT NULL,
    project_id uuid,
    namespace_id bigint,
    access_level integer NOT NULL
);

-- Share the project event ID namespace with existing push events.
CREATE TABLE public.review_activity (
    id bigint DEFAULT nextval('public.push_events_id_seq'::regclass) NOT NULL,
    review_id uuid NOT NULL,
    action text NOT NULL,
    actor text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.review_approvals (
    review_id uuid NOT NULL,
    username text NOT NULL,
    head_sha text NOT NULL,
    approved_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.review_assignees (
    project_id uuid NOT NULL,
    review_iid bigint NOT NULL,
    member_name text,
    owner_name text
);

CREATE TABLE public.review_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_awards_id_seq),
    review_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- Unmerged review text is not evidence that a merge closed an issue.
-- Existing merge receipts and issue state remain untouched.
CREATE TABLE public.review_closing_candidates (
    review_id uuid NOT NULL,
    issue_id bigint NOT NULL
);

CREATE TABLE public.review_comments (
    id bigint DEFAULT nextval('public.issue_notes_id_seq'::regclass) NOT NULL,
    review_id uuid NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    updated_at timestamp with time zone DEFAULT now(),
    thread_id text,
    "position" jsonb,
    original_position jsonb,
    -- A GraphQL NoteID has no parent. New notes share one sequence across noteables.
    legacy_graphql_id bigint,
    -- Source addresses identify individual notes without making them resolvable.
    imported_discussion_id text
);

CREATE TABLE public.review_threads (
    review_id uuid NOT NULL,
    id text DEFAULT public.forge_discussion_id() NOT NULL,
    imported boolean DEFAULT false NOT NULL,
    resolved_at timestamp with time zone,
    resolved_by text
);

CREATE VIEW public.review_comment_details AS
 SELECT c.id,
    c.review_id,
    c.author,
    c.body,
    c.created_at,
    c.updated_at,
    c.thread_id,
    c."position",
    c.original_position,
    COALESCE(c.thread_id, c.imported_discussion_id, "left"(encode(sha256((uuid_send(c.review_id) || int8send(c.id))), 'hex'::text), 40)) AS discussion_id,
    (((jsonb_strip_nulls(jsonb_build_object('type',
        CASE
            WHEN (c."position" IS NOT NULL) THEN 'DiffNote'::text
            WHEN (c.thread_id IS NOT NULL) THEN 'DiscussionNote'::text
            ELSE NULL::text
        END)) || jsonb_build_object('resolvable', (c.thread_id IS NOT NULL))) ||
        CASE
            WHEN (c.thread_id IS NULL) THEN '{}'::jsonb
            ELSE jsonb_build_object('resolved', (t.resolved_at IS NOT NULL), 'resolved_at', t.resolved_at, 'resolved_by',
            CASE
                WHEN (a.username IS NOT NULL) THEN jsonb_build_object('id', a.api_id, 'username', a.username, 'name', a.username)
                ELSE NULL::jsonb
            END)
        END) ||
        CASE
            WHEN (c."position" IS NULL) THEN '{}'::jsonb
            ELSE jsonb_build_object('position', c."position")
        END) AS attributes
   FROM ((public.review_comments c
     LEFT JOIN public.review_threads t ON (((t.review_id = c.review_id) AND (t.id = c.thread_id))))
     LEFT JOIN public.accounts a ON ((a.username = t.resolved_by)));

CREATE TABLE public.review_comment_drafts (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_comment_drafts_id_seq),
    review_id uuid NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    discussion_id text,
    "position" jsonb,
    start_thread boolean DEFAULT false NOT NULL,
    resolve_discussion boolean DEFAULT false NOT NULL
);

-- Preserve the selected commit metadata across force pushes and Git pruning.
CREATE TABLE public.review_context_commits (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_context_commits_id_seq),
    review_id uuid NOT NULL,
    sha text NOT NULL,
    details jsonb NOT NULL
);

CREATE TABLE public.review_counters (
    project_id uuid NOT NULL,
    last_iid bigint NOT NULL
);

CREATE TABLE public.review_labels (
    project_id uuid NOT NULL,
    review_iid bigint NOT NULL,
    label_id bigint NOT NULL
);

CREATE VIEW public.review_details AS
 SELECT r.id,
    r.project_id,
    r.author,
    r.title,
    r.source_branch,
    r.target_branch,
    r.created_at,
    r.api_id,
    r.iid,
    r.description,
    m.id AS milestone_id,
    a.api_id AS author_id,
    m.title AS milestone_title,
    m.data AS milestone,
    member.api_id AS assignee_id,
    member.username AS assignee_name,
    ARRAY( SELECT l.name
           FROM (public.review_labels x_1
             JOIN public.project_labels l ON ((l.id = x_1.label_id)))
          WHERE ((x_1.project_id = r.project_id) AND (x_1.review_iid = r.iid) AND public.forge_planning_scope(r.project_id, l.project_id, l.group_id))
          ORDER BY (l.name COLLATE "C")) AS labels,
    r.remove_source_branch,
    r.squash
   FROM ((((public.reviews r
     JOIN public.accounts a ON ((a.username = r.author)))
     LEFT JOIN public.milestone_details m ON (((m.id = r.milestone_id) AND public.forge_planning_scope(r.project_id, m.project_id, m.group_id))))
     LEFT JOIN public.review_assignees x ON (((x.project_id = r.project_id) AND (x.review_iid = r.iid))))
     LEFT JOIN public.accounts member ON (((member.username = COALESCE(x.member_name, x.owner_name)) AND (EXISTS ( SELECT
           FROM public.project_access a_1
          WHERE ((a_1.id = x.project_id) AND (a_1.actor = member.username)))))));

CREATE TABLE public.review_diff_versions (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_diff_versions_id_seq),
    review_id uuid NOT NULL,
    event_id uuid NOT NULL,
    base_commit_sha text NOT NULL,
    start_commit_sha text NOT NULL,
    head_commit_sha text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.review_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_note_awards_id_seq),
    note_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- At most one outstanding rebase per review. Pending work survives restarts.
-- Store the authorization digest only until publication or rejection.
CREATE TABLE public.review_rebases (
    review_id uuid NOT NULL,
    queued_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    completed_at timestamp with time zone,
    actor text NOT NULL,
    token_digest bytea,
    source_branch text NOT NULL,
    target_branch text NOT NULL,
    head_sha text NOT NULL,
    base_sha text NOT NULL,
    result_sha text,
    skip_ci boolean NOT NULL,
    failed boolean DEFAULT false NOT NULL
);

CREATE TABLE public.review_reviewers (
    project_id uuid NOT NULL,
    review_iid bigint NOT NULL,
    username text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    unapproved_sha text
);

CREATE TABLE public.review_sources (
    review_id uuid NOT NULL,
    source_project_id uuid NOT NULL,
    initial_sha text,
    detached boolean DEFAULT false NOT NULL
);

CREATE TABLE public.review_work_items (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.review_work_items_id_seq),
    review_id uuid NOT NULL,
    issue_id bigint NOT NULL,
    closes boolean NOT NULL
);

CREATE TABLE public.snippet_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.snippet_awards_id_seq),
    snippet_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.snippet_note_awards (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.snippet_note_awards_id_seq),
    note_id bigint NOT NULL,
    username text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.snippet_notes (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.snippet_notes_id_seq),
    snippet_id bigint NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    discussion_id text DEFAULT public.forge_discussion_id() NOT NULL,
    individual boolean NOT NULL
);

CREATE TABLE public.snippets (
    id bigint GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME public.snippets_id_seq),
    repo_id uuid NOT NULL,
    owner text NOT NULL,
    title text NOT NULL,
    description text,
    visibility text NOT NULL,
    file_paths text[] NOT NULL,
    head text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    project_id uuid
);

CREATE TABLE public.system_webhook_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.system_webhook_deliveries_id_seq),
    hook_id bigint NOT NULL,
    event_id uuid DEFAULT gen_random_uuid() NOT NULL,
    event_type text DEFAULT 'lifecycle' NOT NULL,
    payload jsonb NOT NULL,
    available_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    attempts smallint DEFAULT 0 NOT NULL
);

CREATE TABLE public.system_webhook_events (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.system_webhook_events_id_seq),
    hook_id bigint NOT NULL,
    event_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    request_headers jsonb NOT NULL,
    request_data jsonb NOT NULL,
    response_status text NOT NULL,
    response_body text NOT NULL,
    response_headers jsonb NOT NULL,
    execution_duration double precision NOT NULL,
    url text NOT NULL
);

CREATE TABLE public.system_webhook_rate_limits (
    actor text NOT NULL,
    operation text NOT NULL,
    window_started timestamp with time zone DEFAULT statement_timestamp() NOT NULL,
    count integer DEFAULT 1 NOT NULL
);

CREATE TABLE public.system_webhooks (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.system_webhooks_id_seq),
    url text NOT NULL,
    name text,
    description text,
    encrypted_token bytea,
    encrypted_signing_token bytea,
    push_events boolean DEFAULT false NOT NULL,
    tag_push_events boolean DEFAULT false NOT NULL,
    merge_requests_events boolean DEFAULT false NOT NULL,
    repository_update_events boolean DEFAULT true NOT NULL,
    enable_ssl_verification boolean DEFAULT true NOT NULL,
    push_events_branch_filter text,
    branch_filter_strategy text DEFAULT 'wildcard' NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.thread_subscriptions (
    username text NOT NULL,
    project_id uuid NOT NULL,
    issue_iid bigint,
    review_iid bigint,
    subscribed boolean NOT NULL
);

CREATE TABLE public.timelogs (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.timelogs_id_seq),
    issue_id bigint,
    review_id uuid,
    actor text NOT NULL,
    time_spent integer NOT NULL,
    spent_at timestamp with time zone DEFAULT now() NOT NULL,
    summary character varying(255)
);

CREATE TABLE public.user_callout_dismissals (
    username text NOT NULL,
    feature_name text NOT NULL,
    dismissed_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

-- Only the CE user_preferences columns needed for the self-service API.
-- Leave missing rows absent. GitLab builds defaults in memory until a save.
CREATE TABLE public.user_preferences (
    id bigint NOT NULL,
    user_id bigint NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    show_whitespace_in_diffs boolean DEFAULT true NOT NULL,
    view_diffs_file_by_file boolean DEFAULT false NOT NULL,
    pass_user_identities_to_ci_jwt boolean DEFAULT false NOT NULL,
    policy_advanced_editor boolean DEFAULT false NOT NULL,
    emoji_skin_tone smallint DEFAULT 0 NOT NULL,
    mobile_push_working_hours jsonb DEFAULT '{}'::jsonb NOT NULL,
    projects_sort character varying(64)
);

CREATE SEQUENCE public.user_preferences_id_seq;

ALTER SEQUENCE public.user_preferences_id_seq OWNED BY public.user_preferences.id;

CREATE TABLE public.user_statuses (
    username text NOT NULL,
    emoji text NOT NULL,
    message text,
    availability text NOT NULL,
    clear_status_at timestamp with time zone
);

CREATE TABLE public.wiki_activity (
    id bigint DEFAULT nextval('public.push_events_id_seq'::regclass) NOT NULL,
    seq bigint NOT NULL,
    slug text NOT NULL,
    action text NOT NULL,
    actor text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.wiki_awards (
    project_id uuid NOT NULL,
    page_id bigint NOT NULL,
    note_id bigint,
    username text NOT NULL,
    name text NOT NULL
);

CREATE TABLE public.wiki_commits (
    seq bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.wiki_commits_seq_seq),
    project_id uuid NOT NULL,
    sha text NOT NULL
);

CREATE TABLE public.wiki_edits (
    seq bigint NOT NULL,
    project_id uuid NOT NULL,
    file_path text NOT NULL,
    slug text NOT NULL,
    page_id bigint NOT NULL,
    title text NOT NULL,
    format text NOT NULL,
    content text NOT NULL,
    front_matter jsonb NOT NULL,
    removed boolean NOT NULL
);

-- CE uses the same Note global ID for issue and wiki notes.
CREATE TABLE public.wiki_notes (
    id bigint DEFAULT nextval('public.issue_notes_id_seq'::regclass) NOT NULL,
    project_id uuid NOT NULL,
    page_id bigint NOT NULL,
    discussion_id uuid NOT NULL,
    author text NOT NULL,
    body text NOT NULL,
    internal boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_by text,
    resolved_at timestamp with time zone,
    last_edited_by text
);

CREATE SEQUENCE public.wiki_page_ids;

CREATE TABLE public.wiki_page_subscriptions (
    project_id uuid NOT NULL,
    page_id bigint NOT NULL,
    username text NOT NULL
);

-- The same CE work item preference applies to a project or a group.
CREATE TABLE public.work_item_namespace_preferences (
    username text NOT NULL,
    project_id uuid,
    work_item_type_id bigint NOT NULL,
    display_settings jsonb,
    sort text,
    group_id bigint
);

CREATE TABLE public.work_item_parent_links (
    child_id bigint NOT NULL,
    parent_id bigint NOT NULL,
    linked_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.work_item_saved_view_subscriptions (
    username text NOT NULL,
    project_id uuid NOT NULL,
    saved_view_id bigint NOT NULL,
    subscribed_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);

CREATE TABLE public.work_item_saved_views (
    id bigint GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME public.work_item_saved_views_id_seq),
    project_id uuid NOT NULL,
    author text NOT NULL,
    last_updated_by text NOT NULL,
    name text NOT NULL,
    description text,
    filters jsonb NOT NULL,
    display_settings jsonb NOT NULL,
    sort text NOT NULL,
    is_private boolean DEFAULT true NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.work_item_user_preferences (
    username text NOT NULL,
    display_settings jsonb NOT NULL,
    mr_dashboard_role_based boolean DEFAULT false NOT NULL,
    mr_dashboard_show_drafts boolean DEFAULT true NOT NULL,
    wiki_use_auto_commit_message boolean DEFAULT false NOT NULL
);

ALTER TABLE ONLY public.user_preferences ALTER COLUMN id SET DEFAULT nextval('public.user_preferences_id_seq'::regclass);
