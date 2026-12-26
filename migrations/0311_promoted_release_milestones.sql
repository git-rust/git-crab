-- Promoting a milestone preserves the ID used by existing releases. Apply
-- the same planning scope check as issue and merge request assignments.
ALTER TABLE release_milestones
    DROP CONSTRAINT release_milestones_project_id_milestone_id_fkey,
    ADD FOREIGN KEY (milestone_id) REFERENCES project_milestones(id) ON DELETE CASCADE;

CREATE TRIGGER check_release_milestone_scope
    BEFORE INSERT OR UPDATE OF milestone_id,project_id ON release_milestones
    FOR EACH ROW EXECUTE FUNCTION forge_check_planning_milestone();
