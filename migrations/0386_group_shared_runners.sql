ALTER TABLE namespaces
    ADD COLUMN shared_runners_enabled boolean NOT NULL DEFAULT true,
    ADD COLUMN allow_descendants_override_disabled_shared_runners boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT namespaces_shared_runners_policy
        CHECK (NOT (shared_runners_enabled AND allow_descendants_override_disabled_shared_runners));
