use super::{Postgres, checked, database, rejected, sql};
use sqlx::{Connection, PgConnection};
use sqlx_core::migrate::{Migrate, Migration, MigrationType};

async fn populate_383(db: &Postgres) -> anyhow::Result<()> {
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version <= 383);
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    older.run(&mut connection).await?;
    connection.close().await?;
    sql(
        db,
        "INSERT INTO accounts(username,token_digest) VALUES('owner',sha256('owner'::bytea));
         INSERT INTO projects(id,name,owner,ready) VALUES(gen_random_uuid(),'existing','owner',true)",
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn rejects_foreign_388_before_applying_pending_migrations() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    populate_383(&db).await?;

    // 7ed5876d, migrations/0388_ci_skip_branch_pipelines_for_mrs.sql
    let foreign = Migration::new(
        388,
        "ci skip branch pipelines for mrs".into(),
        MigrationType::Simple,
        "ALTER TABLE projects ADD COLUMN ci_skip_branch_pipelines_for_mrs boolean NOT NULL DEFAULT false;\n".into(),
        false,
    );
    let mut connection = PgConnection::connect(db.dsn.as_str()).await?;
    connection.apply(&foreign).await?;
    connection.close().await?;
    sql(
        &db,
        "UPDATE projects SET ci_skip_branch_pipelines_for_mrs=true",
    );
    let before = database(&db);
    for _ in 0..2 {
        let output = db.forge().args(["create-user", "alice"]).output()?;
        assert_eq!(
            sql(
                &db,
                "SELECT version FROM _sqlx_migrations WHERE version > 383 ORDER BY version"
            ),
            "388"
        );
        assert!(database(&db) == before, "create-user changed the target");
        rejected(&output, "migration 388");
        assert!(String::from_utf8_lossy(&output.stderr).contains("modified"));
    }
    Ok(())
}

fn migrate_and_check_new_project(db: &Postgres) {
    checked(db.forge().args(["create-user", "alice"]));
    assert_eq!(
        sql(db, "SELECT count(*) FROM _sqlx_migrations WHERE success"),
        gitcrab_schema::migrator().migrations.len().to_string()
    );
    assert_eq!(
        sql(
            db,
            "INSERT INTO projects(id,name,owner,ready) VALUES(gen_random_uuid(),'new','alice',true)
             RETURNING remove_source_branch_after_merge,skip_branch_pipelines_for_mrs,group_runners_enabled",
        ),
        "t|f|t"
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn upgrades_populated_383_preserving_existing_project_defaults() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    populate_383(&db).await?;
    migrate_and_check_new_project(&db);
    assert_eq!(
        sql(
            &db,
            "SELECT remove_source_branch_after_merge,skip_branch_pipelines_for_mrs,group_runners_enabled
             FROM projects WHERE name='existing' AND owner='owner' AND ready",
        ),
        "f|f|t"
    );
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn installs_current_schema_on_an_empty_database() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    migrate_and_check_new_project(&db);
    Ok(())
}
