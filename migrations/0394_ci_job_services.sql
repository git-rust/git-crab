ALTER TABLE ci_jobs ADD COLUMN services jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(services) = 'array');
