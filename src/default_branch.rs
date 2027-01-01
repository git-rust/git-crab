use crate::{
    App,
    access::{WebResult, internal},
    repository::Repo,
};
use sqlx::{PgPool, Postgres, Transaction};
use std::{
    fs::File,
    path::{Path, PathBuf},
};
use uuid::Uuid;

const PENDING: &str = "forge-default-branch-pending";

pub(crate) fn awaiting_repair(path: &Path) -> std::io::Result<bool> {
    path.join(PENDING).try_exists()
}

pub(crate) async fn lock(path: PathBuf) -> WebResult<File> {
    let directory = File::open(&path).map_err(internal)?;
    let directory = tokio::task::spawn_blocking(move || {
        directory.lock()?;
        Ok::<_, std::io::Error>(directory)
    })
    .await
    .map_err(internal)?
    .map_err(internal)?;
    crate::push_events::publication::recover(&path)
        .await
        .map_err(internal)?;
    Ok(directory)
}

fn clear(path: &Path, directory: &File) -> WebResult<()> {
    std::fs::remove_file(path.join(PENDING)).map_err(internal)?;
    directory.sync_all().map_err(internal)
}

async fn set_head(repo: &Repo, directory: &File, branch: &str) -> WebResult<()> {
    let target = format!("refs/heads/{branch}");
    let current = repo.read(&["symbolic-ref", "HEAD"], 2048).await?;
    if current.trim_ascii_end() != target.as_bytes() {
        let command = crate::reviews::git_with_locks([directory.try_clone().map_err(internal)?]);
        let (status, _) = repo
            .run(command, &["symbolic-ref", "HEAD", &target], 128)
            .await?;
        if !status.success() {
            return Err(internal("git could not update the default branch"));
        }
    }
    File::open(repo.path.join("HEAD"))
        .and_then(|head| head.sync_all())
        .and_then(|()| directory.sync_all())
        .map_err(internal)
}

pub(crate) async fn repair(db: &PgPool, repo: &Repo, directory: &File) -> WebResult<()> {
    if !awaiting_repair(&repo.path).map_err(internal)? {
        return Ok(());
    }
    // The row lock waits for any settings transaction whose outcome was unknown to GitCrab.
    let branch: String =
        sqlx::query_scalar("SELECT default_branch FROM forge_projects WHERE id=$1 FOR UPDATE")
            .bind(repo.id)
            .fetch_one(db)
            .await
            .map_err(internal)?;
    set_head(repo, directory, &branch).await?;
    clear(&repo.path, directory)
}

pub(crate) async fn commit(
    db: PgPool,
    tx: Transaction<'static, Postgres>,
    repo: Repo,
    directory: File,
    branch: String,
) -> WebResult<()> {
    // Finish the Git and SQL publication even when the HTTP client disconnects.
    tokio::spawn(async move {
        File::create_new(repo.path.join(PENDING)).map_err(internal)?;
        directory.sync_all().map_err(internal)?;
        let result = match set_head(&repo, &directory, &branch).await {
            Ok(()) => tx.commit().await.map_err(internal),
            Err(error) => {
                if let Err(rollback) = tx.rollback().await {
                    internal(rollback);
                }
                Err(error)
            }
        };
        if result.is_err() {
            repair(&db, &repo, &directory).await?;
        } else {
            clear(&repo.path, &directory)?;
        }
        result
    })
    .await
    .map_err(internal)?
}

pub(crate) async fn recover(app: &App) -> anyhow::Result<()> {
    let projects: Vec<Uuid> = sqlx::query_scalar("SELECT id FROM forge_projects WHERE ready")
        .fetch_all(&app.db)
        .await?;
    for id in projects {
        recover_project(app, id).await?;
    }
    Ok(())
}

pub(crate) async fn recover_project(app: &App, id: Uuid) -> anyhow::Result<()> {
    let path = app.repos.join(format!("{id}.git"));
    if awaiting_repair(&path)? {
        let directory = lock(path.clone())
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
        let repo = Repo::for_import(id, path, String::new());
        repair(&app.db, &repo, &directory)
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
    }
    Ok(())
}
