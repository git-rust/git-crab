-- The checkpoint and table guards travel with a frozen instance's pg_dump.
-- The service never takes a row lock here. Only the offline command writes it.
CREATE TABLE forge_cutover (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    checkpoint uuid NOT NULL UNIQUE,
    origin text NOT NULL,
    watermarks jsonb NOT NULL,
    frozen_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION forge_cutover_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'cutover is frozen' USING ERRCODE='25006';
END;
$$;
