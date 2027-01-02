LOCK TABLE public.projects IN ACCESS EXCLUSIVE MODE;

-- Keep the UUID available to project_grants until its join has been replaced.
ALTER TABLE public.project_group_links RENAME COLUMN project_id TO project_storage_id;
ALTER TABLE public.project_group_links ADD COLUMN project_id bigint;

UPDATE public.project_group_links l
SET project_id = p.id
FROM public.projects p
WHERE p.storage_id = l.project_storage_id;

CREATE OR REPLACE VIEW public.project_grants AS
    SELECT p.storage_id AS id, p.owner AS actor, 50 AS direct_level, NULL::integer AS group_level
    FROM public.projects p JOIN public.namespaces n ON n.id = p.namespace_id
    WHERE n.kind = 'user' AND p.ready
UNION ALL
    SELECT p.storage_id, m.username, public.forge_project_member_level(m.role), NULL::integer
    FROM public.projects p JOIN public.members m ON m.project_id = p.storage_id
    WHERE p.ready AND public.forge_membership_active(m.expires_at)
UNION ALL
    SELECT p.storage_id, a.actor, NULL::integer, a.access_level
    FROM public.projects p JOIN public.namespaces n ON n.id = p.namespace_id
    JOIN public.namespace_membership a ON a.namespace_id = n.id
    WHERE n.kind = 'group' AND p.ready
UNION ALL
    SELECT p.storage_id, m.username, NULL::integer, least(l.group_access, m.access_level)
    FROM public.project_group_links l JOIN public.projects p ON p.id = l.project_id
    JOIN public.namespaces n ON n.id = l.group_id
    JOIN public.group_members m ON m.namespace_id = ANY(n.traversal_ids)
    WHERE p.ready AND public.forge_membership_active(l.expires_at)
      AND public.forge_membership_active(m.expires_at)
      AND NOT public.forge_group_pending_deletion(l.group_id);

ALTER TABLE public.project_group_links
    ALTER COLUMN project_id SET NOT NULL,
    DROP COLUMN project_storage_id,
    ADD CONSTRAINT project_group_links_project_id_group_id_key UNIQUE (project_id, group_id),
    ADD CONSTRAINT project_group_links_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

CREATE INDEX project_group_links_group ON public.project_group_links (group_id, project_id);

CREATE OR REPLACE FUNCTION public.forge_project_member_expiry(pid uuid, who text, inherited boolean) RETURNS date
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
        FROM project_group_links l JOIN public.projects p ON p.id=l.project_id
        JOIN namespaces n ON n.id=l.group_id
        JOIN group_members m ON m.namespace_id=ANY(n.traversal_ids)
        WHERE inherited AND p.storage_id=pid AND m.username=who
          AND forge_membership_active(m.expires_at) AND forge_membership_active(l.expires_at)
          AND NOT forge_group_pending_deletion(l.group_id)
    )
    SELECT until_date FROM terms ORDER BY level DESC,until_date DESC NULLS FIRST LIMIT 1
$$;

CREATE OR REPLACE FUNCTION public.forge_unshare_project() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    pid uuid;
BEGIN
    SELECT storage_id INTO pid FROM public.projects WHERE id=OLD.project_id;
    IF NOT FOUND THEN
        -- Project deletion cascades through issues and reviews to their assignments.
        RETURN OLD;
    END IF;
    PERFORM forge_prune_assignments(a.actor)
    FROM (
        SELECT coalesce(member_name,owner_name) AS actor FROM issue_assignees WHERE project_id=pid
        UNION
        SELECT coalesce(member_name,owner_name) FROM review_assignees WHERE project_id=pid
        UNION
        SELECT username FROM review_reviewers WHERE project_id=pid
    ) a;
    RETURN OLD;
END $$;
