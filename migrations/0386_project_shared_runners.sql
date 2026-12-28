ALTER TABLE projects
    ADD COLUMN shared_runners_enabled boolean NOT NULL DEFAULT true;

-- CE applies inherited runner changes in bulk without touching project edit times.
CREATE OR REPLACE FUNCTION forge_project_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.shared_runners_enabled IS DISTINCT FROM NEW.shared_runners_enabled
        AND current_setting('forge.inherit_shared_runners', true) = 'on' THEN
        RETURN NEW;
    END IF;
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END $$;

SET LOCAL forge.inherit_shared_runners = 'on';
UPDATE projects p
SET shared_runners_enabled = false
FROM namespaces n
WHERE n.id = p.namespace_id AND n.kind = 'group' AND NOT n.shared_runners_enabled;
