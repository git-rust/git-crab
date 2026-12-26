ALTER TABLE ci_pipelines ADD COLUMN name text CHECK (char_length(name) BETWEEN 1 AND 255);
