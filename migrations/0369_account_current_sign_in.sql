-- Existing sessions cannot reconstruct the time of a past sign-in.
ALTER TABLE accounts ADD COLUMN current_sign_in_at timestamptz;
