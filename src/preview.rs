//! Keeps previews free of durable changes that a transaction rollback cannot undo.

use anyhow::{Context, Result, ensure};
use sqlx::PgConnection;
use std::path::Path;
use tempfile::TempDir;

/// Create scratch space outside every protected directory. Expects canonical paths.
/// An interrupted preview can then leave nothing behind in the repository storage.
pub(crate) fn workspace(protected: &[&Path]) -> Result<TempDir> {
    let temporary = std::env::temp_dir().canonicalize()?;
    ensure!(
        !protected.iter().any(|path| temporary.starts_with(path)),
        "TMPDIR must be outside the source and repository storage"
    );
    Ok(tempfile::Builder::new()
        .prefix("forge-preview-")
        .tempdir_in(temporary)?)
}

/// Give this transaction its own copy of the ID sequences owned by `tables`.
///
/// PostgreSQL never rolls back `nextval`, but it does roll back `ALTER SEQUENCE ... RESTART`.
/// The table lock keeps concurrent inserts from taking the same IDs until the preview ends.
/// Call this after every lock that the real import takes before it inserts into `tables`.
pub(crate) async fn isolate_sequences(
    tx: &mut PgConnection,
    tables: &[&'static str],
) -> Result<()> {
    // Issue imports write ordinary notes before design notes. Keep the same lock
    // order and exclude both writers before sampling their shared sequence.
    for table in tables {
        sqlx::query(&format!("LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE"))
            .execute(&mut *tx)
            .await?;
    }
    for table in tables {
        let sequences: Vec<String> = sqlx::query_scalar(
            "SELECT s.oid::regclass::text FROM pg_depend d
             JOIN pg_class s ON s.oid=d.objid AND s.relkind='S'
             WHERE d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass
               AND d.refobjid=$1::regclass AND d.deptype IN ('a','i')",
        )
        .bind(table)
        .fetch_all(&mut *tx)
        .await?;
        for sequence in sequences {
            let (last, called): (i64, bool) =
                sqlx::query_as(&format!("SELECT last_value,is_called FROM {sequence}"))
                    .fetch_one(&mut *tx)
                    .await?;
            let next = last
                .checked_add(i64::from(called))
                .with_context(|| format!("sequence {sequence} is exhausted"))?;
            sqlx::query(&format!("ALTER SEQUENCE {sequence} RESTART WITH {next}"))
                .execute(&mut *tx)
                .await?;
        }
    }
    Ok(())
}
