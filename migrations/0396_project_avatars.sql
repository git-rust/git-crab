CREATE TABLE project_avatars (
    project_id uuid PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    content_type text NOT NULL CHECK (content_type IN (
        'image/png', 'image/jpeg', 'image/gif', 'image/bmp',
        'image/tiff', 'image/vnd.microsoft.icon', 'image/webp'
    )),
    content bytea NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 204800)
);
