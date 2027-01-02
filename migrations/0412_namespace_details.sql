-- GitLab FOSS CE 19.6.2, db/structure.sql lines 25959–25970, 42622–42623, 51051–51055, 63971–63972.
-- https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L25959-25970
CREATE TABLE public.namespace_details (
    namespace_id bigint NOT NULL,
    created_at timestamp with time zone,
    updated_at timestamp with time zone,
    cached_markdown_version integer,
    description text,
    description_html text,
    creator_id bigint,
    state_metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    deletion_scheduled_at timestamp with time zone,
    CONSTRAINT check_namespace_details_state_metadata_is_hash CHECK ((jsonb_typeof(state_metadata) = 'object'::text))
);

ALTER TABLE ONLY public.namespace_details
    ADD CONSTRAINT namespace_details_pkey PRIMARY KEY (namespace_id);

CREATE INDEX index_namespace_details_on_creator_id ON public.namespace_details USING btree (creator_id);

CREATE INDEX index_namespace_details_on_deletion_scheduled_at ON public.namespace_details USING btree (deletion_scheduled_at) WHERE (deletion_scheduled_at IS NOT NULL);

CREATE INDEX index_namespace_details_on_id_and_deletion_scheduled_at ON public.namespace_details USING btree (namespace_id, deletion_scheduled_at) WHERE (deletion_scheduled_at IS NOT NULL);

ALTER TABLE ONLY public.namespace_details
    ADD CONSTRAINT fk_rails_cc11a451f8 FOREIGN KEY (namespace_id) REFERENCES public.namespaces(id) ON DELETE CASCADE;

INSERT INTO public.namespace_details (namespace_id, created_at, updated_at, description, deletion_scheduled_at)
SELECT id, created_at, updated_at, description, deletion_marked_at FROM public.namespaces;

CREATE FUNCTION public.forge_sync_namespace_details() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    text_changed boolean;
    schedule_changed boolean;
BEGIN
    IF TG_OP='INSERT' THEN
        INSERT INTO public.namespace_details (namespace_id, created_at, updated_at, description, deletion_scheduled_at)
        VALUES (NEW.id, NEW.created_at, NEW.updated_at, NEW.description, NEW.deletion_marked_at);
        RETURN NULL;
    END IF;

    text_changed := OLD.description IS DISTINCT FROM NEW.description;
    schedule_changed := OLD.deletion_marked_at IS DISTINCT FROM NEW.deletion_marked_at;
    IF text_changed OR schedule_changed THEN
        -- A CE edit may already have supplied the new text and its rendered HTML.
        UPDATE public.namespace_details SET
            updated_at = CASE WHEN (text_changed AND description IS DISTINCT FROM NEW.description)
                                OR (schedule_changed AND deletion_scheduled_at IS DISTINCT FROM NEW.deletion_marked_at)
                              THEN NEW.updated_at ELSE updated_at END,
            description = CASE WHEN text_changed THEN NEW.description ELSE description END,
            description_html = CASE WHEN text_changed AND description IS DISTINCT FROM NEW.description
                                    THEN NULL ELSE description_html END,
            cached_markdown_version = CASE WHEN text_changed AND description IS DISTINCT FROM NEW.description
                                           THEN NULL ELSE cached_markdown_version END,
            deletion_scheduled_at = CASE WHEN schedule_changed THEN NEW.deletion_marked_at ELSE deletion_scheduled_at END
        WHERE namespace_id=NEW.id;
        IF NOT FOUND THEN
            RAISE foreign_key_violation USING MESSAGE='Missing details for namespace';
        END IF;
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER sync_namespace_details
AFTER INSERT OR UPDATE OF description, deletion_marked_at
ON public.namespaces FOR EACH ROW EXECUTE FUNCTION public.forge_sync_namespace_details();
