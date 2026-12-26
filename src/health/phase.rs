//! Maintenance is deliberately observable without acquiring the maintenance
//! lease, running migrations or opening the repository tree.
use anyhow::{Result, ensure};
use serde_json::json;
use sqlx::PgPool;
use uuid::Uuid;

pub(crate) async fn report(db: &PgPool) -> Result<()> {
    let mut tx = db.begin().await?;
    sqlx::raw_sql(
        "SET TRANSACTION READ ONLY; SET LOCAL statement_timeout='750ms'; SET LOCAL search_path=pg_catalog"
    ).execute(&mut *tx).await?;
    let authorized: bool = sqlx::query_scalar(
        "SELECT pg_has_role(datdba,'USAGE') OR pg_has_role('pg_read_all_stats','USAGE')
         FROM pg_database WHERE datname=current_database()",
    )
    .fetch_one(&mut *tx)
    .await?;
    ensure!(
        authorized,
        "worker-status requires database operator access"
    );

    // application_name is client-controlled. Only recognize fixed names on
    // sessions holding our exact bigint lease in the target database.
    let lease: Option<String> = sqlx::query_scalar(
        "SELECT CASE WHEN l.mode='ShareLock' THEN 'serving'
          ELSE CASE a.application_name
            WHEN 'gitcrab:backup' THEN 'backup'
            WHEN 'gitcrab:restore' THEN 'restore'
            WHEN 'gitcrab:import' THEN 'import'
            WHEN 'gitcrab:key-rotation' THEN 'key-rotation'
            WHEN 'gitcrab:freeze' THEN 'freeze'
            WHEN 'gitcrab:verify' THEN 'verify'
            WHEN 'gitcrab:validate' THEN 'validate'
            WHEN 'gitcrab:effects' THEN 'effects'
            WHEN 'gitcrab:resume' THEN 'resume'
            ELSE 'unknown' END END
         FROM pg_locks l JOIN pg_stat_activity a USING(pid)
         WHERE l.locktype='advisory' AND l.granted AND l.objsubid=1
           AND l.classid::bigint=($1::bigint>>32) AND l.objid::bigint=($1::bigint & 4294967295)
           AND a.datname=current_database() AND a.datid=l.database
           AND (l.mode='ExclusiveLock' OR (l.mode='ShareLock' AND a.application_name='gitcrab:serve'))
         LIMIT 1",
    ).bind(crate::backup::MAINTENANCE_KEY).fetch_optional(&mut *tx).await?;

    // A restore may be mid-DDL in a new, empty database. Never wait for its
    // transaction to commit or infer a completed restore from a missing lease.
    let checkpoint: Option<Uuid> = if lease.as_deref() != Some("restore")
        && crate::schema::has_column(&mut tx, "public.forge_cutover", "checkpoint").await?
    {
        sqlx::query_scalar("SELECT checkpoint FROM public.forge_cutover LIMIT 1")
            .fetch_optional(&mut *tx)
            .await?
    } else {
        None
    };
    tx.rollback().await?;
    let phase = lease.as_deref().unwrap_or(if checkpoint.is_some() {
        "frozen"
    } else {
        "stopped"
    });
    println!(
        "{}",
        json!({
            "sampled_at_unix_seconds":chrono::Utc::now().timestamp(),
            "phase":phase, "checkpoint":checkpoint,
            "workers_paused":!matches!(phase, "serving" | "stopped" | "unknown"),
        })
    );
    Ok(())
}
