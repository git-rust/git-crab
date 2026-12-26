//! Update only the private design bundle. The code repository and the public
//! project LFS endpoints must never expose issue-restricted uploads.
use super::Change;
use crate::{
    access::{WebResult, internal},
    import,
    projects::git,
    repository::Repo,
    v4::{
        files::edit::{oid, stage_command},
        issues,
        refs::write::input,
    },
};
use sqlx::PgConnection;
use std::process::Stdio;

pub(super) async fn append(
    conn: &mut PgConnection,
    member: &issues::Context,
    iid: i64,
    actions: &[Change<'_>],
) -> WebResult<(String, String)> {
    let project = member.project.id;
    let storage = tempfile::tempdir().map_err(internal)?;
    let previous: Option<Vec<u8>> = sqlx::query_scalar(
        "SELECT bundle FROM project_design_bundles WHERE project_id=$1 FOR UPDATE",
    )
    .bind(project)
    .fetch_optional(&mut *conn)
    .await
    .map_err(internal)?;
    let has_parent = previous.is_some();
    let scratch = if let Some(bundle) = previous {
        let file = storage.path().join("project.design.bundle");
        tokio::fs::write(&file, bundle).await.map_err(internal)?;
        import::bundle::unpack(&file, storage.path(), None)
            .await
            .map_err(internal)?
    } else {
        let dir = tempfile::tempdir_in(storage.path()).map_err(internal)?;
        let status = git()
            .args(["init", "--bare", "--initial-branch=main", "--template="])
            .arg(dir.path())
            .stdout(Stdio::null())
            .status()
            .await
            .map_err(internal)?;
        if !status.success() {
            return Err(internal("Cannot initialize design repository"));
        }
        dir
    };
    let repo = Repo::for_import(project, scratch.path().to_owned(), member.actor.clone());
    let parent = if has_parent {
        repo.read(&["read-tree", "HEAD"], 128).await?;
        oid(&repo.read(&["rev-parse", "HEAD"], 128).await?)?.to_owned()
    } else {
        "0".repeat(40)
    };
    for action in actions {
        let pointer = format!(
            "version https://git-lfs.github.com/spec/v1\noid sha256:{}\nsize {}\n",
            action.oid,
            action.file.bytes.len()
        );
        let blob = stage_command(
            &repo,
            git(),
            &["hash-object", "-w", "--stdin"],
            input(pointer.as_bytes())?,
            128,
        )
        .await?;
        let path = format!("designs/issue-{iid}/{}", action.file.name);
        repo.read(
            &[
                "update-index",
                "--add",
                "--cacheinfo",
                "100644",
                oid(&blob)?,
                &path,
            ],
            128,
        )
        .await?;
    }
    let tree = repo.read(&["write-tree"], 128).await?;
    let name = format!("user.name={}", member.actor);
    let email = format!("user.email={}@forge.invalid", member.actor);
    let mut args = vec!["-c", &name, "-c", &email, "commit-tree", oid(&tree)?];
    if has_parent {
        args.extend(["-p", "HEAD"])
    }
    args.extend(["-m", "Update issue designs"]);
    let commit = repo.read(&args, 128).await?;
    let sha = oid(&commit)?;
    repo.read(&["update-ref", "HEAD", sha], 128).await?;
    let head = repo.read(&["symbolic-ref", "HEAD"], 1024).await?;
    let branch = std::str::from_utf8(&head).map_err(internal)?.trim();
    let bundle = repo
        .read(
            &["bundle", "create", "-", "HEAD", branch],
            128 * 1024 * 1024,
        )
        .await?;
    sqlx::query("INSERT INTO project_design_bundles(project_id,bundle,versions) VALUES($1,$2,1)
        ON CONFLICT(project_id) DO UPDATE SET bundle=excluded.bundle,versions=project_design_bundles.versions+1")
        .bind(project).bind(bundle).execute(conn).await.map_err(internal)?;
    Ok((sha.to_owned(), parent))
}
