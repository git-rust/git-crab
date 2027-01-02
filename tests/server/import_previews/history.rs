use super::{Postgres, checked, database, rejected, sql};
use sqlx::{Connection, PgConnection};
use sqlx_core::migrate::{Migrate, MigrateError, Migration, MigrationType};

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn rejects_untracked_schema_with_or_without_empty_ledger() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    sql(
        &db,
        "CREATE TABLE foreign_data (id bigint PRIMARY KEY);
         INSERT INTO foreign_data VALUES (42)",
    );
    for with_ledger in [false, true] {
        if with_ledger {
            let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
            connection.ensure_migrations_table().await?;
            connection.close().await?;
            assert_eq!(sql(&db, "SELECT count(*) FROM _sqlx_migrations"), "0");
        }
        refuses_without_changes(
            &db,
            "incompatible schema: GitCrab baseline requires an empty schema",
        )?;
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn rejects_nonempty_public_behind_empty_tenant() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    sql(
        &db,
        "CREATE SCHEMA tenant;
         CREATE TABLE public.unrelated (id bigint PRIMARY KEY);
         INSERT INTO public.unrelated VALUES (42);
         ALTER DATABASE postgres SET search_path = tenant, public",
    );
    assert_eq!(sql(&db, "SELECT current_schemas(false)"), "{tenant,public}");
    let reason = "incompatible schema: GitCrab requires public as the current schema";
    refuses_without_changes(&db, reason)?;
    let before = database(&db);
    let commands = super::read_only_commands(root.path());
    rejected(&db.forge().args(&commands[0]).output()?, reason);
    assert!(database(&db) == before, "preview changed the target");
    assert_eq!(
        sql(
            &db,
            "SELECT to_regclass('tenant._sqlx_migrations') IS NULL
                AND to_regclass('public._sqlx_migrations') IS NULL",
        ),
        "t"
    );
    Ok(())
}

pub(super) async fn apply_through(db: &Postgres, end: i64) -> anyhow::Result<()> {
    let mut prefix = gitcrab_schema::migrator();
    prefix.migrations.to_mut().retain(|m| m.version <= end);
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    prefix.run(&mut connection).await?;
    connection.close().await?;
    Ok(())
}

fn refuses_without_changes(db: &Postgres, reason: &str) -> anyhow::Result<()> {
    let before = database(db);
    for _ in 0..2 {
        let output = db.forge().args(["create-user", "alice"]).output()?;
        rejected(&output, reason);
        assert!(database(db) == before, "create-user changed the target");
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn rejects_prebaseline_383_and_388_without_reinitializing_data() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    connection.ensure_migrations_table().await?;
    sql(
        &db,
        "CREATE TABLE projects(id uuid PRIMARY KEY);
         INSERT INTO projects VALUES(gen_random_uuid());
         INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)
         VALUES(383,'legacy',true,'\\x00',0)",
    );
    refuses_without_changes(&db, &MigrateError::VersionMissing(383).to_string())?;

    sql(&db, "DELETE FROM _sqlx_migrations WHERE version=383");
    // 7ed5876d, migrations/0388_ci_skip_branch_pipelines_for_mrs.sql
    let foreign = Migration::new(
        388,
        "ci skip branch pipelines for mrs".into(),
        MigrationType::Simple,
        "ALTER TABLE projects ADD COLUMN ci_skip_branch_pipelines_for_mrs boolean NOT NULL DEFAULT false;\n".into(),
        false,
    );
    connection.apply(&foreign).await?;
    connection.close().await?;
    sql(
        &db,
        "UPDATE projects SET ci_skip_branch_pipelines_for_mrs=true",
    );
    refuses_without_changes(&db, &MigrateError::VersionMissing(388).to_string())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn rejects_a_gap_and_checks_later_migrations_before_applying_anything() -> anyhow::Result<()>
{
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 403).await?;
    sql(&db, "DELETE FROM _sqlx_migrations WHERE version=402");
    refuses_without_changes(
        &db,
        "non-contiguous migration history: missing migration 402 before 403",
    )?;
    sql(
        &db,
        "UPDATE _sqlx_migrations SET checksum='\\x00' WHERE version=403",
    );
    refuses_without_changes(&db, &MigrateError::VersionMismatch(403).to_string())?;
    sql(
        &db,
        "UPDATE _sqlx_migrations SET success=false WHERE version=403",
    );
    refuses_without_changes(&db, &MigrateError::Dirty(403).to_string())
}

fn rejects_identity_view(
    entity: &str,
    change: impl FnOnce(&Postgres, &str) -> String,
) -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    checked(db.forge().args(["create-user", "owner"]));
    let view = format!("public.forge_{entity}s");
    let original = sql(
        &db,
        &format!("SELECT pg_get_viewdef('{view}'::regclass, true)"),
    );
    let changed = change(&db, original.trim_end_matches(';'));
    sql(
        &db,
        &format!("CREATE OR REPLACE VIEW {view} WITH (security_invoker=true) AS {changed}"),
    );
    let reason =
        &format!("incompatible schema: GitCrab {entity} identity mapping is missing or invalid");
    refuses_without_changes(&db, reason)?;
    let before = database(&db);
    let commands = super::read_only_commands(root.path());
    rejected(&db.forge().args(&commands[0]).output()?, reason);
    assert!(database(&db) == before, "preview changed the target");
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn rejects_swapped_project_columns_on_an_empty_table() -> anyhow::Result<()> {
    rejects_identity_view("project", |db, definition| {
        assert_eq!(sql(db, "SELECT count(*) FROM public.projects"), "0");
        definition
            .replace("path AS name", "name AS name")
            .replace("name AS display_name", "path AS display_name")
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn rejects_project_view_hiding_rows() -> anyhow::Result<()> {
    rejects_identity_view("project", |db, definition| {
        sql(
            db,
            "INSERT INTO public.projects(storage_id,owner,path,ready)
                 VALUES(gen_random_uuid(),'owner','demo',true)",
        );
        format!("{definition} WHERE false")
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn rejects_filtered_issue_view_on_an_empty_table() -> anyhow::Result<()> {
    rejects_identity_view("issue", |db, definition| {
        assert_eq!(sql(db, "SELECT count(*) FROM public.issues"), "0");
        format!("{definition} WHERE false")
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn rejects_truncated_issue_view_on_an_empty_table() -> anyhow::Result<()> {
    for fields in [
        "project_storage_id AS project_id",
        "id,project_storage_id AS project_id,iid",
    ] {
        rejects_identity_view("issue", |db, _| {
            sql(db, "DROP VIEW public.forge_issues");
            format!("SELECT {fields} FROM public.issues")
        })?;
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn project_storage_and_issue_authors_keep_numeric_ids_on_reopen() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    checked(db.forge().args(["create-user", "alice"]));
    assert_eq!(
        sql(
            &db,
            "SELECT table_name,column_name,udt_name FROM information_schema.columns
             WHERE table_schema='public' AND ((table_name='projects' AND column_name IN ('id','storage_id','name','path'))
                OR (table_name='issues' AND column_name IN ('author_id','project_id','project_storage_id')))
             ORDER BY table_name,column_name",
        ),
        "issues|author_id|int8\nissues|project_id|int8\nissues|project_storage_id|uuid\n\
         projects|id|int8\nprojects|name|varchar\nprojects|path|varchar\nprojects|storage_id|uuid"
    );
    assert_eq!(
        sql(
            &db,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint
             WHERE conrelid='public.projects'::regclass AND contype='p'",
        ),
        "PRIMARY KEY (id)"
    );
    assert_eq!(
        sql(
            &db,
            "SELECT column_default LIKE 'nextval(%' FROM information_schema.columns
             WHERE table_schema='public' AND table_name='projects' AND column_name='id'",
        ),
        "t"
    );
    assert_eq!(
        sql(
            &db,
            "SELECT pg_catalog.pg_get_serial_sequence('public.projects','id')",
        ),
        "public.projects_id_seq"
    );
    sql(
        &db,
        "SELECT setval(pg_get_serial_sequence('public.projects','id')::regclass,2147483649,false)",
    );
    let storage = sql(
        &db,
        "INSERT INTO public.forge_projects(id,owner,name,display_name,ready)
         VALUES(gen_random_uuid(),'alice','demo','Demo title',true) RETURNING id",
    );
    sql(
        &db,
        "INSERT INTO public.issues(project_id,iid,title,author)
         SELECT id,1,'First','alice' FROM public.projects WHERE id=2147483649",
    );
    let check = || {
        assert_eq!(
            sql(
                &db,
                "SELECT storage_id,path,name FROM public.projects WHERE id=2147483649"
            ),
            format!("{storage}|demo|Demo title")
        );
        assert_eq!(
            sql(
                &db,
                "SELECT id,name,display_name FROM public.forge_projects WHERE api_id=2147483649"
            ),
            format!("{storage}|demo|Demo title")
        );
        assert_eq!(
            sql(
                &db,
                "SELECT i.author,i.author_id=a.api_id FROM public.issues i
                      JOIN public.projects p ON i.project_id=p.id AND i.project_storage_id=p.storage_id
                      JOIN public.accounts a ON a.username=i.author
                      WHERE p.id=2147483649 AND i.iid=1"
            ),
            "alice|t"
        );
    };
    check();
    checked(db.forge().args(["create-user", "bob"]));
    check();
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    let result = sqlx::query(
        "UPDATE public.issues SET author='alice',
         author_id=(SELECT api_id FROM public.accounts WHERE username='bob') WHERE iid=1",
    )
    .execute(&mut connection)
    .await;
    let Err(sqlx::Error::Database(error)) = result else {
        anyhow::bail!("expected a conflicting issue author to fail");
    };
    assert_eq!(error.code().as_deref(), Some("23503"));
    connection.close().await?;
    check();
    Ok(())
}

fn check_new_project(db: &Postgres) {
    assert_eq!(
        sql(
            db,
            "INSERT INTO forge_projects(id,name,owner,ready) VALUES(gen_random_uuid(),'new','alice',true)
             RETURNING remove_source_branch_after_merge,skip_branch_pipelines_for_mrs,group_runners_enabled",
        ),
        "t|f|t"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn repeated_startup_preserves_project_and_instance_settings() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    connection.ensure_migrations_table().await?;
    connection.close().await?;
    checked(db.forge().args(["create-user", "owner"]));
    sql(
        &db,
        "UPDATE ci_artifact_settings SET keep_latest_artifact=false;
         UPDATE instance_settings SET signup_enabled=false;
         INSERT INTO forge_projects(id,name,owner,ready,remove_source_branch_after_merge)
         VALUES(gen_random_uuid(),'existing','owner',true,false)",
    );
    checked(db.forge().args(["create-user", "alice"]));
    assert_eq!(
        sql(
            &db,
            "SELECT remove_source_branch_after_merge,skip_branch_pipelines_for_mrs,group_runners_enabled
             FROM forge_projects WHERE name='existing' AND owner='owner' AND ready",
        ),
        "f|f|t"
    );
    assert_eq!(
        sql(
            &db,
            "SELECT keep_latest_artifact,signup_enabled FROM ci_artifact_settings CROSS JOIN instance_settings"
        ),
        "f|f"
    );
    check_new_project(&db);
    Ok(())
}

fn check_application_settings(db: &Postgres) {
    assert_eq!(
        sql(
            db,
            "SELECT id FROM public.application_settings ORDER BY id DESC LIMIT 1"
        ),
        ""
    );
    // CE 1d622aee db/structure.sql:14395. Hash the ordered names, types, nullability and default presence.
    assert_eq!(
        sql(
            db,
            "SELECT count(*),count(*) FILTER (WHERE attnotnull),count(*) FILTER (WHERE atthasdef),
                    encode(sha256(convert_to(string_agg(attname||':'||format_type(atttypid,atttypmod)
                      ||':'||attnotnull||':'||atthasdef,'|' ORDER BY attnum),'UTF8')),'hex')
             FROM pg_attribute WHERE attrelid='public.application_settings'::regclass
               AND attnum>0 AND NOT attisdropped",
        ),
        "607|371|416|6ffd89b791ff523d50bb8fcdd8bfb56d3933eda7895a43d18d8abcf56efbd5d5"
    );
    assert_eq!(
        sql(
            db,
            "SELECT pg_get_constraintdef(oid),convalidated FROM pg_constraint
             WHERE conrelid='public.application_settings'::regclass AND contype IN ('f','p')
             ORDER BY contype,conname",
        ),
        "FOREIGN KEY (duo_template_project_id) REFERENCES projects(id) ON DELETE SET NULL|t\n\
         FOREIGN KEY (o11y_oauth_application_id) REFERENCES oauth_applications(id) ON DELETE SET NULL|t\n\
         FOREIGN KEY (workspaces_oauth_application_id) REFERENCES oauth_applications(id) ON DELETE SET NULL|t\n\
         FOREIGN KEY (web_ide_oauth_application_id) REFERENCES oauth_applications(id) ON DELETE SET NULL|t\n\
         PRIMARY KEY (id)|t"
    );
    assert_eq!(
        sql(
            db,
            "SELECT count(*),count(*) FILTER (WHERE convalidated) FROM pg_constraint
             WHERE conrelid='public.application_settings'::regclass AND contype='c';
             SELECT count(*),bool_and(indisvalid) FROM pg_index
             WHERE indrelid='public.application_settings'::regclass",
        ),
        "104|103\n9|t"
    );
    assert_eq!(
        sql(
            db,
            "SELECT pg_get_serial_sequence('public.application_settings','id'),last_value,is_called,column_default
             FROM public.application_settings_id_seq CROSS JOIN information_schema.columns
             WHERE table_schema='public' AND table_name='application_settings' AND column_name='id';
             SELECT column_default FROM information_schema.columns
             WHERE table_schema='public' AND table_name='application_settings' AND column_name='public_runner_releases_url'",
        ),
        "public.application_settings_id_seq|1|f|nextval('application_settings_id_seq'::regclass)\n\
         'https://gitlab.com/api/v4/projects/gitlab-org%2Fgitlab-runner/releases'::text"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn application_settings_upgrade_preserves_403_data_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 403).await?;
    sql(
        &db,
        "INSERT INTO public.accounts(username,token_digest,display_name)
         VALUES('alice',sha256('fixture-alice'::bytea),'Alice');
         INSERT INTO public.projects(owner,path,name,ready) VALUES('alice','demo','Demo title',true);
         UPDATE public.instance_settings SET signup_enabled=false",
    );
    assert_eq!(
        sql(
            &db,
            "SELECT to_regclass('public.application_settings') IS NULL"
        ),
        "t"
    );
    let baseline = || {
        sql(
            &db,
            "SELECT to_jsonb(a),to_jsonb(p)-'project_namespace_id',to_jsonb(s),
                    (SELECT jsonb_agg(m ORDER BY version) FROM public._sqlx_migrations m WHERE version<=403)
             FROM public.accounts a JOIN public.projects p ON a.username=p.owner
             CROSS JOIN public.instance_settings s WHERE a.username='alice' AND NOT s.signup_enabled",
        )
    };
    let before = baseline();
    assert!(!before.is_empty());
    let mut installed = None;
    for user in ["bob", "carol"] {
        checked(db.forge().args(["create-user", user]));
        assert!(
            baseline() == before,
            "upgrade changed existing rows or SQLx history"
        );
        assert_eq!(
            sql(
                &db,
                "SELECT array_agg(version ORDER BY version) FROM public._sqlx_migrations
                 WHERE success AND version<=404",
            ),
            "{401,402,403,404}"
        );
        let project = sql(
            &db,
            "SELECT to_jsonb(p) FROM projects p
             JOIN namespaces n ON n.id=p.project_namespace_id AND n.parent_id=p.namespace_id
             WHERE p.owner='alice' AND p.path='demo' AND n.full_path='alice/demo'",
        );
        assert!(!project.is_empty());
        if let Some(first) = &installed {
            assert_eq!(first, &project);
        } else {
            installed = Some(project);
        }
        check_application_settings(&db);
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn project_references_upgrade_preserves_404_rows_and_cascades() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 404).await?;
    sql(
        &db,
        "ALTER SEQUENCE public.projects_id_seq RESTART WITH 5000000001;
         INSERT INTO accounts(username,token_digest) VALUES('owner',sha256('owner'::bytea));
         INSERT INTO namespaces(kind,path,name) VALUES('group','hosts','Hosts');
         INSERT INTO forge_projects(id,owner,name,visibility,ready) VALUES
          ('00000000-0000-4000-8000-000000000003','hosts','three','private',true),
          ('00000000-0000-4000-8000-000000000004','hosts','four','private',true);
         INSERT INTO badges(project_id,name,link_url,image_url)
          SELECT storage_id,path,'/link','/image' FROM projects;
         INSERT INTO badges(group_id,name,link_url,image_url)
          SELECT id,path,'/group','/group-image' FROM namespaces WHERE path='hosts';
         INSERT INTO deploy_tokens(project_id,name,digest,scopes)
          SELECT storage_id,path,int8send(id),ARRAY['read_repository'] FROM projects;
         INSERT INTO deploy_tokens(namespace_id,name,digest,scopes)
          SELECT id,path,sha256('hosts'::bytea),ARRAY['read_repository'] FROM namespaces WHERE path='hosts';
         INSERT INTO pages_deployments(project_id,job_id,pipeline_id,actor)
          SELECT storage_id,id,id,'owner' FROM projects;
         INSERT INTO snippets(project_id,repo_id,owner,title,visibility,file_paths,head)
          SELECT storage_id,gen_random_uuid(),'owner',path,'private',ARRAY['readme'],repeat('a',40)
          FROM (SELECT storage_id,path FROM projects UNION ALL SELECT NULL,'personal') s;",
    );
    let rows = |key: &str| {
        ["badges", "deploy_tokens", "pages_deployments", "snippets"].map(|table| {
            sql(
                &db,
                &format!(
                    "SELECT p.id,p.storage_id,to_jsonb(r)-'project_id'
                     FROM public.{table} r LEFT JOIN public.projects p ON r.project_id=p.{key}
                     ORDER BY p.id"
                ),
            )
            .lines()
            .map(str::to_owned)
            .collect::<Vec<_>>()
        })
    };
    let before = rows("storage_id");
    assert_eq!(before.each_ref().map(Vec::len), [3, 3, 2, 3]);
    for table in &before {
        assert!(table[0].starts_with("5000000001|00000000-0000-4000-8000-000000000003|"));
        assert!(table[1].starts_with("5000000002|00000000-0000-4000-8000-000000000004|"));
    }
    for user in ["bob", "carol"] {
        checked(db.forge().args(["create-user", user]));
        assert_eq!(
            sql(
                &db,
                "SELECT version FROM public._sqlx_migrations WHERE version=405 AND success",
            ),
            "405"
        );
        assert_eq!(
            sql(
                &db,
                "SELECT k.conrelid::regclass::text,a.atttypid::regtype,a.attnotnull,p.attname
                 FROM pg_constraint k
                 JOIN pg_attribute a ON a.attrelid=k.conrelid AND k.conkey=ARRAY[a.attnum]
                 JOIN pg_attribute p ON p.attrelid=k.confrelid AND k.confkey=ARRAY[p.attnum]
                 WHERE k.confrelid='public.projects'::regclass AND k.confdeltype='c' AND k.convalidated
                   AND a.attname='project_id' AND a.attrelid IN ('badges'::regclass,'deploy_tokens'::regclass,
                       'pages_deployments'::regclass,'snippets'::regclass)
                 ORDER BY 1",
            ),
            "badges|bigint|f|id\ndeploy_tokens|bigint|f|id\npages_deployments|bigint|t|id\nsnippets|bigint|f|id"
        );
        assert!(
            rows("id") == before,
            "project bindings or stored rows changed"
        );
    }
    sql(&db, "DELETE FROM public.projects WHERE id=5000000001");
    for (remaining, original) in rows("id").into_iter().zip(before) {
        assert!(remaining == original[1..], "unexpected cascade");
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn project_group_links_upgrade_preserves_405_shares_and_access() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 405).await?;
    sql(
        &db,
        "INSERT INTO accounts(username,token_digest) VALUES
           ('owner',sha256('owner'::bytea)),('alice',sha256('alice'::bytea)),('bob',sha256('bob'::bytea));
         ALTER SEQUENCE namespaces_id_seq RESTART WITH 6000000001;
         INSERT INTO namespaces(kind,path,name) VALUES ('group','red','Red'),('group','blue','Blue');
         INSERT INTO group_members(namespace_id,username,access_level) VALUES
           (6000000001,'alice',40),(6000000002,'bob',40);
         INSERT INTO projects(id,owner,path,ready) VALUES
           (5000000001,'owner','one',true),(5000000002,'owner','two',true);
         INSERT INTO project_group_links(project_id,group_id,group_access,expires_at)
           SELECT storage_id,6000000001,20,DATE '2099-01-02' FROM projects WHERE id=5000000001;
         INSERT INTO project_group_links(project_id,group_id,group_access)
           SELECT storage_id,6000000002,30 FROM projects WHERE id=5000000002",
    );
    let links = |key: &str| {
        sql(
            &db,
            &format!(
                "SELECT p.id,p.storage_id,to_jsonb(l)-'project_id' FROM project_group_links l
                 LEFT JOIN projects p ON p.{key}=l.project_id ORDER BY l.id"
            ),
        )
    };
    let access = || {
        sql(
            &db,
            "SELECT api_id,actor,role,forge_project_member_expiry(id,actor,true)
             FROM project_membership WHERE actor IN ('alice','bob') ORDER BY api_id,actor",
        )
    };
    let before = links("storage_id");
    let grants = access();
    assert_eq!(
        grants,
        "5000000001|alice|reader|2099-01-02\n5000000002|bob|writer|"
    );
    for user in ["carol", "dave"] {
        checked(db.forge().args(["create-user", user]));
        assert_eq!(
            sql(
                &db,
                "SELECT version FROM _sqlx_migrations WHERE version=406 AND success;
                 SELECT a.atttypid::regtype,a.attnotnull,p.attname
                 FROM pg_constraint k
                 JOIN pg_attribute a ON a.attrelid=k.conrelid AND k.conkey=ARRAY[a.attnum]
                 JOIN pg_attribute p ON p.attrelid=k.confrelid AND k.confkey=ARRAY[p.attnum]
                 WHERE k.conrelid='public.project_group_links'::regclass AND a.attname='project_id'
                   AND k.confrelid='public.projects'::regclass AND k.confdeltype='c' AND k.convalidated",
            ),
            "406\nbigint|t|id"
        );
        assert_eq!(links("id"), before);
        assert_eq!(access(), grants);
    }
    assert_eq!(
        sql(
            &db,
            "INSERT INTO project_group_links(project_id,group_id,group_access)
             VALUES(5000000001,6000000001,50) ON CONFLICT(project_id,group_id) DO NOTHING RETURNING id",
        ),
        ""
    );
    assert_eq!(links("id"), before);
    sql(
        &db,
        "DELETE FROM project_group_links WHERE project_id=5000000001",
    );
    assert_eq!(access(), "5000000002|bob|writer|");
    sql(
        &db,
        "INSERT INTO project_group_links(project_id,group_id,group_access) VALUES(5000000001,6000000001,20);
         DELETE FROM projects WHERE id=5000000002",
    );
    assert_eq!(access(), "5000000001|alice|reader|");
    sql(&db, "DELETE FROM namespaces WHERE id=6000000001");
    assert!(links("id").is_empty());
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn integrations_upgrade_preserves_406_project_and_group_settings() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 406).await?;
    sql(
        &db,
        "INSERT INTO namespaces(kind,path,name) VALUES('group','team','Team');
         INSERT INTO projects(id,owner,path,ready) VALUES
           (5000000001,'team','one',true),(5000000002,'team','two',true);
         INSERT INTO integrations(group_id,slug,active,events)
           SELECT id,'mattermost',false,'{}' FROM namespaces WHERE path='team';
         INSERT INTO integrations(project_id,slug,active,events)
           SELECT storage_id,'mattermost',false,jsonb_build_object('push_events',path='one') FROM projects",
    );
    let settings = |key: &str| {
        sql(
            &db,
            &format!(
                "SELECT p.id,p.storage_id,i.project_id IS NULL,to_jsonb(i)-'project_id'
                 FROM integrations i LEFT JOIN projects p ON p.{key}=i.project_id ORDER BY p.id"
            ),
        )
    };
    let before = settings("storage_id");
    assert_eq!(before.lines().count(), 3);
    for user in ["alice", "bob"] {
        checked(db.forge().args(["create-user", user]));
        assert_eq!(
            sql(
                &db,
                "SELECT version FROM _sqlx_migrations WHERE version=407 AND success;
                 SELECT a.atttypid::regtype,a.attnotnull,p.attname
                 FROM pg_constraint k
                 JOIN pg_attribute a ON a.attrelid=k.conrelid AND k.conkey=ARRAY[a.attnum]
                 JOIN pg_attribute p ON p.attrelid=k.confrelid AND k.confkey=ARRAY[p.attnum]
                 WHERE k.conrelid='public.integrations'::regclass AND a.attname='project_id'
                   AND k.confrelid='public.projects'::regclass AND k.confdeltype='c' AND k.convalidated;
                 SELECT project_id,group_id IS NOT NULL FROM integrations ORDER BY project_id",
            ),
            "407\nbigint|f|id\n5000000001|f\n5000000002|f\n|t"
        );
        assert_eq!(settings("id"), before);
    }
    sql(&db, "DELETE FROM projects WHERE id=5000000001");
    assert!(settings("id").lines().eq(before.lines().skip(1)));
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn issue_project_keys_survive_upgrade_and_reopen() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 407).await?;
    sql(
        &db,
        "INSERT INTO accounts(username,token_digest) VALUES('owner',sha256('owner'::bytea));
         INSERT INTO namespaces(kind,path,name) VALUES('group','one','One'),('group','two','Two');
         INSERT INTO projects(id,owner,path,ready) VALUES
           (5000000001,'one','demo',true),(5000000002,'two','demo',true);
         INSERT INTO issues(project_id,iid,author,title)
           SELECT storage_id,1,'owner',owner FROM projects",
    );
    let before = sql(
        &db,
        "SELECT p.id,i.project_id,to_jsonb(i)-'project_id',true FROM issues i
         JOIN projects p ON p.storage_id=i.project_id ORDER BY p.id",
    );
    assert_eq!(before.lines().count(), 2);
    let rows = || {
        sql(
            &db,
            "SELECT i.project_id,i.project_storage_id,
                    to_jsonb(i)-'project_id'-'project_storage_id'-'namespace_id',i.namespace_id=p.project_namespace_id
             FROM issues i LEFT JOIN projects p ON p.id=i.project_id
             WHERE i.iid=1 ORDER BY i.project_id",
        )
    };
    for user in ["alice", "bob"] {
        checked(db.forge().args(["create-user", user]));
        assert_eq!(
            sql(
                &db,
                "SELECT DISTINCT a.attname,a.atttypid::regtype,p.attname
                 FROM pg_constraint k
                 JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=ANY(k.conkey)
                 JOIN pg_attribute p ON p.attrelid=k.confrelid
                   AND p.attnum=k.confkey[array_position(k.conkey,a.attnum)]
                 WHERE k.conrelid='public.issues'::regclass AND k.confrelid='public.projects'::regclass
                   AND k.convalidated AND a.attname IN ('project_id','project_storage_id') ORDER BY 1",
            ),
            "project_id|bigint|id\nproject_storage_id|uuid|storage_id"
        );
        assert_eq!(rows(), before);
    }
    sql(
        &db,
        "INSERT INTO issues(project_id,iid,author,title) VALUES(5000000001,2,'owner','Numeric');
         INSERT INTO issues(project_storage_id,iid,author,title)
           SELECT storage_id,2,'owner','Storage' FROM projects WHERE id=5000000002",
    );
    assert_eq!(
        sql(
            &db,
            "SELECT p.id,i.title FROM issues i JOIN projects p
               ON p.id=i.project_id AND p.storage_id=i.project_storage_id WHERE i.iid=2 ORDER BY p.id",
        ),
        "5000000001|Numeric\n5000000002|Storage"
    );
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    let result = sqlx::query(
        "INSERT INTO issues(project_id,project_storage_id,iid,author,title)
         SELECT 5000000001,storage_id,3,'owner','Conflict' FROM projects WHERE id=5000000002",
    )
    .execute(&mut connection)
    .await;
    let Err(sqlx::Error::Database(error)) = result else {
        anyhow::bail!("expected a conflicting issue project to fail");
    };
    assert_eq!(error.code().as_deref(), Some("23503"));
    connection.close().await?;
    sql(&db, "DELETE FROM projects WHERE id=5000000001");
    assert!(rows().lines().eq(before.lines().skip(1)));
    Ok(())
}

fn check_feature_gates(db: &Postgres) {
    assert_eq!(
        sql(
            db,
            "SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
                    coalesce(pg_get_expr(d.adbin,d.adrelid),'-')
             FROM pg_class c JOIN pg_attribute a ON c.oid=a.attrelid
             LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
             WHERE c.oid=to_regclass('public.feature_gates') AND c.relkind='r'
               AND c.relpersistence='p' AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum",
        ),
        "id|bigint|t|nextval('feature_gates_id_seq'::regclass)\n\
         feature_key|character varying|t|-\nkey|character varying|t|-\nvalue|character varying|f|-\n\
         created_at|timestamp without time zone|t|-\nupdated_at|timestamp without time zone|t|-"
    );
    assert_eq!(
        sql(
            db,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint
             WHERE conrelid='public.feature_gates'::regclass AND contype='p';
             SELECT pg_get_serial_sequence('public.feature_gates','id'),last_value,is_called
             FROM public.feature_gates_id_seq;
             SELECT seqtypid::regtype,seqincrement,seqstart,seqmin,seqmax,seqcache,seqcycle
             FROM pg_catalog.pg_sequence WHERE seqrelid='public.feature_gates_id_seq'::regclass;
             SELECT count(*) FROM public.feature_gates",
        ),
        "PRIMARY KEY (id)\npublic.feature_gates_id_seq|1|f\n\
         bigint|1|1|1|9223372036854775807|1|f\n0"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn feature_gates_upgrade_from_408_preserves_values_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 408).await?;
    assert_eq!(
        sql(&db, "SELECT to_regclass('public.feature_gates') IS NULL"),
        "t"
    );
    let baseline = || {
        sql(
            &db,
            "SELECT jsonb_agg(m ORDER BY version) FROM _sqlx_migrations m WHERE version<=408",
        )
    };
    let before = baseline();
    assert!(!before.is_empty());
    checked(db.forge().args(["create-user", "alice"]));
    assert_eq!(baseline(), before);
    check_feature_gates(&db);
    assert_eq!(
        sql(
            &db,
            "WITH inserted AS (
                 INSERT INTO public.feature_gates(feature_key,key,value,created_at,updated_at)
                 SELECT f,k,v,now(),now() FROM (VALUES
                     ('one','actors','alice'),('one','actors','alice'),('one','actors','bob'),
                     ('two','actors','alice'),('one','groups','alice'),
                     ('one','actors',NULL),('one','actors',NULL)) AS gates(f,k,v)
                 ON CONFLICT (feature_key,key,value) DO NOTHING RETURNING value
             ) SELECT count(*),count(*) FILTER (WHERE value IS NULL) FROM inserted",
        ),
        "6|2"
    );
    let snapshot = || {
        sql(
            &db,
            "SELECT to_jsonb(g) FROM public.feature_gates g ORDER BY id;
             SELECT last_value,is_called FROM public.feature_gates_id_seq;
             SELECT jsonb_agg(m ORDER BY version) FROM _sqlx_migrations m",
        )
    };
    let inserted = snapshot();
    checked(db.forge().args(["create-user", "bob"]));
    assert_eq!(snapshot(), inserted);
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn namespace_settings_upgrade_from_409_preserves_values_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 409).await?;
    sql(
        &db,
        "INSERT INTO accounts(username,token_digest) VALUES('alice',sha256('alice'::bytea));
         INSERT INTO namespaces(id,kind,path,name,jobs_to_be_done,setup_for_company,archived,
             allow_mfa_for_subgroups,default_branch_name,created_at,updated_at) OVERRIDING SYSTEM VALUE
         SELECT 5000000000+n,'group','team'||n,'Team '||n,job,n%2=0,n%3=0,n<>4,repeat('x',255),
                '2021-08-03 02:11:12.123456+05'::timestamptz+n*interval '1 second',
                '2022-10-12 13:14:15.654321-04'::timestamptz+n*interval '1 hour'
         FROM unnest(ARRAY['basics','move_repository','code_storage','exploring','ci','other'])
              WITH ORDINALITY AS j(job,n);
         INSERT INTO namespaces(kind,path,name,parent_id,allow_mfa_for_subgroups)
         VALUES('group','child','Child',5000000002,false)",
    );
    let before = sql(
        &db,
        "SELECT jsonb_build_array(id,created_at,updated_at,archived,default_branch_name,
                allow_mfa_for_subgroups,setup_for_company,CASE WHEN jobs_to_be_done IS NOT NULL THEN id-5000000001 END)
         FROM namespaces ORDER BY id",
    );
    assert_eq!(before.lines().count(), 8);
    let history = || {
        sql(
            &db,
            "SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=409 ORDER BY version",
        )
    };
    let original = history();
    assert_eq!(original.lines().count(), 9);
    for _ in 0..2 {
        apply_through(&db, 410).await?;
        assert_eq!(history(), original);
        assert_eq!(
            sql(
                &db,
                "SELECT jsonb_build_array(namespace_id,created_at,updated_at,archived,default_branch_name,
                        allow_mfa_for_subgroups,setup_for_company,jobs_to_be_done)
                 FROM namespace_settings ORDER BY namespace_id",
            ),
            before
        );
    }
    assert_eq!(
        sql(
            &db,
            "INSERT INTO compliance_management_frameworks(namespace_id,name,description,color)
             SELECT id,'Default','Example','#000' FROM namespaces WHERE id IN (5000000001,5000000003);
             UPDATE namespace_settings s SET default_compliance_framework_id=f.id
             FROM compliance_management_frameworks f WHERE f.namespace_id=s.namespace_id;
             SELECT count(default_compliance_framework_id) FROM namespace_settings;
             DELETE FROM compliance_management_frameworks WHERE namespace_id=5000000001;
             SELECT default_compliance_framework_id IS NULL FROM namespace_settings WHERE namespace_id=5000000001;
             DELETE FROM namespaces WHERE id=5000000003;
             SELECT count(*),count(*) FILTER (WHERE namespace_id=5000000003) FROM namespace_settings;
             SELECT count(*) FROM compliance_management_frameworks",
        ),
        "2\nt\n7|0\n0"
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn namespace_settings_rejects_invalid_409_rows_atomically() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 409).await?;
    for (values, state) in [
        ("'CI',now(),now()", "22023"),
        ("NULL,NULL,now()", "23502"),
        ("NULL,now(),NULL", "23502"),
    ] {
        sql(
            &db,
            &format!(
                "INSERT INTO namespaces(kind,path,name,jobs_to_be_done,created_at,updated_at)
                 VALUES('group','invalid','Invalid',{values})"
            ),
        );
        let before = database(&db);
        let Err(error) = apply_through(&db, 410).await else {
            anyhow::bail!("migration 410 accepted invalid namespace settings");
        };
        let Some(MigrateError::ExecuteMigration(sqlx::Error::Database(cause), 410)) =
            error.downcast_ref::<MigrateError>()
        else {
            return Err(error);
        };
        assert_eq!(cause.code().as_deref(), Some(state));
        assert!(
            database(&db) == before,
            "failed upgrade changed the database"
        );
        sql(&db, "DELETE FROM namespaces WHERE path='invalid'");
    }
    apply_through(&db, 410).await
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn group_archive_upgrade_from_410_preserves_settings_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 410).await?;
    sql(
        &db,
        "INSERT INTO namespaces(id,kind,path,name) OVERRIDING SYSTEM VALUE
         VALUES(5000000001,'group','team','Team');
         INSERT INTO namespaces(id,kind,path,name,parent_id,archived) OVERRIDING SYSTEM VALUE
         VALUES(5000000002,'group','child','Child',5000000001,true);
         UPDATE namespace_settings SET archived=(namespace_id=5000000001)",
    );
    let flags = || {
        sql(
            &db,
            "SELECT n.archived,s.archived,forge_group_archived(n.id)
             FROM namespaces n LEFT JOIN namespace_settings s ON s.namespace_id=n.id
             WHERE n.kind='group' ORDER BY n.id",
        )
    };
    assert_eq!(flags(), "f|t|f\nt|f|t");
    let history = || {
        sql(
            &db,
            "SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=410 ORDER BY version",
        )
    };
    let original = history();
    assert_eq!(original.lines().count(), 10);
    for _ in 0..2 {
        apply_through(&db, 411).await?;
        assert_eq!(history(), original);
        assert_eq!(flags(), "f|t|t\nt|f|t");
    }
    sql(
        &db,
        "UPDATE namespace_settings SET archived=false WHERE namespace_id=5000000001",
    );
    assert_eq!(flags(), "f|f|f\nt|f|f");
    sql(
        &db,
        "DELETE FROM namespace_settings WHERE namespace_id=5000000001",
    );
    assert_eq!(flags(), "f||t\nt|f|t");
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn namespace_details_upgrade_from_411_preserves_values_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 411).await?;
    sql(
        &db,
        "INSERT INTO accounts(username,token_digest) VALUES('alice',sha256('alice'::bytea));
         INSERT INTO namespaces(id,kind,path,name,description) OVERRIDING SYSTEM VALUE VALUES
             (5000000001,'group','plain','Plain',NULL),
             (5000000002,'group','empty','Empty',''),
             (5000000003,'group','team','Team','Before upgrade');
         UPDATE namespaces SET deletion_original_path=path,deletion_original_name=name,
             deletion_marked_at='2024-01-02 03:04:05.123456+05' WHERE id=5000000002",
    );
    let before = sql(
        &db,
        "SELECT jsonb_build_array(id,created_at,updated_at,description,deletion_marked_at)
         FROM namespaces ORDER BY id",
    );
    assert_eq!(before.lines().count(), 4);
    let history = || {
        sql(
            &db,
            "SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=411 ORDER BY version",
        )
    };
    let original = history();
    assert_eq!(original.lines().count(), 11);
    for _ in 0..2 {
        apply_through(&db, 412).await?;
        assert_eq!(history(), original);
        assert_eq!(
            sql(
                &db,
                "SELECT jsonb_build_array(namespace_id,created_at,updated_at,description,deletion_scheduled_at)
                 FROM namespace_details ORDER BY namespace_id",
            ),
            before
        );
    }
    let details = || {
        sql(
            &db,
            "SELECT d.description,d.description_html,d.cached_markdown_version,
                    d.state_metadata=jsonb_build_object('kept',true),d.deletion_scheduled_at IS NOT NULL,
                    d.deletion_scheduled_at IS NOT DISTINCT FROM n.deletion_marked_at
             FROM namespace_details d JOIN namespaces n ON n.id=d.namespace_id WHERE n.id=5000000003",
        )
    };
    sql(
        &db,
        "UPDATE namespace_details SET description='Edited',description_html='<p>Edited</p>',
             cached_markdown_version=7,state_metadata=jsonb_build_object('kept',true) WHERE namespace_id=5000000003;
         UPDATE namespaces SET deletion_original_path=path,deletion_original_name=name,
             deletion_marked_at=clock_timestamp(),deletion_marked_by='alice' WHERE id=5000000003",
    );
    assert_eq!(details(), "Edited|<p>Edited</p>|7|t|t|t");
    sql(
        &db,
        "UPDATE namespaces SET deletion_original_path=NULL,deletion_original_name=NULL,
             deletion_marked_at=NULL,deletion_marked_by=NULL WHERE id=5000000003",
    );
    assert_eq!(details(), "Edited|<p>Edited</p>|7|t|f|t");
    assert_eq!(
        sql(
            &db,
            "DELETE FROM namespaces WHERE id=5000000003;
             SELECT count(*),count(*) FILTER (WHERE namespace_id=5000000003) FROM namespace_details;
             SELECT version FROM _sqlx_migrations WHERE version=412 AND success",
        ),
        "3|0\n412"
    );
    Ok(())
}

fn seed_namespace_projects(db: &Postgres) {
    sql(
        db,
        "ALTER SEQUENCE namespaces_id_seq RESTART WITH 5000000001;
         INSERT INTO accounts(username,token_digest) VALUES('alice',sha256('alice'::bytea));
         INSERT INTO namespaces(kind,path,name) VALUES ('group','top','Top');
         INSERT INTO namespaces(kind,path,name,parent_id)
             SELECT 'group','sub','Sub',id FROM namespaces WHERE full_path='top';
         INSERT INTO projects(owner,path,name,ready) VALUES
             ('alice','demo','Personal',true),('top/sub','demo','Nested',true)",
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn project_namespaces_upgrade_from_412_preserves_identity_and_history() -> anyhow::Result<()>
{
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 412).await?;
    seed_namespace_projects(&db);
    let history = || {
        sql(
            &db,
            "SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=412 ORDER BY version",
        )
    };
    let original = history();
    assert_eq!(original.lines().count(), 12);
    let projects = sql(&db, "SELECT to_jsonb(p) FROM projects p ORDER BY id");
    assert_eq!(projects.lines().count(), 2);

    apply_through(&db, 413).await?;
    assert_eq!(history(), original);
    assert_eq!(
        sql(
            &db,
            "SELECT to_jsonb(p)-'project_namespace_id' FROM projects p ORDER BY id"
        ),
        projects
    );
    assert_eq!(
        sql(
            &db,
            "SELECT n.full_path,n.name FROM projects p
             JOIN namespaces n ON n.id=p.project_namespace_id
             JOIN namespaces a ON a.id=p.namespace_id AND n.parent_id=a.id
             JOIN namespace_routes r ON r.project_id=p.storage_id AND r.full_path=n.full_path
             WHERE n.id<>a.id AND n.path=p.path AND n.traversal_ids=a.traversal_ids||n.id
             ORDER BY n.full_path;
             SELECT version FROM _sqlx_migrations WHERE version=413 AND success",
        ),
        "alice/demo|Personal\ntop/sub/demo|Nested\n413"
    );
    let installed = database(&db);
    apply_through(&db, 413).await?;
    assert!(
        database(&db) == installed,
        "retry changed project IDs, data or history"
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn features_upgrade_from_413_preserves_gates_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 413).await?;
    assert_eq!(
        sql(
            &db,
            "SELECT to_regclass('public.features') IS NULL;
             ALTER SEQUENCE feature_gates_id_seq RESTART WITH 5000000001;
             INSERT INTO feature_gates(feature_key,key,value,created_at,updated_at)
             VALUES ('one','boolean','true',now(),now()),('two','actors',NULL,now(),now())
             RETURNING id",
        ),
        "t\n5000000001\n5000000002"
    );
    let baseline = || {
        sql(
            &db,
            "SELECT to_jsonb(g) FROM feature_gates g ORDER BY id;
             SELECT last_value,is_called FROM feature_gates_id_seq;
             SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=413 AND success ORDER BY version",
        )
    };
    let before = baseline();
    assert_eq!(before.lines().count(), 16);
    apply_through(&db, 414).await?;
    assert_eq!(baseline(), before);
    assert_eq!(
        sql(
            &db,
            "SELECT version FROM _sqlx_migrations WHERE version=414 AND success;
             SELECT count(*),pg_get_serial_sequence('public.features','id') FROM public.features;
             INSERT INTO features(key,created_at,updated_at) VALUES ('one',now(),now()) RETURNING id",
        ),
        "414\n0|public.features_id_seq\n1"
    );
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    for (values, state) in [
        ("NULL,'two',now(),now()", "23502"),
        ("2,NULL,now(),now()", "23502"),
        ("2,'two',NULL,now()", "23502"),
        ("2,'two',now(),NULL", "23502"),
        ("1,'two',now(),now()", "23505"),
        ("2,'one',now(),now()", "23505"),
    ] {
        let statement =
            format!("INSERT INTO features(id,key,created_at,updated_at) VALUES ({values})");
        let Err(sqlx::Error::Database(cause)) =
            sqlx::query(&statement).execute(&mut connection).await
        else {
            anyhow::bail!("expected SQLSTATE {state} for features row {values}");
        };
        assert_eq!(cause.code().as_deref(), Some(state));
    }
    connection.close().await?;
    let installed = database(&db);
    apply_through(&db, 414).await?;
    assert!(
        database(&db) == installed,
        "retry changed features, gates or history"
    );
    assert_eq!(
        sql(&db, "INSERT INTO features(key,created_at,updated_at) VALUES ('two',now(),now()) RETURNING id;
                  SELECT nextval('feature_gates_id_seq')"),
        "2\n5000000003"
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn issue_namespaces_upgrade_from_414_preserves_activity_and_history() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    apply_through(&db, 414).await?;
    seed_namespace_projects(&db);
    sql(
        &db,
        "INSERT INTO issues(project_id,iid,author,title)
         SELECT id,1,'alice',owner FROM projects",
    );
    let baseline = || {
        sql(
            &db,
            "SELECT to_jsonb(i)-'namespace_id' FROM issues i ORDER BY id;
             SELECT to_jsonb(p) FROM projects p ORDER BY id;
             SELECT to_jsonb(m) FROM _sqlx_migrations m WHERE version<=414 AND success ORDER BY version",
        )
    };
    let before = baseline();
    assert_eq!(before.lines().count(), 18);
    apply_through(&db, 415).await?;
    assert_eq!(
        sql(
            &db,
            "SELECT version FROM _sqlx_migrations WHERE version=415 AND success"
        ),
        "415"
    );
    assert_eq!(baseline(), before);
    assert_eq!(
        sql(
            &db,
            "SELECT n.full_path,i.iid FROM issues i
             JOIN projects p ON p.id=i.project_id AND p.storage_id=i.project_storage_id
             JOIN namespaces n ON n.id=i.namespace_id AND n.id=p.project_namespace_id
             WHERE n.id<>p.namespace_id AND n.id>4294967295 ORDER BY n.full_path;
             SELECT tgenabled FROM pg_trigger WHERE tgrelid='public.issues'::regclass
             AND tgname='project_issue_activity'",
        ),
        "alice/demo|1\ntop/sub/demo|1\nO"
    );
    let installed = database(&db);
    apply_through(&db, 415).await?;
    assert!(
        database(&db) == installed,
        "retry changed issue namespaces, activity or history"
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn installs_current_schema_on_an_empty_database() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    checked(db.forge().args(["create-user", "alice"]));
    check_new_project(&db);
    check_application_settings(&db);
    check_feature_gates(&db);
    let expected: Vec<_> = gitcrab_schema::migrator()
        .iter()
        .filter(|m| m.migration_type.is_up_migration())
        .map(|m| (m.version, true, m.checksum.to_vec()))
        .collect();
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    let actual: Vec<(i64, bool, Vec<u8>)> =
        sqlx::query_as("SELECT version, success, checksum FROM _sqlx_migrations ORDER BY version")
            .fetch_all(&mut connection)
            .await?;
    assert_eq!(actual, expected);
    assert_eq!(
        sql(
            &db,
            "SELECT c.singleton,c.keep_latest_artifact,c.default_artifacts_expire_in,
                    i.singleton,i.signup_enabled,i.can_create_group,i.top_level_group_creation_enabled,
                    i.default_projects_limit,i.minimum_password_length,i.deletion_adjourned_period,
                    i.default_syntax_highlighting_theme
             FROM ci_artifact_settings c CROSS JOIN instance_settings i",
        ),
        "t|t|30 days|t|t|t|t|100000|8|30|1"
    );
    let before = database(&db);
    gitcrab_schema::migrator().run(&mut connection).await?;
    connection.close().await?;
    assert!(
        database(&db) == before,
        "repeat migration changed the target"
    );
    Ok(())
}
