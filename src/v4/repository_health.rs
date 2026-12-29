use super::{issues, lifecycle, project_error, readable_repository};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    push_access,
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::{SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs, io,
    path::Path as FsPath,
    time::{Duration, Instant},
};

#[derive(Deserialize)]
pub(super) struct Options {
    #[serde(default, deserialize_with = "super::boolean")]
    generate: bool,
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(query): Query<Options>,
) -> WebResult<Response> {
    let (_, repo) = readable_repository(&app, &headers, &id)
        .await
        .map_err(project_error)?;
    if repo.permission < Permission::Write {
        return Err(issues::forbidden());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    if push_access::lock_membership(&mut tx, repo.id, &repo.actor, repo.permission).await?
        < Permission::Write
    {
        return Err(issues::forbidden());
    }
    lifecycle::writable(&mut tx, repo.id).await?;
    if query.generate {
        // Serialize generation per project and retain only the last five requests.
        let allowed = sqlx::query(
            "INSERT INTO project_repository_health AS h (project_id,generated_at)
             VALUES ($1, ARRAY[clock_timestamp()])
             ON CONFLICT(project_id) DO UPDATE SET generated_at =
                CASE WHEN cardinality(h.generated_at)=5 THEN h.generated_at[2:5]
                     ELSE h.generated_at END || clock_timestamp()
             WHERE cardinality(h.generated_at)<5 OR h.generated_at[1]<=clock_timestamp()-interval '1 hour'",
        )
        .bind(repo.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?
        .rows_affected();
        if allowed == 0 {
            return Ok((
                StatusCode::TOO_MANY_REQUESTS,
                Json(json!({
                    "error":"Repository health has been requested too many times. Try again later."
                })),
            )
                .into_response());
        }
    }

    // CE's repository cache expires after eight hours. Its age is independent
    // of the request timestamps used to enforce the generation quota.
    let cached: Option<Value> = sqlx::query_scalar(
        "SELECT report FROM project_repository_health WHERE project_id=$1
           AND (report->>'updated_at')::timestamptz > clock_timestamp()-interval '8 hours'",
    )
    .bind(repo.id)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    if let Some(report) = cached {
        tx.commit().await.map_err(internal)?;
        return Ok(Json(report).into_response());
    }
    if !query.generate {
        return Err(missing());
    }
    let path = repo.path.clone();
    let report = tokio::task::spawn_blocking(move || measure(&path))
        .await
        .map_err(internal)?
        .map_err(|error| match error.kind() {
            io::ErrorKind::TimedOut => WebError(
                StatusCode::GATEWAY_TIMEOUT,
                "Repository health check timed out",
            ),
            _ => internal(error),
        })?;
    sqlx::query("UPDATE project_repository_health SET report=$2 WHERE project_id=$1")
        .bind(repo.id)
        .bind(&report)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(report).into_response())
}

// Measure bare Git files without following symlinks or counting the separate
// wiki, LFS store and other GitCrab data kept alongside the object database.
fn measure(root: &FsPath) -> io::Result<Value> {
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut dirs = vec![root.to_owned()];
    let refs = root.join("refs");
    let objects = root.join("objects");
    let packs = objects.join("pack");
    let mut size = 0u64;
    let mut object_size = 0u64;
    let mut packed_size = 0u64;
    let mut loose_refs = 0u64;
    let mut loose_objects = 0u64;
    let mut packfiles = 0u64;
    let mut reverse_indexes = 0u64;
    let mut cruft = 0u64;
    let mut kept = 0u64;
    let mut backend = "REFERENCE_BACKEND_FILES";
    while let Some(dir) = dirs.pop() {
        for file in fs::read_dir(&dir)? {
            if Instant::now() >= deadline {
                return Err(io::ErrorKind::TimedOut.into());
            }
            let file = file?;
            let name = file.file_name();
            if dir == root && name.as_encoded_bytes().starts_with(b"forge-") {
                continue;
            }
            let meta = match file.metadata() {
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                result => result?,
            };
            if meta.is_dir() {
                if dir == root && name == "reftable" {
                    backend = "REFERENCE_BACKEND_REFTABLE";
                }
                dirs.push(file.path());
                continue;
            }
            if !meta.is_file() {
                continue;
            }
            size += meta.len();
            if dir.starts_with(&refs) && !name.as_encoded_bytes().ends_with(b".lock") {
                loose_refs += 1;
            } else if dir == root && name == "packed-refs" {
                packed_size = meta.len();
            } else if dir.starts_with(&objects) {
                object_size += meta.len();
                if dir == packs {
                    match FsPath::new(&name).extension().and_then(|ext| ext.to_str()) {
                        Some("pack") => packfiles += 1,
                        Some("rev") => reverse_indexes += 1,
                        Some("mtimes") => cruft += 1,
                        Some("keep") => kept += 1,
                        _ => {}
                    }
                } else if dir.parent() == Some(objects.as_path())
                    && dir.file_name().is_some_and(|s| s.len() == 2)
                    && name.len() == 38
                    && name.as_encoded_bytes().iter().all(u8::is_ascii_hexdigit)
                {
                    loose_objects += 1;
                }
            }
        }
    }
    Ok(json!({
        "size":size,
        "references":{"loose_count":loose_refs,"packed_size":packed_size,"reference_backend":backend},
        "objects":{"size":object_size,"loose_objects_count":loose_objects,"packfile_count":packfiles,
            "reverse_index_count":reverse_indexes,"cruft_count":cruft,"keep_count":kept,
            "recent_size":null,"stale_size":null,"keep_size":null,"stale_loose_objects_count":null,
            "loose_objects_garbage_count":null},
        "commit_graph":null,"bitmap":null,"multi_pack_index":null,"multi_pack_index_bitmap":null,
        "alternates":null,"last_full_repack":null,"is_object_pool":false,
        "updated_at":Utc::now().to_rfc3339_opts(SecondsFormat::Millis,true)
    }))
}
