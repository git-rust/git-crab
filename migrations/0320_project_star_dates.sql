-- Original event times are unknown for preexisting stars.
ALTER TABLE project_stars ADD COLUMN starred_since timestamptz;
ALTER TABLE project_stars ALTER COLUMN starred_since SET DEFAULT now();
