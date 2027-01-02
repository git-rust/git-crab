use super::{App, WebResult, groups, internal, lock, restore, state_for_update};
use sqlx::PgConnection;
use std::{io::ErrorKind, time::Duration};
use uuid::Uuid;

const DUE: &str = "deletion_marked_at IS NOT NULL AND ready AND
    (purge_requested OR (deletion_marked_at AT TIME ZONE 'UTC')::date
        <= (now() AT TIME ZONE 'UTC')::date - forge_deletion_days())";

// Both callers hold the project state guards and the namespace advisory lock.
// The storage queue and removal of API data become visible in the same commit.
pub(crate) async fn purge_projects(conn: &mut PgConnection, projects: &[Uuid]) -> WebResult<()> {
    // Wiki and LFS data live inside the project directory. Each snippet,
    // however, has a sibling repository with an independent UUID.
    sqlx::query(
        "INSERT INTO pending_repository_removals(project_id)
        SELECT s.repo_id FROM snippets s JOIN forge_projects p ON p.api_id=s.project_id
        WHERE p.id=ANY($1)
        ON CONFLICT DO NOTHING",
    )
    .bind(projects)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    // The source FK can fire before the target's MR cascade removes the link.
    sqlx::query(
        "DELETE FROM review_sources s USING reviews r
        WHERE r.id=s.review_id AND s.source_project_id=ANY($1) AND r.project_id=ANY($1)",
    )
    .bind(projects)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    // Keep an MR in a surviving upstream project detached. Dropping its source
    // record would silently reattach the MR to a branch in the upstream repo.
    sqlx::query(
        "UPDATE review_sources s SET detached=true,source_project_id=r.project_id
        FROM reviews r WHERE r.id=s.review_id AND s.source_project_id=ANY($1)
            AND NOT (r.project_id=ANY($1))",
    )
    .bind(projects)
    .execute(&mut *conn)
    .await
    .map_err(internal)?;
    sqlx::query(
        "WITH removed AS (DELETE FROM forge_projects WHERE id=ANY($1) RETURNING id)
        INSERT INTO pending_repository_removals(project_id) SELECT id FROM removed",
    )
    .bind(projects)
    .execute(conn)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn remove_if_due(app: &App, id: Uuid) -> WebResult<()> {
    let _guard = lock(app, id, true).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    let Some(state) = state_for_update(&mut tx, id).await? else {
        return Ok(());
    };
    // A restore, a new deletion mark or a change to the retention setting
    // may have happened between the scan and acquiring the locks.
    let due: bool = sqlx::query_scalar(&format!("SELECT {DUE} FROM forge_projects WHERE id=$1"))
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    if !due {
        return Ok(());
    }
    let active: Option<bool> =
        sqlx::query_scalar("SELECT NOT blocked FROM accounts WHERE username=$1 FOR SHARE")
            .bind(&state.deletion_marked_by)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
    let still_owner: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM project_access
        WHERE id=$1 AND actor=$2 AND role='owner')",
    )
    .bind(id)
    .bind(&state.deletion_marked_by)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    if active == Some(true) && still_owner {
        purge_projects(&mut tx, &[id]).await?;
    } else {
        restore(&mut tx, id, state).await?;
    }
    tx.commit().await.map_err(internal)
}

async fn sweep(app: &App) -> WebResult<()> {
    let projects: Vec<Uuid> = sqlx::query_scalar(&format!(
        "SELECT id FROM forge_projects WHERE {DUE}
        ORDER BY purge_requested DESC,deletion_marked_at LIMIT 32"
    ))
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    for id in projects {
        if let Err(e) = remove_if_due(app, id).await {
            eprintln!("Project removal deferred for {id}: {}", e.1);
        }
    }
    let queued: Vec<Uuid> = sqlx::query_scalar(
        "SELECT q.project_id FROM pending_repository_removals q
        WHERE NOT EXISTS(SELECT FROM forge_projects WHERE id=q.project_id)
        AND NOT EXISTS(SELECT FROM snippets WHERE repo_id=q.project_id)
        ORDER BY queued_at LIMIT 64",
    )
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    for id in queued {
        // Never derive a filesystem path from a user-controlled slug. A new
        // project may already have claimed it before this worker runs.
        let path = app.repos.join(format!("{id}.git"));
        if let Err(e) = tokio::fs::remove_dir_all(path).await
            && e.kind() != ErrorKind::NotFound
        {
            eprintln!("Repository cleanup deferred for {id}: {e}");
            sqlx::query("UPDATE pending_repository_removals SET queued_at=clock_timestamp() WHERE project_id=$1")
                .bind(id).execute(&app.db).await.map_err(internal)?;
            continue;
        }
        sqlx::query("DELETE FROM pending_repository_removals WHERE project_id=$1")
            .bind(id)
            .execute(&app.db)
            .await
            .map_err(internal)?;
    }
    Ok(())
}

pub(crate) async fn worker(app: App) {
    loop {
        let mut healthy = true;
        if let Err(e) = groups::purge_due(&app).await {
            healthy = false;
            eprintln!("Group removal deferred: {}", e.1);
        }
        if let Err(e) = sweep(&app).await {
            healthy = false;
            eprintln!("Project removal deferred: {}", e.1);
        }
        app.probe.workers.removal.record(healthy);
        tokio::time::sleep(Duration::from_secs(5)).await;
    }
}
