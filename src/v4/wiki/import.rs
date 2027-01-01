use super::{Level, receive::Stage, storage};
use crate::{access::WebError, import_export, projects::git};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::json;
use sqlx::PgPool;
use std::path::PathBuf;
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    /// project.wiki.bundle from the source CE export.
    #[arg(long)]
    source: PathBuf,
    /// tree/project/project_feature.ndjson from the same export.
    #[arg(long)]
    feature: PathBuf,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
}

#[derive(Deserialize)]
struct Feature {
    project_id: i64,
    wiki_access_level: i64,
}
fn error(e: WebError) -> anyhow::Error {
    anyhow::anyhow!("{} ({})", e.1, e.0)
}

pub(crate) async fn run(db: &PgPool, options: Options) -> Result<()> {
    let mut feature = None;
    import_export::read_rows(&options.feature, |line, _| {
        ensure!(feature.is_none(), "expected one project feature row");
        feature = Some(serde_json::from_slice::<Feature>(line)?);
        Ok(())
    })?;
    let feature = feature.context("missing CE project feature settings")?;
    ensure!(feature.project_id > 0, "invalid source project");
    let level = match feature.wiki_access_level {
        0 => Level::Disabled,
        10 => Level::Private,
        20 => Level::Enabled,
        _ => anyhow::bail!("unsupported CE wiki access level"),
    };
    let id: Uuid =
        sqlx::query_scalar("SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready")
            .bind(&options.owner)
            .bind(&options.name)
            .fetch_optional(db)
            .await?
            .context("ready target project not found")?;
    let source = options.source.canonicalize()?;
    let meta = source.metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= 128 * 1024 * 1024,
        "expected a wiki bundle up to 128 MiB"
    );
    let input = crate::import::bundle::unpack(&source, &options.repos, Some("main")).await?;
    // A mounted checkout can contain a .git file pointing outside the container.
    // Inspect the original refs in the same repository that verified the bundle.
    let lines = git()
        .arg("--git-dir")
        .arg(input.path())
        .args(["bundle", "list-heads"])
        .arg(&source)
        .output()
        .await?;
    ensure!(lines.status.success(), "could not inspect wiki bundle");
    let mut tip = None;
    for line in std::str::from_utf8(&lines.stdout)?.lines() {
        let (oid, reference) = line.split_once(' ').context("invalid source reference")?;
        ensure!(
            matches!(reference, "refs/heads/main" | "HEAD"),
            "wiki bundle contains an unsupported reference {reference}"
        );
        if reference == "refs/heads/main" {
            tip = Some(oid.to_owned());
        }
    }
    let tip = tip.context("missing refs/heads/main in wiki bundle")?;
    let stage = Stage::open(db, &options.repos, id, &options.owner)
        .await
        .map_err(error)?;
    let mut tx = db.begin().await?;
    let target_level:Level=sqlx::query_scalar("SELECT wiki_access_level FROM forge_projects WHERE id=$1 AND owner=$2 AND name=$3 AND ready FOR UPDATE")
        .bind(id).bind(&options.owner).bind(&options.name).fetch_optional(&mut *tx).await?.context("target project moved")?;
    let existing:Option<(i64,String,Level)>=sqlx::query_as("SELECT source_project,source_sha,source_level FROM gitlab_wiki_imports WHERE target_project=$1")
        .bind(id).fetch_optional(&mut *tx).await?;
    let current = storage::head(db, id).await.map_err(error)?;
    if let Some((project, sha, source_level)) = existing {
        ensure!(
            project == feature.project_id && sha == tip && source_level == level,
            "source differs from recorded wiki import"
        );
        let status = if target_level == level && current.as_deref() == Some(&tip) {
            "matched"
        } else {
            "locally_changed"
        };
        println!(
            "{}",
            json!({"source_project":project,"source_sha":sha,"target_sha":current,"status":status})
        );
        return Ok(());
    }
    ensure!(current.is_none(), "destination wiki already has history");
    let fetch = git()
        .arg("--git-dir")
        .arg(stage.path())
        .args([
            "-c",
            "protocol.file.allow=always",
            "-c",
            "fetch.fsckObjects=true",
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
        ])
        .arg(input.path())
        .arg("refs/heads/main:refs/heads/main")
        .output()
        .await?;
    ensure!(
        fetch.status.success(),
        "could not stage verified wiki bundle"
    );
    let head = git()
        .arg("--git-dir")
        .arg(stage.path())
        .args(["rev-parse", "refs/heads/main"])
        .output()
        .await?;
    ensure!(
        head.status.success() && std::str::from_utf8(&head.stdout)?.trim() == tip,
        "source branch changed during import"
    );
    sqlx::query("UPDATE forge_projects SET wiki_access_level=$2 WHERE id=$1")
        .bind(id)
        .bind(level)
        .execute(&mut *tx)
        .await?;
    sqlx::query("INSERT INTO gitlab_wiki_imports(target_project,source_project,source_sha,source_level) VALUES($1,$2,$3,$4)")
        .bind(id).bind(feature.project_id).bind(&tip).bind(level).execute(&mut *tx).await?;
    stage.publish_transaction(tx, None).await.map_err(error)?;
    println!(
        "{}",
        json!({"source_project":feature.project_id,"source_sha":tip,"status":"imported","wiki_access_level":level})
    );
    Ok(())
}
