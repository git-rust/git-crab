-- A user's last active day is independent of interactive sign-in timestamps.
-- No historical activity can be inferred for older or imported accounts.
ALTER TABLE accounts ADD COLUMN last_activity_on date;
