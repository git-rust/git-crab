ALTER TABLE projects
    ADD COLUMN skip_branch_pipelines_for_mrs boolean NOT NULL DEFAULT false,
    ADD COLUMN group_runners_enabled boolean NOT NULL DEFAULT true;
