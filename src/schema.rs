//! Decides whether a command may change the target schema before it runs.

use anyhow::{Context, Result, bail, ensure};
use gitcrab_schema::{Migrate, Migrator};
use sqlx::{Connection, PgConnection, PgPool};
use sqlx_core::migrate::{MigrateError, Migration};
use std::collections::BTreeMap;

static MIGRATOR: Migrator = gitcrab_schema::migrator();
const ISSUE_PROJECTS: i64 = 408;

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
            // SQLx applies each migration under a savepoint inside this transaction.
            let mut tx = conn.begin().await?;
            let ledger = has_public_ledger(&mut tx).await?;
            let mut pending = up_migrations(MIGRATOR.iter())?;
            let latest = if ledger {
                check_applied(&mut tx, &mut pending).await?
            } else {
                None
            };
            if latest.is_none() {
                let bigint_projects: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM pg_catalog.pg_attribute
                     WHERE attrelid=pg_catalog.to_regclass('public.projects') AND attname='id'
                       AND attnum>0 AND NOT attisdropped AND atttypid='pg_catalog.int8'::regtype)",
                )
                .fetch_one(&mut *tx)
                .await?;
                ensure!(
                    !bigint_projects,
                    "incompatible schema: projects.id is bigint, GitCrab requires UUID storage_id and a verified migration history"
                );
                ensure!(
                    empty_schema(&mut tx).await?,
                    "incompatible schema: GitCrab baseline requires an empty schema"
                );
                if !ledger {
                    tx.ensure_migrations_table().await?;
                }
            }
            if let (Some(last), Some(&first)) = (latest, pending.keys().next()) {
                ensure!(
                    first > last,
                    "non-contiguous migration history: missing migration {first} before {last}"
                );
            }
            if latest.is_some() {
                require_identity_view(&mut tx, "project").await?;
            }
            if latest.is_some_and(|version| version >= ISSUE_PROJECTS) {
                require_identity_view(&mut tx, "issue").await?;
            }
            for migration in pending.into_values() {
                tx.apply(migration).await?;
                if migration.version == ISSUE_PROJECTS {
                    require_identity_view(&mut tx, "issue").await?;
                }
            }
            tx.commit().await?;
            conn.unlock().await?;
            Ok(())
        }
        Access::RequireCurrent => require_current(db).await,
        Access::Unmanaged => Ok(()),
    }
}

async fn has_public_ledger(conn: &mut PgConnection) -> Result<bool> {
    // SQLx uses an unqualified ledger name, while the baseline targets public.
    let (public, same_ledger, exists): (bool, bool, bool) = sqlx::query_as(
        "SELECT pg_catalog.current_schema() IS NOT DISTINCT FROM 'public',
                pg_catalog.to_regclass('_sqlx_migrations') IS NOT DISTINCT FROM
                    pg_catalog.to_regclass('public._sqlx_migrations'),
                pg_catalog.to_regclass('public._sqlx_migrations') IS NOT NULL",
    )
    .fetch_one(conn)
    .await?;
    ensure!(
        public,
        "incompatible schema: GitCrab requires public as the current schema"
    );
    ensure!(
        same_ledger,
        "incompatible schema: SQLx migration history must resolve to public"
    );
    Ok(exists)
}

async fn require_identity_view(conn: &mut PgConnection, entity: &str) -> Result<()> {
    // Dependencies cover the entire view. Compare its deparsed projection too, so swapped
    // columns and row filters are detected even on empty tables.
    let valid: bool = sqlx::query_scalar(
        "WITH cols(src,dst,kind) AS (
             SELECT * FROM (VALUES
                    ('id','api_id','int8'), ('storage_id','id','uuid'),
                    ('path','name','varchar'), ('name','display_name','varchar'),
                    ('owner','owner','text'), ('ready','ready','bool')
             ) AS projects WHERE $1 = 'projects'
             UNION ALL
             SELECT * FROM (VALUES
                    ('id','id','int8'), ('project_storage_id','project_id','uuid'), ('iid','iid','int8')
             ) AS issues WHERE $1 = 'issues'
         ), projection AS (
             SELECT 'SELECT ' || pg_catalog.string_agg(
                 CASE WHEN cols.src <> cols.dst THEN pg_catalog.format('%I AS %I',cols.src,cols.dst)
                      ELSE pg_catalog.quote_ident(a.attname) END, ', ' ORDER BY a.attnum
             ) AS fields, count(*) AS width
             FROM pg_catalog.pg_attribute a LEFT JOIN cols ON cols.dst = a.attname
             WHERE a.attrelid = pg_catalog.to_regclass('public.forge_' || $1)
               AND a.attnum > 0 AND NOT a.attisdropped
         )
         SELECT count(*) = (SELECT count(*) FROM cols) AND (
             SELECT ($1 <> 'issues' OR width = 22) AND pg_catalog.regexp_replace(
                 pg_catalog.btrim(pg_catalog.pg_get_viewdef(
                     pg_catalog.to_regclass('public.forge_' || $1), true)),
                 '[[:space:]]+((public[.])?' || $1 || '[.])?', ' ', 'g'
             ) IN (fields || ' FROM ' || $1 || ';', fields || ' FROM public.' || $1 || ';')
             FROM projection
         )
         FROM cols
         JOIN pg_catalog.pg_attribute p ON p.attrelid = pg_catalog.to_regclass('public.' || $1)
              AND p.attname = cols.src AND p.atttypid = cols.kind::regtype
         JOIN pg_catalog.pg_attribute f ON f.attrelid = pg_catalog.to_regclass('public.forge_' || $1)
              AND f.attname = cols.dst AND f.atttypid = p.atttypid
         JOIN pg_catalog.pg_class v ON v.oid = f.attrelid AND v.relkind = 'v'
         WHERE (SELECT option_value::boolean FROM pg_catalog.pg_options_to_table(v.reloptions)
                WHERE option_name = 'security_invoker')
           AND pg_catalog.pg_column_is_updatable(f.attrelid, f.attnum, false)
           AND ($1 <> 'issues' OR EXISTS (
               SELECT FROM pg_catalog.pg_attribute a
               WHERE a.attrelid = p.attrelid AND a.attname = 'project_id'
                 AND a.atttypid = 'pg_catalog.int8'::regtype AND a.attnotnull AND NOT a.attisdropped
           ))
           AND ($1 <> 'projects' OR p.attname <> 'id' OR (
               pg_catalog.pg_get_serial_sequence('public.projects', p.attname) = 'public.projects_id_seq'
               AND EXISTS (
                   SELECT FROM pg_catalog.pg_attrdef a
                   WHERE a.adrelid = p.attrelid AND a.adnum = p.attnum
                     AND pg_catalog.pg_get_expr(a.adbin,a.adrelid) = 'nextval(''projects_id_seq''::regclass)'
               )
           ))
           AND EXISTS (
               SELECT FROM pg_catalog.pg_rewrite r
               JOIN pg_catalog.pg_depend d ON d.classid = 'pg_catalog.pg_rewrite'::regclass
                    AND d.objid = r.oid AND d.refclassid = 'pg_catalog.pg_class'::regclass
               WHERE r.ev_class = v.oid AND d.refobjid = p.attrelid AND d.refobjsubid = p.attnum
           )",
    )
    .bind(format!("{entity}s"))
    .fetch_one(conn)
    .await?;
    ensure!(
        valid,
        "incompatible schema: GitCrab {entity} identity mapping is missing or invalid"
    );
    Ok(())
}

async fn empty_schema(conn: &mut PgConnection) -> Result<bool, sqlx::Error> {
    // Namespace dependencies include standalone types and routines as well as relations.
    sqlx::query_scalar(
        "SELECT NOT EXISTS (
            SELECT FROM pg_catalog.pg_depend d
            JOIN pg_catalog.pg_namespace n ON n.oid = d.refobjid
            WHERE d.refclassid = 'pg_catalog.pg_namespace'::regclass
              AND n.nspname = 'public'
              AND d.classid <> 'pg_catalog.pg_extension'::regclass
              AND (d.classid <> 'pg_catalog.pg_class'::regclass
                   OR d.objid IS DISTINCT FROM pg_catalog.to_regclass('public._sqlx_migrations'))
              AND NOT EXISTS (
                  SELECT FROM pg_catalog.pg_depend e
                  WHERE e.classid = d.classid AND e.objid = d.objid AND e.deptype = 'e'
              )
        )",
    )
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
) -> Result<Option<i64>, MigrateError> {
    if let Some(version) = conn.dirty_version().await? {
        return Err(MigrateError::Dirty(version));
    }
    let mut mismatch = None;
    let applied = conn.list_applied_migrations().await?;
    let latest = applied.last().map(|migration| migration.version);
    for applied in applied {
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
    Ok(latest)
}

async fn require_current(db: &PgPool) -> Result<()> {
    let mut conn = db.acquire().await?;
    ensure!(
        has_public_ledger(&mut conn).await?,
        "the target database has no GitCrab schema; this read-only command will not create one. \
         Create the target owner with create-user or restore a backup first"
    );
    const DENIED: &str =
        "read the target schema version; a read-only role needs SELECT on _sqlx_migrations";
    let mut pending = up_migrations(MIGRATOR.iter())?;
    let pending = match check_applied(&mut conn, &mut pending).await {
        Ok(_) => pending.len(),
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
    require_identity_view(&mut conn, "project").await?;
    require_identity_view(&mut conn, "issue").await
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
fn embedded_up_migrations_start_with_fresh_baseline() {
    let versions: Vec<_> = MIGRATOR
        .iter()
        .filter(|migration| migration.migration_type.is_up_migration())
        .map(|migration| migration.version)
        .collect();
    assert!(versions.starts_with(&[401, 402, 403, 404]));
    assert!(versions.windows(2).all(|pair| pair[0] < pair[1]));
}

#[test]
fn rejects_duplicate_up_migrations() -> Result<()> {
    let migrations = up_migrations(MIGRATOR.iter())?;
    let duplicate = migrations.values().next().context("missing up migration")?;
    let expected = format!("duplicate embedded migration version {}", duplicate.version);
    assert!(
        up_migrations(MIGRATOR.iter().chain([*duplicate]))
            .is_err_and(|error| error.to_string() == expected)
    );
    Ok(())
}
