use crate::access::{WebError, WebResult, internal};
use axum::http::StatusCode;
use serde::Deserialize;
use sqlx::PgConnection;

// Keep an omitted edit distinct from clearing the expiration with JSON null.
pub(crate) type Expiry = Option<Option<chrono::NaiveDate>>;
pub(crate) fn expiry<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Expiry, D::Error> {
    Option::<chrono::NaiveDate>::deserialize(d).map(Some)
}
pub(crate) async fn validate_expiry(conn: &mut PgConnection, expiry: Expiry) -> WebResult<()> {
    if let Some(Some(date)) = expiry {
        let valid: bool = sqlx::query_scalar(
            "SELECT $1::date >= (statement_timestamp() AT TIME ZONE 'UTC')::date",
        )
        .bind(date)
        .fetch_one(conn)
        .await
        .map_err(internal)?;
        if !valid {
            return Err(WebError(
                StatusCode::BAD_REQUEST,
                "Membership expiration cannot be in the past",
            ));
        }
    }
    Ok(())
}

/// One small transaction shares the membership writers' advisory lock. API and
/// Git checks observe expiry immediately, independently of this maintenance.
async fn prune_batch(db: &sqlx::PgPool) -> Result<u64, sqlx::Error> {
    let mut tx = db.begin().await?;
    sqlx::query("SELECT pg_advisory_xact_lock(734902,1)")
        .execute(&mut *tx)
        .await?;
    let mut total = 0;
    for (table, scope) in [("members", "project_id"), ("group_members", "namespace_id")] {
        total+=sqlx::query(&format!(
            "WITH expired AS (SELECT {scope},username FROM {table}
             WHERE expires_at <= (statement_timestamp() AT TIME ZONE 'UTC')::date
             ORDER BY expires_at,{scope},username LIMIT 128 FOR UPDATE)
             DELETE FROM {table} m USING expired e WHERE m.{scope}=e.{scope} AND m.username=e.username"
        )).execute(&mut *tx).await?.rows_affected();
    }
    for links in ["project_group_links", "group_group_links"] {
        total += sqlx::query(&format!(
            "DELETE FROM {links} WHERE id IN (
                SELECT id FROM {links}
                WHERE expires_at <= (statement_timestamp() AT TIME ZONE 'UTC')::date
                ORDER BY expires_at,id LIMIT 128 FOR UPDATE)"
        ))
        .execute(&mut *tx)
        .await?
        .rows_affected();
    }
    tx.commit().await?;
    Ok(total)
}

pub(crate) async fn prune(db: &sqlx::PgPool) -> Result<u64, sqlx::Error> {
    let mut total = 0;
    loop {
        let count = prune_batch(db).await?;
        total += count;
        if count < 128 {
            return Ok(total);
        }
        tokio::task::yield_now().await;
    }
}

pub(crate) async fn worker(db: sqlx::PgPool) {
    loop {
        if let Err(error) = prune(&db).await {
            eprintln!("membership expiration cleanup failed: {error}");
        }
        tokio::time::sleep(std::time::Duration::from_secs(60)).await;
    }
}
