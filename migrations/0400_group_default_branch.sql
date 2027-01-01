ALTER TABLE namespaces ADD COLUMN default_branch_name text
    CHECK (char_length(default_branch_name) <= 255);
