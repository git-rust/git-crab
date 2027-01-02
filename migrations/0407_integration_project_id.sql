LOCK TABLE public.projects IN ACCESS EXCLUSIVE MODE;

CREATE FUNCTION public.forge_migrate_project_id(storage uuid) RETURNS bigint
    LANGUAGE plpgsql STABLE STRICT AS $$
DECLARE
    project_number bigint;
BEGIN
    SELECT id INTO STRICT project_number FROM public.projects WHERE storage_id = storage;
    RETURN project_number;
END $$;

ALTER TABLE public.integrations
    DROP CONSTRAINT integrations_project_id_fkey,
    ALTER COLUMN project_id TYPE bigint USING public.forge_migrate_project_id(project_id),
    ADD CONSTRAINT integrations_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

DROP FUNCTION public.forge_migrate_project_id(uuid);

CREATE OR REPLACE FUNCTION public.integration_sources(target uuid, owner_group bigint) RETURNS SETOF public.integrations
    LANGUAGE sql STABLE
    AS $$
    WITH ancestors AS (
        SELECT n.traversal_ids AS ids, p.api_id AS project_key
        FROM namespaces n LEFT JOIN public.forge_projects p ON p.id=target
        WHERE n.id=coalesce(owner_group,p.namespace_id)
    ), candidates AS (
        SELECT i AS setting, coalesce(array_position(a.ids,i.group_id), 21) AS depth
        FROM ancestors a JOIN integrations i
          ON i.project_id=a.project_key OR i.group_id=ANY(a.ids)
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

CREATE OR REPLACE FUNCTION public.clear_integration_deliveries() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    -- Invalidate inherited deliveries when a project or a subgroup overrides
    -- the destination, even if it later restores inheritance before a retry.
    DELETE FROM integration_deliveries d USING integrations src
    WHERE src.id=d.integration_id AND src.slug=NEW.slug AND (
        src.id=NEW.id OR
        d.project_id=(SELECT storage_id FROM public.projects WHERE id=NEW.project_id) OR (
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

CREATE OR REPLACE FUNCTION public.invalidate_integration_hook_logs() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM integration_hook_logs h USING integrations source
    WHERE source.id=h.integration_id AND source.slug=NEW.slug AND (
        source.id=NEW.id OR
        h.project_id=(SELECT storage_id FROM public.projects WHERE id=NEW.project_id) OR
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

CREATE OR REPLACE FUNCTION public.invalidate_mattermost_command_accounts() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    DELETE FROM mattermost_command_accounts c
    WHERE c.integration_id=NEW.id
       OR c.project_id=(SELECT storage_id FROM public.projects WHERE id=NEW.project_id)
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
