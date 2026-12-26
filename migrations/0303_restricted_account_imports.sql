-- A restricted source account exists on the target only as an author. Imports never give it access.
ALTER TABLE gitlab_account_imports ADD COLUMN restricted boolean NOT NULL DEFAULT false;
