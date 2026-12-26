-- Run in a new disposable PostgreSQL session only.
\set ON_ERROR_STOP on
SET search_path=pg_temp;
SET TIME ZONE 'Asia/Tokyo';
CREATE TEMP TABLE issues(id bigint,project_id bigint,iid integer,time_estimate integer DEFAULT 0,
    created_at timestamp DEFAULT '2025-01-02 15:10:01.123456',updated_at timestamp DEFAULT '2025-01-02 15:10:02.345678');
CREATE TEMP TABLE merge_requests(id bigint,source_project_id bigint,target_project_id bigint,iid integer,time_estimate integer DEFAULT 0,
    created_at timestamp DEFAULT '2025-01-02 15:10:01.123456',updated_at timestamp DEFAULT '2025-01-02 15:10:02.345678');
CREATE TEMP TABLE notes(noteable_type text,noteable_id bigint,system boolean);
CREATE TEMP TABLE timelogs(issue_id bigint,merge_request_id bigint,time_spent integer);
INSERT INTO issues(id,project_id,iid) VALUES (41,8,1),(42,8,2),(43,9,1);
INSERT INTO merge_requests(id,source_project_id,target_project_id,iid) VALUES (41,9,9,1);
INSERT INTO notes VALUES ('Issue',41,false),('MergeRequest',41,true);
SELECT json_agg(x) AS mapped FROM (
    VALUES ('issues',41,8,1,4500),('issues',42,8,2,0),('issues',43,9,1,1),
           ('merge_requests',41,9,1,212645)
) AS x(kind,target,project_id,iid,seconds)
\gset
\set retry false
\ir reverse/estimates.sql
-- A retry must issue no UPDATE even after a crash before the first MR note.
CREATE FUNCTION pg_temp.reject_write() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Unexpected update'; END $$;
CREATE TRIGGER reject_update BEFORE UPDATE ON issues FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.reject_write();
CREATE TRIGGER reject_update BEFORE UPDATE ON merge_requests FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.reject_write();
\set retry true
\ir reverse/estimates.sql
INSERT INTO notes VALUES ('MergeRequest',41,false);
\set retry true
\ir reverse/estimates.sql
DO $$
BEGIN
    IF (SELECT array_agg(time_estimate ORDER BY id) FROM issues) IS DISTINCT FROM ARRAY[4500,0,1]
       OR (SELECT time_estimate FROM merge_requests) IS DISTINCT FROM 212645
       OR (SELECT count(*) FROM notes)<>3 OR EXISTS (SELECT FROM timelogs)
       OR EXISTS (SELECT FROM (
          SELECT created_at,updated_at FROM issues UNION ALL SELECT created_at,updated_at FROM merge_requests
       ) t WHERE created_at<>'2025-01-02 15:10:01.123456' OR updated_at<>'2025-01-02 15:10:02.345678')
    THEN RAISE EXCEPTION 'Incorrect estimate recovery'; END IF;
END $$;
