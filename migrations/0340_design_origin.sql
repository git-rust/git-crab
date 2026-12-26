-- Existing designs and rows restored from CE archives are imported. Native
-- uploads set the flag explicitly when they first introduce a filename.
ALTER TABLE issue_designs ADD COLUMN imported boolean NOT NULL DEFAULT true;
