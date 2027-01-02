use super::*;
use std::io::{Cursor, Read};
use std::time::Duration;

pub(in crate::v4) async fn enqueue(db: &mut PgConnection, job: i64) -> WebResult<()> {
    // Snapshot the archive in the same transaction that acknowledges Runner.
    sqlx::query("INSERT INTO pages_deployments(project_id,job_id,pipeline_id,actor,root_directory,archive,archive_size)
        SELECT p.api_id,j.id,c.id,coalesce(j.retry_actor,c.actor),nullif(j.pages_publish,''),a.data,coalesce(octet_length(a.data),0)
        FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
        JOIN forge_projects p ON p.id=c.project_id
        LEFT JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive'
        WHERE j.id=$1 AND j.pages_publish IS NOT NULL AND p.pages_access_level<>'disabled'
        AND NOT p.archived AND p.deletion_marked_at IS NULL ON CONFLICT (job_id) DO NOTHING")
        .bind(job).execute(db).await.map_err(internal)?;
    Ok(())
}

pub(super) async fn run(app: App) {
    let mut cleanup = tokio::time::interval(Duration::from_secs(60));
    loop {
        tokio::select! {
            _=cleanup.tick()=>{
                if let Err(e)=purge(&app).await{eprintln!("Pages cleanup failed: {e}")}
            }
            ()=tokio::time::sleep(Duration::from_millis(500))=>{
                if let Err(e)=publish(&app).await{eprintln!("Pages publication failed: {e}")}
            }
        }
    }
}

async fn purge(app: &App) -> Result<(), sqlx::Error> {
    sqlx::query("DELETE FROM pages_sessions WHERE expires_at<=now()")
        .execute(&app.db)
        .await?;
    sqlx::query("DELETE FROM pages_deployments WHERE id IN (SELECT id FROM pages_deployments WHERE delete_at<=now() OR (status='failed' AND created_at<now()-interval '1 day') LIMIT 100)")
        .execute(&app.db).await?;
    Ok(())
}

#[derive(sqlx::FromRow)]
struct Pending {
    id: i64,
    project_id: Uuid,
    root_directory: Option<String>,
    archive: Option<Vec<u8>>,
    allowed: bool,
}
async fn publish(app: &App) -> anyhow::Result<()> {
    let mut tx = app.db.begin().await?;
    let Some(row)=sqlx::query_as::<_,Pending>("SELECT d.id,p.id AS project_id,d.root_directory,d.archive,
        p.ready AND p.deletion_marked_at IS NULL AND NOT p.archived AND p.pages_access_level<>'disabled'
        AND EXISTS(SELECT FROM project_membership a JOIN accounts u ON u.username=a.actor
            WHERE a.id=p.id AND a.actor=d.actor AND NOT u.blocked AND greatest(a.direct_level,a.group_level)>=30)
        AND NOT EXISTS(SELECT FROM pages_deployments active WHERE active.project_id=d.project_id
            AND active.status='active' AND active.pipeline_id>d.pipeline_id) AS allowed
        FROM pages_deployments d JOIN forge_projects p ON p.api_id=d.project_id
        WHERE d.status='pending' ORDER BY d.id LIMIT 1 FOR UPDATE OF p,d SKIP LOCKED")
        .fetch_optional(&mut *tx).await? else{return Ok(())};
    let files = if let Some(archive) = row.archive.filter(|_| row.allowed) {
        let root = row.root_directory.unwrap_or_else(|| "public".to_owned());
        tokio::task::spawn_blocking(move || unpack(archive, &root))
            .await?
            .ok()
    } else {
        None
    };
    let (status, count) = if let Some((count, files)) = files {
        let (names, bytes): (Vec<_>, Vec<_>) = files.into_iter().unzip();
        sqlx::query("INSERT INTO pages_files(deployment_id,path,data) SELECT $1,path,data FROM unnest($2::text[],$3::bytea[]) AS f(path,data)")
            .bind(row.id).bind(names).bind(bytes).execute(&mut *tx).await?;
        stop(&mut tx, row.project_id).await?;
        ("active", count)
    } else {
        ("failed", 0)
    };
    sqlx::query("UPDATE pages_deployments SET archive=NULL,status=$2,file_count=$3,updated_at=now() WHERE id=$1")
        .bind(row.id)
        .bind(status).bind(count)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    Ok(())
}
pub(super) async fn stop(db: &mut PgConnection, id: Uuid) -> Result<(), sqlx::Error> {
    sqlx::query("UPDATE pages_deployments d SET status='stopped',updated_at=now(),delete_at=now()+interval '30 minutes'
        FROM forge_projects p WHERE p.api_id=d.project_id AND p.id=$1 AND d.status='active'")
        .bind(id).execute(db).await?;
    Ok(())
}

pub(super) fn safe_path(path: &str) -> bool {
    path.len() <= 1024
        && !path.contains('\\')
        && !path.chars().any(char::is_control)
        && path
            .split('/')
            .all(|segment| !matches!(segment, "" | "." | ".."))
}

fn unpack(
    archive: Vec<u8>,
    root: &str,
) -> anyhow::Result<(i32, std::collections::BTreeMap<String, Vec<u8>>)> {
    use anyhow::ensure;
    let mut zip = zip::ZipArchive::new(Cursor::new(archive))?;
    ensure!(
        zip.len() <= 10000 && safe_path(root),
        "invalid Pages archive"
    );
    let prefix = format!("{root}/");
    let mut files = std::collections::BTreeMap::new();
    let mut remaining = 100 * 1024 * 1024u64;
    let initial = remaining;
    // Workhorse metadata includes implicit parent directories and non-site artifacts.
    let mut entries = std::collections::HashSet::new();
    for i in 0..zip.len() {
        let file = zip.by_index(i)?;
        let name = file.name()?;
        let mut path = name.trim_end_matches('/');
        if safe_path(path) {
            while entries.insert(path.to_owned()) {
                ensure!(entries.len() <= 10000, "too many Pages entries");
                let Some((parent, _)) = path.rsplit_once('/') else {
                    break;
                };
                path = parent;
            }
        }
        if file.is_dir() {
            continue;
        }
        let Some(path) = name.strip_prefix(&prefix) else {
            continue;
        };
        ensure!(
            safe_path(path) && file.enclosed_name().is_some() && !file.is_symlink(),
            "invalid Pages entry"
        );
        let path = path.to_owned();
        let size = file.size();
        ensure!(size <= remaining, "Pages size limit");
        let mut bytes = Vec::new();
        file.take(size + 1).read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 == size && files.insert(path, bytes).is_none(),
            "invalid Pages file"
        );
        remaining -= size;
    }
    ensure!(remaining < initial, "empty Pages folder");
    Ok((entries.len() as i32, files))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    fn archive(entry: &str) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for path in ["private.txt", "publicity/index.html", entry] {
            zip.start_file(path, zip::write::SimpleFileOptions::default())
                .unwrap();
            zip.write_all(path.as_bytes()).unwrap();
        }
        zip.finish().unwrap().into_inner()
    }
    #[test]
    fn only_a_nonempty_publish_root_is_served() {
        let (count, files) = unpack(archive("public/index.html"), "public").unwrap();
        assert_eq!(count, 5);
        assert_eq!(files.len(), 1);
        assert_eq!(files["index.html"], b"public/index.html");
        assert!(unpack(archive("build/index.html"), "public").is_err());
        assert!(unpack(archive("public/../other"), "public").is_err());
    }
}
