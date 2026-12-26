ALTER TABLE projects ADD COLUMN feature_flags_minimum_role text NOT NULL DEFAULT 'developer'
    CHECK (feature_flags_minimum_role IN ('developer','maintainer','owner','no_one_allowed'));
