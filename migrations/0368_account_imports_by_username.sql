-- Current-user lookups check mappings across all source instances.
-- The existing unique index leads with source_instance.
CREATE INDEX gitlab_account_imports_by_username ON gitlab_account_imports(username);
