-- Old memberships and imported grants have no reliable local grantor.
ALTER TABLE members ADD COLUMN created_by_id bigint REFERENCES accounts(api_id) ON DELETE SET NULL;
CREATE INDEX members_created_by_id ON members(created_by_id) WHERE created_by_id IS NOT NULL;
