-- For existing accounts the only known starting point is their creation time.
ALTER TABLE accounts ADD COLUMN updated_at timestamptz;
UPDATE accounts SET updated_at=created_at;
ALTER TABLE accounts ALTER COLUMN updated_at SET NOT NULL,
    ALTER COLUMN updated_at SET DEFAULT statement_timestamp();

CREATE FUNCTION forge_touch_account() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER account_updated_at BEFORE UPDATE ON accounts
    FOR EACH ROW WHEN (OLD.updated_at = NEW.updated_at AND OLD.* IS DISTINCT FROM NEW.*)
    EXECUTE FUNCTION forge_touch_account();
