-- Topic names remain on projects. Allocate a permanent numeric REST identifier
-- independently of project order, visibility and the lifetime of an assignment.
CREATE TABLE project_topic_ids (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE
);

INSERT INTO project_topic_ids(name)
SELECT DISTINCT unnest(topics) AS name FROM projects ORDER BY name;

CREATE FUNCTION register_project_topic_ids() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO project_topic_ids(name)
    SELECT DISTINCT t.name FROM unnest(NEW.topics) AS t(name)
    ORDER BY t.name ON CONFLICT (name) DO NOTHING;
    RETURN NEW;
END
$$;

CREATE TRIGGER project_topic_ids_after_save AFTER INSERT OR UPDATE OF topics ON projects
    FOR EACH ROW WHEN (cardinality(NEW.topics)>0) EXECUTE FUNCTION register_project_topic_ids();
