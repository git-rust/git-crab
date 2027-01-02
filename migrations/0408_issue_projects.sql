LOCK TABLE public.projects, public.issues IN ACCESS EXCLUSIVE MODE;
ALTER TABLE public.projects
    ADD CONSTRAINT projects_id_storage_id_key UNIQUE (id, storage_id);
ALTER TABLE public.issues RENAME COLUMN project_id TO project_storage_id;
ALTER TABLE public.issues RENAME CONSTRAINT issues_project_id_fkey TO issues_project_storage_id_fkey;
ALTER TABLE public.issues RENAME CONSTRAINT issues_project_id_iid_key TO issues_project_storage_id_iid_key;
ALTER TABLE public.issues ADD COLUMN project_id bigint;

-- Avoid recording the backfill as project activity.
DROP TRIGGER project_issue_activity ON public.issues;
UPDATE public.issues i SET project_id=p.id
FROM public.projects p WHERE p.storage_id=i.project_storage_id;
ALTER TABLE public.issues
    ALTER COLUMN project_id SET NOT NULL,
    ADD CONSTRAINT issues_project_id_iid_key UNIQUE (project_id, iid),
    ADD CONSTRAINT issues_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE,
    ADD CONSTRAINT issues_project_pair_fkey FOREIGN KEY (project_id, project_storage_id)
        REFERENCES public.projects(id, storage_id) ON DELETE CASCADE;

CREATE VIEW public.forge_issues WITH (security_invoker = true) AS
SELECT id,project_storage_id AS project_id,iid,title,description,author,created_at,updated_at,closed_at,
       closed_by,state_version,milestone_id,is_closed,due_date,last_state_change,confidential,issue_type,
       time_estimate,discussion_locked,description_is_null,start_date,author_id
FROM public.issues;

CREATE FUNCTION public.issue_project_pair() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.project_storage_id IS NULL AND NEW.project_id IS NULL)
        OR (TG_OP='UPDATE' AND (NEW.project_storage_id IS NULL OR NEW.project_id IS NULL)) THEN
        RAISE not_null_violation USING MESSAGE='An issue requires a project';
    END IF;
    IF NEW.project_storage_id IS NULL THEN
        SELECT storage_id INTO NEW.project_storage_id FROM public.projects WHERE id=NEW.project_id;
    ELSE
        SELECT id INTO NEW.project_id FROM public.projects
        WHERE storage_id=NEW.project_storage_id AND (NEW.project_id IS NULL OR id=NEW.project_id);
    END IF;
    IF NOT FOUND THEN
        RAISE foreign_key_violation USING MESSAGE='Invalid issue project identifiers';
    END IF;
    RETURN NEW;
END $$;

-- Runs before check_issue_milestone_scope.
CREATE TRIGGER assign_issue_project BEFORE INSERT OR UPDATE OF project_id,project_storage_id ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.issue_project_pair();

CREATE OR REPLACE FUNCTION public.forge_check_planning_milestone() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE project_uuid uuid;
BEGIN
    IF NEW.milestone_id IS NULL THEN RETURN NEW; END IF;
    IF TG_RELID='public.issues'::regclass THEN
        project_uuid:=NEW.project_storage_id;
    ELSE
        project_uuid:=NEW.project_id;
    END IF;
    IF NOT EXISTS (SELECT FROM project_milestones m WHERE m.id=NEW.milestone_id
                     AND forge_planning_scope(project_uuid,m.project_id,m.group_id)) THEN
        RAISE foreign_key_violation USING MESSAGE='Milestone is outside the planning scope';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION public.forge_record_project_activity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE project_uuid uuid;
BEGIN
    IF TG_RELID='public.issues'::regclass THEN
        project_uuid:=NEW.project_storage_id;
    ELSE
        project_uuid:=NEW.project_id;
    END IF;
    UPDATE public.forge_projects SET last_activity_at=greatest(last_activity_at,statement_timestamp()) WHERE id=project_uuid;
    RETURN NULL;
END $$;
CREATE TRIGGER project_issue_activity AFTER INSERT OR UPDATE ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.forge_record_project_activity();
CREATE OR REPLACE FUNCTION public.forge_project_open_issues_count(pid uuid, viewer text)
 RETURNS bigint
 LANGUAGE sql
 STABLE
AS $function$
    SELECT CASE WHEN forge_issues_available(pid,viewer) THEN
        (SELECT count(*) FROM public.forge_issues WHERE project_id=pid AND NOT is_closed AND NOT confidential)
    END
$function$
;
CREATE OR REPLACE FUNCTION public.forge_thread_subscribed(viewer text, pid uuid, issue bigint, review bigint)
 RETURNS boolean
 LANGUAGE sql
 STABLE
AS $function$
    SELECT coalesce(
        (SELECT subscribed FROM thread_subscriptions WHERE username=viewer AND project_id=pid
           AND issue_iid IS NOT DISTINCT FROM issue AND review_iid IS NOT DISTINCT FROM review),
        EXISTS(SELECT FROM personal_todos t LEFT JOIN issue_notes n ON n.id=t.issue_note_id
          WHERE t.username=viewer AND t.project_id=pid AND (t.issue_iid=issue OR t.review_iid=review)
            AND t.action IN ('mentioned','directly_addressed')
            AND (n.internal IS NOT TRUE OR forge_can_read_internal_issue_notes(viewer,pid)))
        OR EXISTS(SELECT FROM public.forge_issues i WHERE i.project_id=pid AND i.iid=issue AND (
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
$function$
;
CREATE OR REPLACE FUNCTION public.invalidate_issue_hook_logs()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
    IF TG_OP='UPDATE' AND NEW.confidential=OLD.confidential THEN
        RETURN NULL;
    END IF;
    DELETE FROM integration_hook_logs WHERE project_id=OLD.project_storage_id AND (
        (event_type IN ('issue','confidential_issue') AND payload#>>'{object_attributes,id}'=OLD.id::text)
        OR (event_type='note' AND payload#>>'{issue,id}'=OLD.id::text));
    RETURN NULL;
END;
$function$
;
CREATE OR REPLACE FUNCTION public.revoke_public_issue_deliveries()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
    DELETE FROM integration_deliveries
    WHERE project_id=NEW.project_storage_id AND event_type IN ('issue','note')
        AND ((payload->>'target'='issue' AND payload->>'iid'=NEW.iid::text)
          OR (event_type='note' AND payload#>>'{issue,iid}'=NEW.iid::text)
          OR (event_type='issue' AND payload#>>'{object_attributes,iid}'=NEW.iid::text));
    RETURN NEW;
END;
$function$
;
