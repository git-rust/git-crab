use super::{issues, lifecycle, project_error, readable_repository};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    projects::FULL_REPACK_TIMESTAMP,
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
    collections::HashMap,
    ffi::OsStr,
    fs, io,
    num::NonZeroU64,
    path::Path as FsPath,
    time::{Duration, Instant, SystemTime},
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

#[derive(Default)]
struct Pack {
    size: Option<u64>,
    keep: bool,
    cruft: bool,
}

fn lowercase_hex(name: &OsStr) -> bool {
    name.as_encoded_bytes()
        .iter()
        .all(|&byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

// Measure bare Git files without following symlinks or counting the separate
// wiki, LFS store and other GitCrab data kept alongside the object database.
fn measure(root: &FsPath) -> io::Result<Value> {
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut dirs = vec![root.to_owned()];
    let refs = root.join("refs");
    let objects = root.join("objects");
    let packs = objects.join("pack");
    let cutoff = SystemTime::now() - Duration::from_secs(10 * 86_400);
    let mut last_full_repack = None;
    let mut pack_data: HashMap<_, Pack> = HashMap::new();
    let mut size = 0u64;
    let mut object_size = 0u64;
    let mut stale_size = 0u64;
    let mut keep_size = 0u64;
    let mut stale_loose = 0u64;
    let mut garbage = 0u64;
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
            } else if dir == root && name == FULL_REPACK_TIMESTAMP {
                let seconds = chrono::DateTime::<Utc>::from(meta.modified()?).timestamp();
                last_full_repack = Some(json!({"seconds":seconds,"nanos":null}));
            } else if dir == packs && name.as_encoded_bytes().starts_with(b"pack-") {
                let path = FsPath::new(&name);
                let Some(stem) = path.file_stem() else {
                    continue;
                };
                let pack = pack_data.entry(stem.to_owned()).or_default();
                match path.extension().and_then(OsStr::to_str) {
                    Some("pack") => pack.size = Some(meta.len()),
                    Some("rev") => reverse_indexes += 1,
                    Some("mtimes") => pack.cruft = true,
                    Some("keep") => pack.keep = true,
                    _ => {}
                }
            } else if dir.parent() == Some(objects.as_path())
                && dir
                    .file_name()
                    .is_some_and(|s| s.len() == 2 && lowercase_hex(s))
            {
                if !lowercase_hex(&name) {
                    garbage += 1;
                    continue;
                }
                loose_objects += 1;
                object_size += meta.len();
                if meta.modified()? < cutoff {
                    stale_loose += 1;
                    stale_size += meta.len();
                }
            }
        }
    }
    // Only the pack itself contributes bytes. A keep marker takes precedence
    // over the cruft marker even when both were encountered during the scan.
    for pack in pack_data.into_values() {
        let Some(bytes) = pack.size else { continue };
        packfiles += 1;
        object_size += bytes;
        if pack.keep {
            kept += 1;
            keep_size += bytes;
        } else if pack.cruft {
            cruft += 1;
            stale_size += bytes;
        }
    }
    let recent_size = object_size - stale_size;
    // Gitaly's protobuf omits default scalars. CE exposes missing values as
    // null, including the pool flag for ordinary project repositories.
    Ok(json!({
        "size":NonZeroU64::new(size),
        "references":{
            "loose_count":NonZeroU64::new(loose_refs),
            "packed_size":NonZeroU64::new(packed_size),
            "reference_backend":backend
        },
        "objects":{
            "size":NonZeroU64::new(object_size),
            "loose_objects_count":NonZeroU64::new(loose_objects),
            "packfile_count":NonZeroU64::new(packfiles),
            "reverse_index_count":NonZeroU64::new(reverse_indexes),
            "cruft_count":NonZeroU64::new(cruft),
            "keep_count":NonZeroU64::new(kept),
            "recent_size":NonZeroU64::new(recent_size),
            "stale_size":NonZeroU64::new(stale_size),
            "keep_size":NonZeroU64::new(keep_size),
            "stale_loose_objects_count":NonZeroU64::new(stale_loose),
            "loose_objects_garbage_count":NonZeroU64::new(garbage)
        },
        "commit_graph":null,"bitmap":null,"multi_pack_index":null,"multi_pack_index_bitmap":null,
        "alternates":null,"last_full_repack":last_full_repack,"is_object_pool":null,
        "updated_at":Utc::now().to_rfc3339_opts(SecondsFormat::Millis,true)
    }))
}

#[test]
fn health_distinguishes_recent_stale_and_kept_object_bytes() -> io::Result<()> {
    let repo = tempfile::tempdir()?;
    let root = repo.path();
    let loose = root.join("objects/ab");
    let pack = root.join("objects/pack");
    fs::create_dir_all(&loose)?;
    fs::create_dir_all(&pack)?;
    let empty = measure(root)?;
    assert_eq!(empty.get("last_full_repack"), Some(&Value::Null));
    assert_eq!(empty["objects"].get("recent_size"), Some(&Value::Null));
    assert_eq!(
        empty["objects"].get("loose_objects_count"),
        Some(&Value::Null)
    );

    fs::write(root.join("packed-refs"), b"refs")?;
    fs::write(loose.join("a".repeat(38)), b"123")?;
    let old = loose.join("b".repeat(38));
    fs::write(&old, b"1234")?;
    fs::File::open(old)?.set_modified(SystemTime::now() - Duration::from_secs(11 * 86_400))?;
    fs::write(loose.join("tmp_obj"), b"ignored")?;
    fs::write(pack.join("pack-a.pack"), b"12345")?;
    fs::write(pack.join("pack-a.idx"), b"ignored")?;
    fs::write(pack.join("pack-a.rev"), b"ignored")?;
    fs::write(pack.join("pack-a.mtimes"), [])?;
    fs::write(pack.join("pack-b.pack"), b"123456")?;
    fs::write(pack.join("pack-b.mtimes"), [])?;
    fs::write(pack.join("pack-b.keep"), [])?;
    fs::File::create_new(root.join(FULL_REPACK_TIMESTAMP))?
        .set_modified(SystemTime::UNIX_EPOCH + Duration::from_secs(1_700_000_000))?;
    let report = measure(root)?;
    let objects = &report["objects"];
    assert_eq!(report["references"]["packed_size"], 4);
    assert_eq!(objects["loose_objects_count"], 2);
    assert_eq!(objects["packfile_count"], 2);
    assert_eq!(objects["reverse_index_count"], 1);
    assert_eq!(objects["cruft_count"], 1);
    assert_eq!(objects["keep_count"], 1);
    assert_eq!(objects["size"], 18);
    assert_eq!(objects["recent_size"], 9);
    assert_eq!(objects["stale_size"], 9);
    assert_eq!(objects["keep_size"], 6);
    assert_eq!(objects["loose_objects_garbage_count"], 1);
    assert_eq!(objects["stale_loose_objects_count"], 1);
    assert_eq!(report["last_full_repack"]["seconds"], 1_700_000_000);
    Ok(())
}
