//! Decides whether a command may change the target schema before it runs.

use anyhow::{Context, Result, bail, ensure};
use gitcrab_schema::{Migrate, Migrator};
use sqlx::{PgConnection, PgPool};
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
            // SQLx creates its ledger before running migration 1. Its transaction
            // cannot undo that write if an existing CE table conflicts.
            let mut conn = db.acquire().await?;
            let foreign: bool = sqlx::query_scalar(
                "SELECT to_regclass('_sqlx_migrations') IS NULL AND
                 (to_regclass('projects') IS NOT NULL OR to_regclass('accounts') IS NOT NULL
                  OR to_regclass('members') IS NOT NULL)",
            )
            .fetch_one(&mut *conn)
            .await?;
            ensure!(
                !foreign,
                "not a GitCrab database: existing tables conflict with initial migration"
            );
            Ok(MIGRATOR.run(&mut *conn).await?)
        }
        Access::RequireCurrent => require_current(db).await,
        Access::Unmanaged => Ok(()),
    }
}

async fn require_current(db: &PgPool) -> Result<()> {
    let mut conn = db.acquire().await?;
    let initialized: bool =
        sqlx::query_scalar("SELECT to_regclass('_sqlx_migrations') IS NOT NULL")
            .fetch_one(&mut *conn)
            .await?;
    ensure!(
        initialized,
        "the target database has no GitCrab schema; this read-only command will not create one. \
         Create the target owner with create-user or restore a backup first"
    );
    const DENIED: &str =
        "read the target schema version; a read-only role needs SELECT on _sqlx_migrations";
    if let Some(version) = conn.dirty_version().await.context(DENIED)? {
        bail!(
            "migration {version} failed on the target database; repair it before a read-only command"
        );
    }
    let applied = conn
        .list_applied_migrations()
        .await
        .context(DENIED)?
        .into_iter()
        .map(|migration| (migration.version, migration.checksum))
        .collect::<BTreeMap<_, _>>();
    let known = MIGRATOR
        .iter()
        .filter(|migration| !migration.migration_type.is_down_migration())
        .map(|migration| (migration.version, &migration.checksum))
        .collect::<BTreeMap<_, _>>();
    if let Some(version) = applied.keys().find(|version| !known.contains_key(version)) {
        bail!(
            "the target schema has unknown migration {version}; use the GitCrab version that applied it"
        );
    }
    let pending = known
        .keys()
        .filter(|version| !applied.contains_key(version))
        .count();
    ensure!(
        pending == 0,
        "the target schema is missing {pending} migrations; this read-only command will not apply them. \
         Back up the target and start this GitCrab version once, or use a restored copy"
    );
    if let Some((version, _)) = known
        .iter()
        .find(|(version, checksum)| applied[version] != ***checksum)
    {
        bail!("migration {version} on the target database differs from this GitCrab version");
    }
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
