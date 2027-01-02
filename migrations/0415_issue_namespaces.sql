-- GitLab FOSS CE 19.6.2, db/structure.sql:24231,24236,50449,61361–61362.
LOCK TABLE public.projects, public.issues IN ACCESS EXCLUSIVE MODE;
ALTER TABLE public.issues ADD COLUMN namespace_id bigint;

-- Backfilling the project namespace is not user activity.
ALTER TABLE public.issues DISABLE TRIGGER project_issue_activity;
UPDATE public.issues i SET namespace_id=p.project_namespace_id
FROM public.projects p WHERE p.id=i.project_id AND p.storage_id=i.project_storage_id;
ALTER TABLE public.issues ENABLE TRIGGER project_issue_activity;

ALTER TABLE ONLY public.issues
    ADD CONSTRAINT check_c33362cd43 CHECK (namespace_id IS NOT NULL),
    ADD CONSTRAINT fk_c78fbacd64 FOREIGN KEY (namespace_id) REFERENCES public.namespaces(id) ON DELETE CASCADE;
CREATE UNIQUE INDEX index_issues_on_namespace_id_iid_unique ON public.issues USING btree (namespace_id, iid);

CREATE OR REPLACE FUNCTION public.issue_project_pair() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE project_namespace bigint;
BEGIN
    IF TG_ARGV[0]='mismatch' THEN
        RAISE foreign_key_violation USING MESSAGE='Conflicting issue project and namespace';
    END IF;
    IF (NEW.project_storage_id IS NULL AND NEW.project_id IS NULL)
        OR (TG_OP='UPDATE' AND (NEW.project_storage_id IS NULL OR NEW.project_id IS NULL)) THEN
        RAISE not_null_violation USING MESSAGE='An issue requires a project';
    END IF;
    IF NEW.project_storage_id IS NULL THEN
        SELECT storage_id,project_namespace_id INTO NEW.project_storage_id,project_namespace
        FROM public.projects WHERE id=NEW.project_id;
    ELSE
        SELECT id,project_namespace_id INTO NEW.project_id,project_namespace FROM public.projects
        WHERE storage_id=NEW.project_storage_id AND (NEW.project_id IS NULL OR id=NEW.project_id);
    END IF;
    IF NOT FOUND THEN
        RAISE foreign_key_violation USING MESSAGE='Invalid issue project identifiers';
    END IF;
    IF (TG_OP='INSERT' AND NEW.namespace_id IS NULL)
        OR (TG_OP='UPDATE' AND NEW.namespace_id=OLD.namespace_id AND NEW.project_id<>OLD.project_id) THEN
        NEW.namespace_id:=project_namespace;
    ELSIF NEW.namespace_id<>project_namespace THEN
        RAISE foreign_key_violation USING MESSAGE='Conflicting issue project and namespace';
    END IF;
    RETURN NEW;
END $$;

-- Distinguish an explicitly repeated old namespace from an omitted one on a project change.
CREATE TRIGGER assign_issue_namespace_guard BEFORE UPDATE OF namespace_id ON public.issues
    FOR EACH ROW WHEN (NEW.namespace_id=OLD.namespace_id AND NEW.project_id<>OLD.project_id)
    EXECUTE FUNCTION public.issue_project_pair('mismatch');
CREATE OR REPLACE TRIGGER assign_issue_project
    BEFORE INSERT OR UPDATE OF project_id,project_storage_id,namespace_id ON public.issues
    FOR EACH ROW EXECUTE FUNCTION public.issue_project_pair();
