CREATE TABLE group_group_links (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES namespaces(id) ON DELETE CASCADE,
    invited_id bigint NOT NULL REFERENCES namespaces(id) ON DELETE CASCADE,
    group_access integer NOT NULL CHECK (group_access IN (10,15,20,30,40,50)),
    expires_at date,
    CHECK (source_id <> invited_id),
    UNIQUE (source_id,invited_id)
);
CREATE INDEX group_group_links_invited ON group_group_links(invited_id,source_id);
CREATE INDEX group_group_links_expiry ON group_group_links(expires_at,id) WHERE expires_at IS NOT NULL;

-- Only direct members of the invited group receive a grant. Resolve it from
-- live memberships so a nested share cannot pass on somebody else's access.
CREATE VIEW forge_group_grants AS
SELECT n.id AS namespace_id,g.username AS actor,g.access_level,g.expires_at
FROM namespaces n JOIN group_members g ON g.namespace_id=ANY(n.traversal_ids)
WHERE n.kind='group' AND forge_membership_active(g.expires_at)
UNION ALL
SELECT n.id,g.username,least(l.group_access,g.access_level),least(l.expires_at,g.expires_at)
FROM namespaces n JOIN group_group_links l ON l.source_id=ANY(n.traversal_ids)
JOIN group_members g ON g.namespace_id=l.invited_id
WHERE n.kind='group' AND forge_membership_active(l.expires_at)
  AND forge_membership_active(g.expires_at) AND NOT forge_group_pending_deletion(l.invited_id);

CREATE OR REPLACE VIEW namespace_membership AS
SELECT n.id AS namespace_id,n.personal_owner AS actor,50 AS access_level
FROM namespaces n WHERE n.personal_owner IS NOT NULL
UNION ALL
SELECT namespace_id,actor,max(access_level) FROM forge_group_grants GROUP BY namespace_id,actor;

CREATE OR REPLACE FUNCTION forge_group_member_term(scope_id bigint, who text)
RETURNS TABLE (level integer, until_date date)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT access_level,expires_at FROM forge_group_grants
    WHERE namespace_id=scope_id AND actor=who
    ORDER BY access_level DESC,expires_at DESC NULLS FIRST LIMIT 1
$$;

-- An unrelated project invited to a group must not become readable through
-- a second invitation. Match the grants used by forge_project_member_expiry.
CREATE OR REPLACE VIEW project_grants AS
SELECT p.id,p.owner AS actor,50 AS direct_level,NULL::integer AS group_level
FROM projects p JOIN namespaces n ON n.id=p.namespace_id WHERE n.kind='user' AND p.ready
UNION ALL
SELECT p.id,m.username,forge_project_member_level(m.role),NULL
FROM projects p JOIN members m ON m.project_id=p.id
WHERE p.ready AND forge_membership_active(m.expires_at)
UNION ALL
SELECT p.id,a.actor,NULL,a.access_level FROM projects p
JOIN namespaces n ON n.id=p.namespace_id AND n.kind='group'
JOIN namespace_membership a ON a.namespace_id=n.id WHERE p.ready
UNION ALL
SELECT p.id,m.username,NULL,least(l.group_access,m.access_level)
FROM project_group_links l JOIN projects p ON p.id=l.project_id
JOIN namespaces n ON n.id=l.group_id JOIN group_members m ON m.namespace_id=ANY(n.traversal_ids)
WHERE p.ready AND forge_membership_active(l.expires_at)
  AND forge_membership_active(m.expires_at) AND NOT forge_group_pending_deletion(l.group_id);

CREATE FUNCTION forge_unshare_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM forge_prune_assignments(g.username)
    FROM group_members g WHERE g.namespace_id=OLD.invited_id;
    RETURN OLD;
END $$;
CREATE TRIGGER unshare_group AFTER DELETE ON group_group_links
    FOR EACH ROW EXECUTE FUNCTION forge_unshare_group();
