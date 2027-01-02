-- Keep each storage UUID bound to the same project throughout the four rewrites.
LOCK TABLE public.projects IN SHARE MODE;

CREATE FUNCTION public.forge_migrate_project_id(storage uuid) RETURNS bigint
    LANGUAGE plpgsql STABLE STRICT AS $$
DECLARE
    project_number bigint;
BEGIN
    SELECT id INTO STRICT project_number FROM public.projects WHERE storage_id = storage;
    RETURN project_number;
END $$;

ALTER TABLE public.badges
    DROP CONSTRAINT badges_project_id_fkey,
    ALTER COLUMN project_id TYPE bigint USING public.forge_migrate_project_id(project_id),
    ADD CONSTRAINT badges_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE public.deploy_tokens
    DROP CONSTRAINT deploy_tokens_project_id_fkey,
    ALTER COLUMN project_id TYPE bigint USING public.forge_migrate_project_id(project_id),
    ADD CONSTRAINT deploy_tokens_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE public.pages_deployments
    DROP CONSTRAINT pages_deployments_project_id_fkey,
    ALTER COLUMN project_id TYPE bigint USING public.forge_migrate_project_id(project_id),
    ADD CONSTRAINT pages_deployments_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE public.snippets
    DROP CONSTRAINT snippets_project_id_fkey,
    ALTER COLUMN project_id TYPE bigint USING public.forge_migrate_project_id(project_id),
    ADD CONSTRAINT snippets_project_id_fkey
        FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

DROP FUNCTION public.forge_migrate_project_id(uuid);
