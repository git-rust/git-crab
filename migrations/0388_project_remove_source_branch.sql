ALTER TABLE projects ADD COLUMN remove_source_branch_after_merge boolean NOT NULL DEFAULT false;
ALTER TABLE projects ALTER COLUMN remove_source_branch_after_merge SET DEFAULT true;
