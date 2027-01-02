use super::{MAIN, metadata, receive::checked_tree};
use crate::{access::WebError, import::bundle, repository::Repo};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::json;
use sqlx::PgPool;
use std::path::PathBuf;
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    /// Source GitLab snippet ID.
    #[arg(long)]
    id: i64,
    /// Mapped author username in GitCrab.
    #[arg(long)]
    owner: String,
    /// Target project path, omitted for a personal snippet.
    #[arg(long)]
    project: Option<String>,
    /// Complete Git bundle of the original snippet repository.
    #[arg(long)]
    source: PathBuf,
    #[arg(long)]
    title: String,
    #[arg(long)]
    description: Option<String>,
    #[arg(long)]
    visibility: String,
    #[arg(long)]
    created_at: DateTime<Utc>,
    #[arg(long)]
    updated_at: DateTime<Utc>,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
}

fn error(e: WebError) -> anyhow::Error {
    anyhow::anyhow!("{} ({})", e.1, e.0)
}

pub(crate) async fn run(db: &PgPool, input: Options) -> Result<()> {
    ensure!((1..i64::MAX).contains(&input.id), "invalid snippet ID");
    ensure!(
        input.created_at <= input.updated_at,
        "invalid snippet timestamps"
    );
    metadata(
        Some(&input.title),
        input.description.as_deref(),
        Some(&input.visibility),
    )
    .map_err(error)?;
    let source = input.source.canonicalize()?;
    let info = source.metadata()?;
    ensure!(
        info.is_file() && info.len() <= 128 * 1024 * 1024,
        "expected a snippet bundle up to 128 MiB"
    );
    let bundle = bundle::unpack(&source, &input.repos, None).await?;
    let repo_id = Uuid::new_v4();
    let repo = Repo::for_import(repo_id, bundle.path().to_owned(), input.owner.clone());
    let tip = repo
        .commit(None)
        .await
        .map_err(error)?
        .context("missing snippet branch")?;
    let refs = repo
        .read(&["for-each-ref", "--format=%(refname)"], 1024)
        .await
        .map_err(error)?;
    let branch = std::str::from_utf8(&refs)?.trim();
    ensure!(
        branch.starts_with("refs/heads/") && !branch.contains('\n'),
        "expected one snippet branch"
    );
    let paths = checked_tree(&repo, &tip).await.map_err(error)?;
    if branch != MAIN {
        repo.read(&["update-ref", MAIN, &tip], 128)
            .await
            .map_err(error)?;
        repo.read(&["symbolic-ref", "HEAD", MAIN], 128)
            .await
            .map_err(error)?;
        repo.read(&["update-ref", "-d", branch], 128)
            .await
            .map_err(error)?;
    }

    let mut tx = db.begin().await?;
    crate::v4::groups::lock_shared(&mut tx)
        .await
        .map_err(error)?;
    let project = match &input.project {
        Some(path) => {
            let (namespace, name) = path
                .rsplit_once('/')
                .context("expected a full project path")?;
            let id: i64 = sqlx::query_scalar(
                "SELECT api_id FROM forge_projects WHERE id=forge_project_for_route($1,$2) AND ready FOR SHARE",
            )
            .bind(namespace)
            .bind(name)
            .fetch_optional(&mut *tx)
            .await?
            .context("ready target project not found")?;
            Some(id)
        }
        None => None,
    };
    // Serialize the explicit ID and sequence update with ordinary snippet inserts.
    sqlx::query("LOCK TABLE snippets IN SHARE ROW EXCLUSIVE MODE")
        .execute(&mut *tx)
        .await?;
    let existing: Option<bool> = sqlx::query_scalar(
        "SELECT owner=$2 AND project_id IS NOT DISTINCT FROM $3 AND title=$4
            AND visibility=$5 AND description IS NOT DISTINCT FROM $6
            AND head=$7 AND created_at=$8 AND updated_at=$9
            FROM snippets WHERE id=$1",
    )
    .bind(input.id)
    .bind(&input.owner)
    .bind(project)
    .bind(&input.title)
    .bind(&input.visibility)
    .bind(&input.description)
    .bind(&tip)
    .bind(input.created_at)
    .bind(input.updated_at)
    .fetch_optional(&mut *tx)
    .await?;
    if let Some(matches) = existing {
        ensure!(matches, "target snippet ID already has different data");
        println!("{}", json!({"id":input.id,"sha":tip,"status":"matched"}));
        return Ok(());
    }

    sqlx::query(
        "INSERT INTO snippets(id,repo_id,owner,project_id,title,visibility,description,head,
                              created_at,updated_at,file_paths)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
    )
    .bind(input.id)
    .bind(repo_id)
    .bind(input.owner)
    .bind(project)
    .bind(input.title)
    .bind(input.visibility)
    .bind(input.description)
    .bind(&tip)
    .bind(input.created_at)
    .bind(input.updated_at)
    .bind(paths)
    .execute(&mut *tx)
    .await?;
    sqlx::query(
        "SELECT setval('snippets_id_seq', greatest($1, (SELECT last_value FROM snippets_id_seq)))",
    )
    .bind(input.id)
    .execute(&mut *tx)
    .await?;
    tokio::fs::rename(bundle.path(), input.repos.join(format!("{repo_id}.git"))).await?;
    tx.commit().await?;
    println!("{}", json!({"id":input.id,"sha":tip,"status":"imported"}));
    Ok(())
}
