-- Previous sign-ins before this migration cannot be reconstructed. A new
-- local account can use Devise's first-login rule only without an import.
ALTER TABLE accounts
    ADD COLUMN last_sign_in_at timestamptz,
    ADD COLUMN sign_ins_tracked_from_creation boolean NOT NULL DEFAULT false;
ALTER TABLE accounts ALTER COLUMN sign_ins_tracked_from_creation SET DEFAULT true;
