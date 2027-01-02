ALTER TABLE public.namespaces
    DROP CONSTRAINT namespaces_kind_check,
    DROP CONSTRAINT namespaces_path_check,
    DROP CONSTRAINT namespaces_traversal_ids_check,
    ADD CONSTRAINT namespaces_kind_check CHECK (kind IN ('user', 'group', 'project')),
    ADD CONSTRAINT namespaces_path_check CHECK (
        (kind = 'user' AND path ~ '^[a-z][a-z0-9_-]{0,63}$')
        OR (kind = 'group' AND path ~ '^[a-z0-9_][a-z0-9_.-]{0,63}$'
            AND path !~ '(\.|\.git|\.atom)$' AND (parent_id IS NOT NULL OR path !~ '^[0-9]+$'))
        OR (kind = 'project' AND parent_id IS NOT NULL)
    ),
    ADD CONSTRAINT namespaces_traversal_ids_check CHECK (
        cardinality(traversal_ids) BETWEEN 1 AND CASE WHEN kind='project' THEN 21 ELSE 20 END
    );

-- The project already owns its route. Only users and groups carry settings.
CREATE OR REPLACE TRIGGER namespace_path BEFORE INSERT ON public.namespaces
FOR EACH ROW WHEN (NEW.kind <> 'project') EXECUTE FUNCTION public.forge_namespace_path();
CREATE OR REPLACE TRIGGER namespace_route AFTER INSERT ON public.namespaces
FOR EACH ROW WHEN (NEW.kind <> 'project') EXECUTE FUNCTION public.forge_reserve_route();
CREATE OR REPLACE TRIGGER sync_namespace_settings
AFTER INSERT OR UPDATE OF archived, default_branch_name, allow_mfa_for_subgroups, setup_for_company, jobs_to_be_done
ON public.namespaces FOR EACH ROW WHEN (NEW.kind <> 'project')
EXECUTE FUNCTION public.forge_sync_namespace_settings();

ALTER TABLE public.projects ADD COLUMN project_namespace_id bigint;

CREATE FUNCTION public.forge_reserve_project_namespace() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.project_namespace_id IS NOT NULL THEN
        RAISE check_violation USING MESSAGE='Project namespace is allocated by the project';
    END IF;
    NEW.project_namespace_id := nextval('public.namespaces_id_seq');
    RETURN NEW;
END $$;

CREATE TRIGGER reserve_project_namespace BEFORE INSERT ON public.projects
FOR EACH ROW EXECUTE FUNCTION public.forge_reserve_project_namespace();

CREATE FUNCTION public.forge_sync_project_namespace() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ancestry bigint[];
    title text := coalesce(NEW.name, NEW.path);
    summary text := CASE WHEN NOT NEW.description_is_null THEN NEW.description END;
BEGIN
    SELECT traversal_ids || NEW.project_namespace_id INTO ancestry
    FROM public.namespaces
    WHERE id=NEW.namespace_id AND full_path=NEW.owner AND kind IN ('user','group');
    IF NOT FOUND THEN
        RAISE check_violation USING MESSAGE='A project requires a user or group namespace';
    END IF;
    IF TG_OP='INSERT' OR OLD.project_namespace_id IS NULL THEN
        INSERT INTO public.namespaces (id,kind,parent_id,path,name,full_path,traversal_ids,
                                       visibility,description,created_at,updated_at)
        OVERRIDING SYSTEM VALUE
        VALUES (NEW.project_namespace_id,'project',NEW.namespace_id,NEW.path,title,
                NEW.owner||'/'||NEW.path,ancestry,NEW.visibility,summary,NEW.created_at,NEW.updated_at);
    ELSE
        IF NEW.project_namespace_id IS DISTINCT FROM OLD.project_namespace_id THEN
            RAISE check_violation USING MESSAGE='Project namespace cannot be reassigned';
        END IF;
        UPDATE public.namespaces SET parent_id=NEW.namespace_id, path=NEW.path, name=title,
            full_path=NEW.owner||'/'||NEW.path, traversal_ids=ancestry,
            visibility=NEW.visibility, description=summary
        WHERE id=NEW.project_namespace_id AND kind='project';
        IF NOT FOUND THEN
            RAISE foreign_key_violation USING MESSAGE='Missing project namespace';
        END IF;
    END IF;
    RETURN NULL;
END $$;

-- Run after ON CONFLICT has selected a winner and before the immediate RI_ConstraintTrigger check.
CREATE TRIGGER "Maintain_project_namespace" AFTER INSERT OR UPDATE OF
    project_namespace_id, namespace_id, owner, path, name, visibility, description, description_is_null
ON public.projects FOR EACH ROW EXECUTE FUNCTION public.forge_sync_project_namespace();

ALTER TABLE public.projects DISABLE TRIGGER project_updated_at;
UPDATE public.projects SET project_namespace_id=nextval('public.namespaces_id_seq');
ALTER TABLE public.projects ENABLE TRIGGER project_updated_at;

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT check_fa75869cb1 CHECK (project_namespace_id IS NOT NULL),
    ADD CONSTRAINT fk_6ca23af0a3 FOREIGN KEY (project_namespace_id) REFERENCES public.namespaces(id) ON DELETE CASCADE;
CREATE UNIQUE INDEX index_projects_on_project_namespace_id ON public.projects USING btree (project_namespace_id);

CREATE FUNCTION public.delete_associated_project_namespace() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM public.namespaces WHERE id=OLD.project_namespace_id AND kind='project';
    RETURN NULL;
END $$;

CREATE TRIGGER trigger_delete_project_namespace_on_project_delete AFTER DELETE ON public.projects
FOR EACH ROW WHEN (OLD.project_namespace_id IS NOT NULL)
EXECUTE FUNCTION public.delete_associated_project_namespace();
