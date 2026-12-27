-- Record imported Guest grants at their source level, including after local revocation.
ALTER TABLE gitlab_member_imports
    DROP CONSTRAINT gitlab_member_imports_access_level_check,
    ADD CONSTRAINT gitlab_member_imports_access_level_check
        CHECK (access_level IN (10,20,30,40,50));
