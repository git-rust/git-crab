-- Start at 384. A matching last_used is not evidence of a trigger link.
INSERT INTO accounts(username,token_digest) VALUES ('owner',sha256('owner'::bytea));
INSERT INTO namespaces(kind,path,name) VALUES ('group','top','Top'),('group','strict','Strict');
INSERT INTO namespaces(kind,path,name,parent_id)
    SELECT 'group','middle','Middle',id FROM namespaces WHERE path='top';
INSERT INTO namespaces(kind,path,name,parent_id)
    SELECT 'group','leaf','Leaf',id FROM namespaces WHERE path='middle';
INSERT INTO projects(id,name,owner,ready,updated_at)
    SELECT gen_random_uuid(),project,owner,true,'2001-02-03 04:05:06.123456+00'
    FROM (VALUES ('personal','owner'),('locked','strict'),('inherited','top'),
                 ('override','top'),('child','top/middle/leaf')) fixture(project,owner);
-- Allocate IDs in fixture order so the next trigger uses an unassigned ID.
INSERT INTO ci_pipeline_triggers(project_id,owner,token_digest,encrypted_token,short_token,last_used)
    SELECT p.id,'owner',sha256(int4send(number)),''::bytea,'test','2001-02-04 00:00:00+00'
    FROM generate_series(1,5) number
    JOIN projects p ON p.name=CASE WHEN number=4 THEN 'locked' ELSE 'personal' END
    ORDER BY number;
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,checkout_id,source,created_at)
    SELECT 1,id,repeat('a',40),'main','owner','success',gen_random_uuid(),'trigger','2001-02-04 00:00:00+00'
    FROM projects WHERE name='personal';

\i migrations/0385_ci_pipeline_trigger_history.sql
INSERT INTO ci_pipelines(iid,project_id,sha,branch,actor,status,checkout_id,source,created_at,trigger_id)
    SELECT number,p.id,repeat('b',40),'main','owner','success',gen_random_uuid(),'trigger',
           '2001-02-05 00:00:00+00'::timestamptz - number*interval '1 hour',trigger_id
    FROM (VALUES (2,1),(3,1),(4,3)) runs(number,trigger_id)
    JOIN projects p ON p.name='personal' ORDER BY number;
-- The last allocated ID remains reserved after deletion.
DELETE FROM ci_pipeline_triggers WHERE id IN (3,5);

\i migrations/0386_group_shared_runners.sql
-- A cascade can leave a disabled leaf with an earlier override below a strict parent.
UPDATE namespaces SET shared_runners_enabled=false,
    allow_descendants_override_disabled_shared_runners=path IN ('top','leaf')
WHERE kind='group';
\i migrations/0387_project_shared_runners.sql
DO $$
BEGIN
    IF (SELECT array_agg(trigger_id ORDER BY iid) FROM ci_pipelines)
        IS DISTINCT FROM ARRAY[NULL,1,1,NULL]::bigint[]
    THEN RAISE EXCEPTION 'Lost trigger history or invented a link'; END IF;
    IF EXISTS (SELECT FROM projects WHERE shared_runners_enabled<>(name='personal')
                OR updated_at<>'2001-02-03 04:05:06.123456+00')
    THEN RAISE EXCEPTION 'Incorrect inherited flag or project edit time'; END IF;
END $$;
SET LOCAL forge.inherit_shared_runners = DEFAULT;
UPDATE projects SET shared_runners_enabled=true WHERE name IN ('override','child');
DO $$
BEGIN
    IF EXISTS (SELECT FROM projects WHERE name IN ('override','child')
               AND (NOT shared_runners_enabled OR updated_at='2001-02-03 04:05:06.123456+00'))
    THEN RAISE EXCEPTION 'Explicit edit was lost'; END IF;
END $$;
