//! NuGet V3 project source. Only discovery is public. Package contents, search
//! and registrations all require the same grant, including for direct links.
mod feed;
mod spec;
mod v2;

use super::{auth::Grant, bad_request, catalog, formats, protection};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{Path, Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::Response,
    routing::{delete, get, put},
};
use serde_json::{Value, json};
use spec::Version;

pub(super) fn routes() -> Router<App> {
    let source = Router::new()
        .route("/index.json", get(index))
        .route("/query", get(feed::query))
        .route("/query.json", get(feed::query))
        .route("/metadata/{name}/{file}", get(feed::metadata))
        .route("/download/{name}/index.json", get(feed::versions))
        .route("/download/{name}/{version}/{file}", get(download))
        .route("/symbolpackage", put(publish).layer(Extension(true)))
        .route("/symbolpackage/", put(publish).layer(Extension(true)))
        .route("/v2", get(v2::index).put(publish).layer(Extension(false)))
        .route("/v2/", get(v2::index).put(publish).layer(Extension(false)))
        .route("/v2/{resource}", get(v2::resource))
        .route("/{name}/{version}", delete(remove));
    Router::new()
        .route(
            "/projects/{id}/packages/nuget",
            put(publish).layer(Extension(false)),
        )
        .route(
            "/projects/{id}/packages/nuget/",
            put(publish).layer(Extension(false)),
        )
        .nest("/projects/{id}/packages/nuget", source)
        .layer(axum::middleware::map_response(formats::challenge))
}

fn base(app: &App, project: i64) -> String {
    format!("{}api/v4/projects/{project}/packages/nuget", app.origin)
}

async fn discovery(app: &App, project: i64, headers: &HeaderMap) -> WebResult<String> {
    if headers.contains_key(header::AUTHORIZATION) || headers.contains_key("x-nuget-apikey") {
        match read(app, headers, &project.to_string()).await {
            Ok(grant) => grant.tx.commit().await.map_err(internal)?,
            Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {}
            Err(error) => return Err(error),
        }
    }
    if !sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT FROM forge_projects WHERE api_id=$1 AND ready)",
    )
    .bind(project)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?
    {
        return Err(missing());
    }
    Ok(base(app, project))
}

async fn index(
    State(app): State<App>,
    Path(project): Path<i64>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let root = discovery(&app, project, &headers).await?;
    let mut resources = Vec::new();
    let mut add = |path: &str, kind: &str, comment: &str| {
        resources.push(json!({"@id":format!("{root}{path}"),"@type":kind,"comment":comment}));
    };
    for (path, service, comment) in [
        (
            "/query",
            "SearchQueryService",
            "Filter and search for packages by keyword.",
        ),
        ("/metadata", "RegistrationsBaseUrl", "Get package metadata."),
    ] {
        for suffix in ["", "/3.0.0-beta", "/3.0.0-rc"] {
            add(path, &format!("{service}{suffix}"), comment);
        }
    }
    add(
        "/download",
        "PackageBaseAddress/3.0.0",
        "Get package content (.nupkg).",
    );
    add(
        "",
        "PackagePublish/2.0.0",
        "Push and delete (or unlist) packages.",
    );
    add(
        "/symbolpackage",
        "SymbolPackagePublish/4.9.0",
        "Push symbol packages.",
    );
    Ok(Json(json!({"version":"3.0.0","resources":resources})))
}

fn basic(headers: &HeaderMap) -> WebResult<()> {
    if ["job-token", "deploy-token", "private-token"]
        .iter()
        .any(|name| headers.contains_key(*name))
        || headers.get(header::AUTHORIZATION).is_some_and(|auth| {
            !auth
                .to_str()
                .ok()
                .and_then(|value| value.split_once(' '))
                .is_some_and(|(scheme, _)| scheme.eq_ignore_ascii_case("Basic"))
        })
    {
        return Err(WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized"));
    }
    Ok(())
}

async fn read(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Grant> {
    let headers = credentials(headers.clone())?;
    formats::read(app, &headers, id).await
}

// The CE project feed accepts API keys for reads as well as push and delete.
fn credentials(mut headers: HeaderMap) -> WebResult<HeaderMap> {
    basic(&headers)?;
    if headers.get_all("x-nuget-apikey").iter().count() > 1 {
        return Err(bad_request("Multiple NuGet API keys"));
    }
    if let Some(key) = headers.remove("x-nuget-apikey")
        && !headers.contains_key(header::AUTHORIZATION)
    {
        let header = if key.as_bytes().starts_with(b"gldt-") {
            "deploy-token"
        } else if key.as_bytes().starts_with(b"glcbt-") {
            "job-token"
        } else {
            "private-token"
        };
        headers.insert(header, key);
    }
    Ok(headers)
}

#[derive(sqlx::FromRow)]
struct Package {
    id: i64,
    name: String,
    version: String,
}

// NuGet 3+ requests normalized versions. Keep the original display version
// and filename while also accepting, for example, 1.2.0 for an upload of 1.2.
async fn find(
    access: &mut Grant,
    name: &str,
    version: &str,
    headers: &HeaderMap,
    lock: bool,
) -> WebResult<Option<Package>> {
    let key = Version::parse(version).ok_or_else(package_missing)?;
    let modern = headers
        .get("x-nuget-client-version")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split('.').next()?.parse::<u32>().ok())
        .is_none_or(|major| major >= 3);
    let suffix = if lock { "FOR UPDATE OF p" } else { "" };
    sqlx::query_as(&format!(
        "SELECT p.id,p.name,p.version FROM generic_packages p
        WHERE p.project_id=$1 AND p.package_type='nuget' AND p.status='default'
        AND lower(p.name)=lower($2) AND EXISTS (
            SELECT FROM generic_package_files f WHERE f.package_id=p.id
            AND f.pending_delete_at IS NULL AND f.path LIKE '%.nupkg'
            AND (lower(p.version)=lower($3) OR f.metadata->>'normalized'=$4))
        ORDER BY p.id DESC LIMIT 1 {suffix}"
    ))
    .bind(access.project.id)
    .bind(name)
    .bind(version)
    .bind(modern.then(|| key.normalized()))
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)
}

fn package_missing() -> WebError {
    WebError(StatusCode::NOT_FOUND, "404 Package Not Found")
}

fn filename(name: &str, version: &str, symbol: bool) -> String {
    let suffix = if symbol { "snupkg" } else { "nupkg" };
    format!("{name}.{version}.{suffix}").to_ascii_lowercase()
}

async fn publish(
    State(app): State<App>,
    Path(project): Path<String>,
    Extension(symbol): Extension<bool>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<(StatusCode, Json<Value>)> {
    let headers = credentials(headers)?;
    let (mut access, data) = formats::upload(&app, &headers, &project, request).await?;
    let mut fields = formats::multipart(&headers, data).await?;
    let mut package = None;
    let invalid = || bad_request("Expected a NuGet package file");
    while let Some(field) = fields.next_field().await.map_err(|_| invalid())? {
        if field
            .name()
            .is_some_and(|s| s.eq_ignore_ascii_case("package"))
        {
            if package.is_some() {
                return Err(invalid());
            }
            package = Some(field.bytes().await.map_err(|_| invalid())?);
        }
    }
    let bytes = package.ok_or_else(invalid)?;
    let (bytes, mut manifest) = tokio::task::spawn_blocking(move || {
        spec::extract(&bytes, symbol).map(|manifest| (bytes, manifest))
    })
    .await
    .map_err(internal)??;
    // Serialize equivalent names and release versions before the shared
    // case-sensitive package upsert, also for the first publication.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))")
        .bind(format!(
            "nuget:{}:{}:{}",
            access.project.id,
            manifest.name.to_ascii_lowercase(),
            manifest.metadata["normalized"]
        ))
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    if let Some(existing) = find(
        &mut access,
        &manifest.name,
        &manifest.version,
        &HeaderMap::new(),
        true,
    )
    .await?
    {
        manifest.name = existing.name;
        manifest.version = existing.version;
    } else if symbol {
        return Err(bad_request(
            "symbol package is invalid, matching package does not exist",
        ));
    }
    let path = filename(&manifest.name, &manifest.version, symbol);
    formats::publish(
        &app,
        &mut access,
        formats::Artifact {
            kind: "nuget",
            name: &manifest.name,
            version: &manifest.version,
            path: &path,
            data: &bytes,
            metadata: &manifest.metadata,
            replace: true,
        },
    )
    .await?;
    access.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(json!({"message":"201 Created"}))))
}

async fn download(
    State(app): State<App>,
    Path((project, name, version, file)): Path<(String, String, String, String)>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut access = read(&app, &headers, &project).await?;
    let symbol = file.to_ascii_lowercase().ends_with(".snupkg");
    if !file.eq_ignore_ascii_case(&filename(&name, &version, symbol)) {
        return Err(package_missing());
    }
    let package = find(&mut access, &name, &version, &headers, false)
        .await?
        .ok_or_else(package_missing)?;
    let path = filename(&package.name, &package.version, symbol);
    formats::download(
        access,
        "nuget",
        &package.name,
        Some(&package.version),
        &path,
        &method,
        &headers,
    )
    .await
    .map_err(|err| {
        if err.0 == StatusCode::NOT_FOUND {
            package_missing()
        } else {
            err
        }
    })
}

async fn remove(
    State(app): State<App>,
    Path((project, name, version)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let headers = credentials(headers)?;
    let mut access = formats::write(&app, &headers, &project).await?;
    if access.role.is_none_or(|level| level < Permission::Maintain) {
        return Err(WebError(StatusCode::FORBIDDEN, "Forbidden"));
    }
    let package = find(&mut access, &name, &version, &headers, true)
        .await?
        .ok_or_else(package_missing)?;
    protection::check_delete(&app, &mut access, "nuget", &package.name).await?;
    catalog::mark_deleted(&mut access, package.id).await?;
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
