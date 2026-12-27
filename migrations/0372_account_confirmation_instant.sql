-- The administrator confirms this account at provisioning. An address may have
-- been verified at another time. Leave earlier and imported accounts unknown.
ALTER TABLE accounts ADD COLUMN account_confirmed_at timestamptz;
