-- Only run on the private restored database in test-late-state.sh.
\set ON_ERROR_STOP on
BEGIN;
SELECT true AS isolated WHERE current_database()='late_copy'
\gset
-- Check ordered keys and evaluate each partial predicate on representative
-- rows. Do not compare PostgreSQL's rendered DDL or force a planner choice.
DO $$
DECLARE idx record; ok boolean;
BEGIN
    FOR idx IN
        SELECT e.*,i.indisvalid AND i.indisready AND i.indrelid=e.rel::regclass AS ready,
               ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY AS k(num,n)
                     JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num ORDER BY n) AS actual,
               pg_get_expr(i.indpred,i.indrelid) AS predicate
        FROM (VALUES
            ('delivery_effects_uncertain','delivery_effects',ARRAY['destination','updated_at'],true),
            ('pending_removals_due','pending_repository_removals',ARRAY['queued_at'],false),
            ('gitlab_issue_note_imports_live_target','gitlab_issue_note_imports',ARRAY['target_project','note_id'],true),
            ('gitlab_review_note_imports_live_target','gitlab_review_note_imports',ARRAY['target_project','comment_id'],true),
            ('reviews_project_author','reviews',ARRAY['project_id','author'],false),
            ('gitlab_account_imports_by_username','gitlab_account_imports',ARRAY['username'],false)
        ) e(name,rel,keys,partial) LEFT JOIN pg_index i ON i.indexrelid=to_regclass(e.name)
    LOOP
        IF idx.ready IS NOT TRUE OR idx.actual<>idx.keys OR (idx.predicate IS NOT NULL)<>idx.partial
        THEN RAISE EXCEPTION 'Missing or changed index %',idx.name; END IF;
        IF idx.partial THEN
            EXECUTE format('SELECT bool_and((%s) IS NOT DISTINCT FROM expected)
                FROM (VALUES (''uncertain'',1,1,true),(''retry'',NULL,NULL,false),
                      (''failed'',NULL,NULL,false),(''delivered'',NULL,NULL,false)) sample(state,note_id,comment_id,expected)',
                idx.predicate) INTO ok;
            IF ok IS NOT TRUE THEN RAISE EXCEPTION 'Wrong predicate for %',idx.name; END IF;
        END IF;
    END LOOP;
END $$;
INSERT INTO pending_repository_removals VALUES(gen_random_uuid(),now()),(gen_random_uuid(),now()+interval '1 day');
UPDATE delivery_effects SET state='uncertain' WHERE queue_id=2;
INSERT INTO gitlab_account_imports(source_instance,source_user,username) VALUES ('one',1,'tester'),('two',2,'tester');
SELECT true AS indexed_lookups
WHERE (SELECT count(*) FROM pending_repository_removals WHERE queued_at<=now())=1
  AND (SELECT queue_id FROM delivery_effects WHERE destination='project_hook' AND state='uncertain')=2
  AND (SELECT count(*) FROM gitlab_account_imports WHERE username='tester')=2
  AND (SELECT r.iid FROM reviews r JOIN projects p ON r.project_id=p.id
       WHERE p.name='e7aabbccdd-git' AND r.author='tester')=1
\gset
ROLLBACK;
