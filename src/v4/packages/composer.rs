use super::*;
use serde_json::Map;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/packages/composer", post(publish))
        .route(
            "/projects/{id}/packages/composer/archives/{*package}",
            get(archive),
        )
        .route("/group/{id}/-/packages/composer/{*path}", get(index))
        .layer(axum::middleware::map_response(formats::challenge))
}

fn package_name(name: &str) -> bool {
    name.split_once('/').is_some_and(|(vendor, package)| {
        [vendor, package].iter().all(|s| {
            s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
                && s.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"_.-".contains(&b))
        })
    })
}

async fn publish(
    State(app): State<App>,
    Path(project): Path<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    let (mut access, body) = formats::upload(&app, &headers, &project, request).await?;
    let payload: Value = if headers
        .get(header::CONTENT_TYPE)
        .is_some_and(|t| t.as_bytes().starts_with(b"application/json"))
    {
        serde_json::from_slice(&body).map_err(|_| bad_request("Invalid JSON"))?
    } else {
        url::form_urlencoded::parse(&body)
            .map(|(k, v)| (k.into_owned(), Value::String(v.into_owned())))
            .collect::<Map<_, _>>()
            .into()
    };
    let (reference, version) = match (payload["branch"].as_str(), payload["tag"].as_str()) {
        (Some(branch), None) if !branch.is_empty() => {
            (format!("refs/heads/{branch}"), format!("dev-{branch}"))
        }
        (None, Some(tag)) if !tag.is_empty() => (
            format!("refs/tags/{tag}"),
            tag.strip_prefix('v').unwrap_or(tag).to_owned(),
        ),
        _ => return Err(bad_request("Exactly one of tag or branch is required")),
    };
    // A package write token alone does not grant access to private source.
    let repo =
        crate::v4::ci_template_repository(&app, &access.actor, &access.project.api_id.to_string())
            .await?;
    if repo.id != access.project.id {
        return Err(missing());
    }
    let sha = repo.commit(Some(&reference)).await?.ok_or_else(missing)?;
    let blob = repo
        .read(
            &["cat-file", "blob", &format!("{sha}:composer.json")],
            1024 * 1024,
        )
        .await?;
    let invalid = || WebError(StatusCode::UNPROCESSABLE_ENTITY, "Invalid composer.json");
    let mut manifest: Value = serde_json::from_slice(&blob).map_err(|_| invalid())?;
    let name = manifest["name"]
        .as_str()
        .filter(|n| package_name(n))
        .ok_or_else(invalid)?
        .to_owned();
    if !version.starts_with("dev-") && semver::Version::parse(&version).is_err() {
        return Err(invalid());
    }
    // CE gives each vendor/name a single owner across the instance. Serialize
    // concurrent first publications, even if they target different versions.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))")
        .bind(&name)
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    let taken:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM generic_packages
        WHERE package_type='composer' AND name=$1 AND project_id<>$2 AND status<>'pending_destruction')")
        .bind(&name).bind(access.project.id).fetch_one(&mut *access.tx).await.map_err(internal)?;
    if taken {
        return Err(bad_request(
            "Validation failed: Name is already taken by another project",
        ));
    }
    // Composer publishes a reference. Only generate an archive when a
    // currently authorized reader asks for this precise commit.
    manifest["version"] = json!(version);
    let package = formats::upsert(&app, &mut access, "composer", &name, &version).await?;
    sqlx::query("UPDATE generic_packages SET composer_metadata=$2 WHERE id=$1")
        .bind(package)
        .bind(json!({"sha":sha,"manifest":manifest}))
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    access.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(json!({"message":"201 Created"}))).into_response())
}

#[derive(Deserialize)]
struct Archive {
    sha: String,
}
async fn archive(
    State(app): State<App>,
    Path((id, path)): Path<(String, String)>,
    Query(q): Query<Archive>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let name = path.strip_suffix(".zip").ok_or_else(missing)?;
    let mut access = formats::read(&app, &headers, &id).await?;
    if !package_name(name) || q.sha.len() != 40 || !q.sha.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(missing());
    }
    let (package_id, created_at, last_downloaded_at) = sqlx::query_as(
        "SELECT id,created_at,last_downloaded_at FROM generic_packages p
        WHERE p.project_id=$1 AND p.package_type='composer' AND p.name=$2 AND p.status='default'
        AND p.composer_metadata->>'sha'=$3 AND forge_repository_code_readable(p.project_id,$4)
        ORDER BY p.id DESC LIMIT 1",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(&q.sha)
    .bind(&access.actor)
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let repo = crate::repository::Repo::authorized(
        &app,
        access.actor.clone(),
        access.project.id,
        Permission::Read,
    )?;
    let data = repo
        .read(
            &[
                "archive",
                "--format=zip",
                &format!("--prefix=package-{}/", q.sha),
                &q.sha,
            ],
            LIMIT as u64,
        )
        .await?;
    let file = DownloadFile {
        package_id,
        created_at,
        last_downloaded_at,
        sha256: format!("{:x}", Sha256::digest(&data)),
        data,
        path: format!(
            "{}-{}.zip",
            name.rsplit('/').next().unwrap_or_default(),
            q.sha
        ),
    };
    respond(access, file, &method, &headers, true).await
}

async fn index(
    State(app): State<App>,
    Path((group, path)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let namespace = auth::group_namespace(&app.db, &group)
        .await?
        .ok_or_else(missing)?;
    let public: bool = sqlx::query_scalar("SELECT visibility='public' FROM namespaces WHERE id=$1")
        .bind(namespace)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    if !public
        || headers.contains_key(header::AUTHORIZATION)
        || headers.contains_key("private-token")
        || headers.contains_key("job-token")
        || headers.contains_key("deploy-token")
    {
        auth::require_registry_identity(&app, &headers, Some(&group)).await?;
    }
    let base = format!("/api/v4/group/{namespace}/-/packages/composer");
    let v2 = headers
        .get(header::USER_AGENT)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.contains("Composer/2"));
    if path == "packages.json" && v2 {
        return Ok(
            Json(json!({"packages":[],"metadata-url":format!("{base}/p2/%package%.json")}))
                .into_response(),
        );
    }
    let catalog = path == "packages.json" || path.starts_with("p/") && !path[2..].contains('/');
    let requested = if catalog {
        None
    } else {
        let path = path.strip_prefix("p2/").unwrap_or(&path);
        let name = path
            .strip_suffix(".json")
            .ok_or_else(missing)?
            .split('$')
            .next()
            .ok_or_else(missing)?;
        if !package_name(name) {
            return Err(missing());
        }
        Some(name)
    };
    let projects:Vec<i64>=sqlx::query_scalar("SELECT DISTINCT pr.api_id FROM generic_packages p JOIN forge_projects pr ON pr.id=p.project_id
        JOIN namespaces n ON n.id=pr.namespace_id WHERE $1=ANY(n.traversal_ids) AND p.package_type='composer'
        AND p.status='default' AND ($2::text IS NULL OR p.name=$2) ORDER BY pr.api_id")
        .bind(namespace).bind(requested).fetch_all(&app.db).await.map_err(internal)?;
    let mut packages = Map::new();
    for project in projects {
        let mut grant = match formats::read(&app, &headers, &project.to_string()).await {
            Ok(grant) => grant,
            Err(WebError(
                StatusCode::NOT_FOUND | StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED,
                _,
            )) => continue,
            Err(error) => return Err(error),
        };
        let rows: Vec<(i64,String,String,String,Value)>=sqlx::query_as("SELECT p.id,p.name,p.version,pr.owner||'/'||pr.name,p.composer_metadata
            FROM generic_packages p
            JOIN forge_projects pr ON pr.id=p.project_id JOIN namespaces n ON n.id=pr.namespace_id
            WHERE p.project_id=$1 AND p.package_type='composer' AND p.status='default' AND p.composer_metadata IS NOT NULL
              AND $2=ANY(n.traversal_ids) AND ($3::text IS NULL OR p.name=$3) AND forge_repository_code_readable(p.project_id,$4)
            ORDER BY p.id").bind(grant.project.id).bind(namespace).bind(requested).bind(&grant.actor)
            .fetch_all(&mut *grant.tx).await.map_err(internal)?;
        grant.tx.commit().await.map_err(internal)?;
        for (uid, name, version, source, mut metadata) in rows {
            let sha = metadata["sha"].as_str().ok_or_else(missing)?.to_owned();
            let mut item = metadata["manifest"].take();
            item["dist"] = json!({"type":"zip","url":format!("{}api/v4/projects/{project}/packages/composer/archives/{name}.zip?sha={sha}",app.origin),"reference":sha,"shasum":""});
            item["source"] =
                json!({"type":"git","url":format!("{}{source}.git",app.origin),"reference":sha});
            item["uid"] = json!(uid);
            packages.entry(name).or_insert_with(|| json!({}))[version] = item;
        }
    }
    if !catalog {
        if packages.is_empty() {
            return Err(missing());
        }
        return crate::v4::json::response(&json!({"packages":packages}));
    }
    let checksum =
        |value: &Value| format!("{:x}", Sha256::digest(serde_json::to_vec(value).unwrap()));
    let providers: Map<_, _> = packages
        .into_iter()
        .map(|(name, versions)| {
            let hash = checksum(&json!({"packages":{name.clone():versions}}));
            (name, json!({"sha256":hash}))
        })
        .collect();
    let providers = json!({"providers":providers});
    if path == "packages.json" {
        return Ok(Json(
            json!({"packages":[],"providers-url":format!("{base}/%package%$%hash%.json"),
            "provider-includes":{format!("{base}/p/%hash%.json"):{"sha256":checksum(&providers)}}}),
        )
        .into_response());
    }
    crate::v4::json::response(&providers)
}
