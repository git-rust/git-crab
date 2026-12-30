//! Decides whether a command may change the target schema before it runs.

use anyhow::{Context, Result, bail, ensure};
use gitcrab_schema::{Migrate, Migrator};
use sqlx::{PgConnection, PgPool};
use sqlx_core::migrate::{MigrateError, Migration};
use std::collections::BTreeMap;

static MIGRATOR: Migrator = gitcrab_schema::migrator();

/// What a command expects from the schema of its target database.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Access {
    /// Apply pending migrations before running.
    Migrate,
    /// Leave the database untouched and refuse a schema from another version.
    RequireCurrent,
    /// The command opens no database or manages the schema itself.
    Unmanaged,
}

pub(crate) async fn prepare(db: &PgPool, access: Access) -> Result<()> {
    match access {
        Access::Migrate => {
            let mut conn = db.acquire().await?;
            conn.close_on_drop();
            conn.lock().await?;
            // SQLx creates its ledger before migration 1 can reject CE's projects table.
            let bigint_projects: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM pg_catalog.pg_attribute
                 WHERE attrelid=pg_catalog.to_regclass('projects') AND attname='id'
                   AND attnum>0 AND NOT attisdropped AND atttypid='pg_catalog.int8'::regtype)",
            )
            .fetch_one(&mut *conn)
            .await?;
            ensure!(
                !bigint_projects,
                "incompatible schema: projects.id is bigint, GitCrab requires UUID"
            );
            let mut pending = up_migrations(MIGRATOR.iter())?;
            if !has_ledger(&mut conn).await? {
                conn.ensure_migrations_table().await?;
            }
            // Migrator::run can fill an earlier gap before detecting a later checksum mismatch.
            check_applied(&mut conn, &mut pending).await?;
            for migration in pending.into_values() {
                conn.apply(migration).await?;
            }
            conn.unlock().await?;
            Ok(())
        }
        Access::RequireCurrent => require_current(db).await,
        Access::Unmanaged => Ok(()),
    }
}

async fn has_ledger(conn: &mut PgConnection) -> Result<bool, sqlx::Error> {
    sqlx::query_scalar("SELECT to_regclass('_sqlx_migrations') IS NOT NULL")
        .fetch_one(conn)
        .await
}

fn up_migrations<'a>(
    migrations: impl Iterator<Item = &'a Migration>,
) -> Result<BTreeMap<i64, &'a Migration>> {
    let mut pending = BTreeMap::new();
    for migration in migrations.filter(|migration| migration.migration_type.is_up_migration()) {
        let version = migration.version;
        ensure!(
            pending.insert(version, migration).is_none(),
            "duplicate embedded migration version {version}"
        );
    }
    Ok(pending)
}

async fn check_applied(
    conn: &mut PgConnection,
    pending: &mut BTreeMap<i64, &Migration>,
) -> Result<(), MigrateError> {
    if let Some(version) = conn.dirty_version().await? {
        return Err(MigrateError::Dirty(version));
    }
    let mut mismatch = None;
    for applied in conn.list_applied_migrations().await? {
        let expected = pending
            .remove(&applied.version)
            .ok_or(MigrateError::VersionMissing(applied.version))?;
        if expected.checksum != applied.checksum && mismatch.is_none() {
            mismatch = Some(applied.version);
        }
    }
    if let Some(version) = mismatch {
        return Err(MigrateError::VersionMismatch(version));
    }
    Ok(())
}

async fn require_current(db: &PgPool) -> Result<()> {
    let mut conn = db.acquire().await?;
    ensure!(
        has_ledger(&mut conn).await?,
        "the target database has no GitCrab schema; this read-only command will not create one. \
         Create the target owner with create-user or restore a backup first"
    );
    const DENIED: &str =
        "read the target schema version; a read-only role needs SELECT on _sqlx_migrations";
    let mut pending = up_migrations(MIGRATOR.iter())?;
    let pending = match check_applied(&mut conn, &mut pending).await {
        Ok(()) => pending.len(),
        Err(MigrateError::Dirty(version)) => bail!(
            "migration {version} failed on the target database; repair it before a read-only command"
        ),
        Err(MigrateError::VersionMissing(version)) => bail!(
            "the target schema has unknown migration {version}; use the GitCrab version that applied it"
        ),
        Err(MigrateError::VersionMismatch(version)) => {
            bail!("migration {version} on the target database differs from this GitCrab version");
        }
        Err(error) => return Err(error).context(DENIED),
    };
    ensure!(
        pending == 0,
        "the target schema is missing {pending} migrations; this read-only command will not apply them. \
         Back up the target and start this GitCrab version once, or use a restored copy"
    );
    Ok(())
}

/// Whether the current schema has a column. The table itself may be absent.
pub(crate) async fn has_column(db: &mut PgConnection, table: &str, column: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM pg_attribute WHERE attrelid=to_regclass($1) AND attname=$2
         AND attnum>0 AND NOT attisdropped)",
    )
    .bind(table)
    .bind(column)
    .fetch_one(db)
    .await?)
}

#[test]
fn rejects_duplicate_up_migrations() -> Result<()> {
    up_migrations(MIGRATOR.iter())?;
    let duplicate = MIGRATOR.iter().filter(|migration| migration.version == 388);
    assert!(
        up_migrations(MIGRATOR.iter().chain(duplicate))
            .is_err_and(|error| error.to_string() == "duplicate embedded migration version 388")
    );
    Ok(())
}
