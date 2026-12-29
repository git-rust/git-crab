\if :fresh
BEGIN ISOLATION LEVEL REPEATABLE READ;
\else
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
\endif
SET LOCAL TIME ZONE 'UTC';
SET LOCAL e8.snapshot = :'snapshot';
SET LOCAL e8.fresh = :'fresh';
DO $$
DECLARE
    snapshot jsonb := current_setting('e8.snapshot')::jsonb;
    fresh boolean := current_setting('e8.fresh')::boolean;
    u record;
    m record;
    account users%ROWTYPE;
    grant_id bigint;
BEGIN
    IF (SELECT default_syntax_highlighting_theme=1 AND shared_runners_enabled FROM application_settings) IS NOT TRUE
       OR NOT EXISTS (SELECT FROM namespaces n WHERE n.id=(snapshot#>>'{group,target}')::bigint
           AND n.type='Group' AND n.parent_id IS NULL AND n.state=2 AND n.path=snapshot#>>'{group,target_path}'
           AND n.shared_runners_enabled AND NOT n.allow_descendants_override_disabled_shared_runners)
       OR (SELECT count(*) FROM jsonb_to_recordset(snapshot->'projects') r(pid bigint,own bigint,parent bigint,name text)
            JOIN projects p ON p.id=r.pid AND p.namespace_id=r.parent AND p.project_namespace_id=r.own
                AND p.path=r.name AND p.shared_runners_enabled
            JOIN namespaces child ON child.id=r.own AND child.parent_id=r.parent AND child.type='Project'
                AND child.path=r.name)<>4
    THEN RAISE EXCEPTION 'Missing CE project parent or incompatible runner or syntax defaults'; END IF;

    FOR u IN SELECT * FROM jsonb_to_recordset(snapshot->'users') x(
        username text,uid bigint,parent bigint,current_sign_in_at timestamp,last_sign_in_at timestamp,
        account_confirmed_at timestamp,color_scheme_id bigint,last_activity_on date)
    LOOP
        SELECT t.* INTO STRICT account FROM users t JOIN namespaces n ON n.owner_id=t.id AND n.id=u.parent
            AND n.type='User' AND n.parent_id IS NULL AND n.path=u.username
            AND n.shared_runners_enabled AND NOT n.allow_descendants_override_disabled_shared_runners
        WHERE t.id=u.uid AND t.username=u.username AND NOT t.admin AND t.state='active' AND t.sign_in_count=0;
        IF u.account_confirmed_at IS NOT NULL AND account.confirmed_at IS NULL THEN
            RAISE EXCEPTION 'CE account lacks confirmation';
        END IF;
        IF fresh THEN
            IF account.current_sign_in_at IS NOT NULL OR account.last_sign_in_at IS NOT NULL
               OR account.color_scheme_id<>1 OR account.last_activity_on IS NOT NULL AND account.last_activity_on<>current_date
            THEN RAISE EXCEPTION 'Existing CE profile history'; END IF;
            -- CLI accounts may have no source confirmation event. Keep CE provisioning separate.
            UPDATE users SET current_sign_in_at=u.current_sign_in_at,last_sign_in_at=u.last_sign_in_at,
                confirmed_at=coalesce(u.account_confirmed_at,confirmed_at),color_scheme_id=u.color_scheme_id,
                last_activity_on=u.last_activity_on WHERE id=u.uid;
        END IF;
        IF NOT EXISTS (SELECT FROM users WHERE id=u.uid AND sign_in_count=0 AND
            (current_sign_in_at,last_sign_in_at,confirmed_at,color_scheme_id,last_activity_on)
            IS NOT DISTINCT FROM (u.current_sign_in_at,u.last_sign_in_at,coalesce(u.account_confirmed_at,account.confirmed_at),
                                  u.color_scheme_id,u.last_activity_on))
        THEN RAISE EXCEPTION 'Changed CE profile history'; END IF;
    END LOOP;

    FOR m IN SELECT * FROM jsonb_to_recordset(snapshot->'members') x(
        pid bigint,own bigint,uid bigint,grantor bigint,level int,created_at timestamp)
    LOOP
        SELECT id INTO STRICT grant_id FROM members WHERE source_id=m.pid AND source_type='Project'
            AND member_namespace_id=m.own AND user_id=m.uid AND access_level=m.level AND state=0 AND expires_at IS NULL;
        IF fresh THEN
            UPDATE members SET created_by_id=m.grantor,created_at=m.created_at WHERE id=grant_id;
        END IF;
        IF NOT EXISTS (SELECT FROM members WHERE id=grant_id
            AND (created_by_id,created_at) IS NOT DISTINCT FROM (m.grantor,m.created_at))
        THEN RAISE EXCEPTION 'Changed CE member history'; END IF;
    END LOOP;
END $$;
-- Bind unknown source dates to the CE provisioning values observed on the first pass.
SELECT encode(sha256(convert_to(jsonb_build_array(:'snapshot'::jsonb,
    jsonb_agg(jsonb_build_array(t.id,t.confirmed_at) ORDER BY t.id),
    (SELECT jsonb_agg(jsonb_build_array(m.source_id,m.user_id,m.id) ORDER BY m.id)
       FROM members m JOIN jsonb_to_recordset(:'snapshot'::jsonb->'members') g(pid bigint,uid bigint)
         ON m.source_type='Project' AND m.source_id=g.pid AND m.user_id=g.uid)
)::text,'UTF8')),'hex')
FROM users t JOIN jsonb_to_recordset(:'snapshot'::jsonb->'users') u(uid bigint) ON t.id=u.uid;
COMMIT;
