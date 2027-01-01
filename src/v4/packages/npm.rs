mod actions;
pub(super) use actions::audit;

use super::{DownloadFile, LIMIT, auth, bad_request, respond, settings};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
};
use axum::{
    Extension, Json,
    body::to_bytes,
    extract::{Path, Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{DateTime, SecondsFormat, Utc};
use flate2::read::GzDecoder;
use semver::Version;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256, Sha512};
use std::{collections::BTreeMap, io::Read};

const JSON_LIMIT: usize = LIMIT.div_ceil(3) * 4 + 1024 * 1024;
const ARCHIVE_LIMIT: u64 = 128 * 1024 * 1024;
const MANIFEST_LIMIT: u64 = 4 * 1024 * 1024;

#[derive(Clone, Copy)]
pub(super) enum Scope {
    Project,
    Group,
    Instance,
}

#[derive(Deserialize)]
pub(super) struct RegistryPath {
    #[serde(default)]
    id: String,
    resource: String,
}

pub(super) fn valid_name(name: &str) -> bool {
    fn segment(value: &str) -> bool {
        !value.is_empty()
            && !matches!(value, "." | "..")
            && value
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"-_.+".contains(&byte))
    }
    name.len() <= 214
        && match name.strip_prefix('@') {
            Some(scoped) => scoped
                .split_once('/')
                .is_some_and(|(scope, package)| segment(scope) && segment(package)),
            None => segment(name),
        }
}

pub(super) fn valid_tag(tag: &str) -> bool {
    !tag.is_empty()
        && tag.len() <= 128
        && tag
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte))
}

async fn grant(
    app: &App,
    headers: HeaderMap,
    scope: Scope,
    id: &str,
    name: &str,
    required: Permission,
) -> WebResult<auth::Grant> {
    let headers = auth::with_bearer_job(headers);
    if matches!(scope, Scope::Group) {
        return auth::group_package(app, &headers, id, name, required).await;
    }
    if matches!(scope, Scope::Instance) {
        let (namespace, _) = name
            .strip_prefix('@')
            .and_then(|scoped| scoped.split_once('/'))
            .ok_or_else(missing)?;
        return auth::instance_package(app, &headers, namespace, name, required).await;
    }
    auth::npm_project(app, &headers, id, required).await
}

#[derive(Deserialize)]
struct Payload {
    name: String,
    versions: BTreeMap<String, Map<String, Value>>,
    #[serde(rename = "dist-tags")]
    tags: BTreeMap<String, String>,
    #[serde(rename = "_attachments")]
    attachments: BTreeMap<String, Attachment>,
}

#[derive(Deserialize)]
struct Attachment {
    length: usize,
    data: String,
}

struct Release {
    version: String,
    file: String,
    data: Vec<u8>,
    manifest: Map<String, Value>,
    tags: Vec<String>,
    sha1: String,
    sha256: String,
}

impl Release {
    fn parse(name: &str, body: &[u8]) -> WebResult<Self> {
        let payload: Payload = serde_json::from_slice(body)
            .map_err(|_| bad_request("Invalid npm publication JSON"))?;
        if payload.name != name || payload.versions.len() != 1 || payload.tags.is_empty() {
            return Err(bad_request(
                "Expected one version of the requested npm package",
            ));
        }
        let (version, supplied) = payload.versions.into_iter().next().expect("one version");
        if version.len() > 255
            || Version::parse(&version).is_err()
            || supplied.get("name").and_then(Value::as_str) != Some(name)
            || supplied.get("version").and_then(Value::as_str) != Some(&version)
        {
            return Err(bad_request("Invalid npm package version or manifest"));
        }
        if payload
            .tags
            .iter()
            .any(|(tag, target)| !valid_tag(tag) || target != &version)
        {
            return Err(bad_request("Invalid npm dist-tags"));
        }
        let file = format!("{name}-{version}.tgz");
        let attachment = payload
            .attachments
            .get(&file)
            .ok_or_else(|| bad_request("Missing npm tarball attachment"))?;
        if payload.attachments.len() != 1 {
            return Err(bad_request("Expected one npm tarball attachment"));
        }
        if attachment.length > LIMIT || attachment.data.len() > LIMIT.div_ceil(3) * 4 {
            return Err(too_large());
        }
        let data = STANDARD
            .decode(&attachment.data)
            .map_err(|_| bad_request("Invalid npm tarball encoding"))?;
        if data.is_empty() || data.len() != attachment.length || data.len() > LIMIT {
            return Err(bad_request("Invalid npm tarball length"));
        }
        let tar_manifest = read_manifest(&data)?;
        if tar_manifest["name"].as_str() != Some(name)
            || tar_manifest["version"].as_str() != Some(&version)
        {
            return Err(bad_request(
                "The npm tarball manifest does not match the publication",
            ));
        }
        let sha1 = super::legacy_sha1(&data);
        let sha256 = format!("{:x}", Sha256::digest(&data));
        let integrity = format!("sha512-{}", STANDARD.encode(Sha512::digest(&data)));
        let dist = supplied.get("dist").unwrap_or(&Value::Null);
        if dist.get("shasum").is_some_and(|value| value != &sha1)
            || dist
                .get("integrity")
                .is_some_and(|value| value != &integrity)
        {
            return Err(bad_request(
                "The npm tarball checksum does not match the publication",
            ));
        }
        let mut manifest = Map::new();
        for field in [
            "bin",
            "directories",
            "engines",
            "_hasShrinkwrap",
            "hasInstallScript",
            "dependencies",
            "devDependencies",
            "optionalDependencies",
            "peerDependencies",
            "peerDependenciesMeta",
            "bundleDependencies",
            "bundledDependencies",
        ] {
            if let Some(value) = tar_manifest.get(field) {
                manifest.insert(field.to_owned(), value.clone());
            }
        }
        if ["preinstall", "install", "postinstall"]
            .iter()
            .any(|name| tar_manifest["scripts"].get(name).is_some())
        {
            manifest.insert("hasInstallScript".to_owned(), json!(true));
        }
        manifest.insert(
            "dist".to_owned(),
            json!({"shasum":sha1,"integrity":integrity}),
        );
        Ok(Self {
            version,
            file,
            data,
            manifest,
            tags: payload.tags.into_keys().collect(),
            sha1,
            sha256,
        })
    }
}

pub(super) fn read_manifest(data: &[u8]) -> WebResult<Value> {
    let invalid = || bad_request("Invalid npm tarball or package.json");
    let mut archive = tar::Archive::new(GzDecoder::new(data).take(ARCHIVE_LIMIT));
    let mut manifest = None;
    for entry in archive.entries().map_err(|_| invalid())? {
        let mut entry = entry.map_err(|_| invalid())?;
        let path = entry.path_bytes();
        if path.iter().filter(|&&byte| byte == b'/').count() == 1
            && !path.starts_with(b"/")
            && path.ends_with(b"/package.json")
            && entry.header().entry_type().is_file()
        {
            if entry.size() > MANIFEST_LIMIT {
                return Err(invalid());
            }
            let mut bytes = Vec::new();
            entry.read_to_end(&mut bytes).map_err(|_| invalid())?;
            manifest = Some(serde_json::from_slice(&bytes).map_err(|_| invalid())?);
        }
    }
    manifest.ok_or_else(invalid)
}

fn too_large() -> WebError {
    WebError(
        StatusCode::PAYLOAD_TOO_LARGE,
        "npm package exceeds the upload limit",
    )
}

pub(super) async fn publish(
    State(app): State<App>,
    Path((id, name)): Path<(String, String)>,
    request: Request,
) -> WebResult<Response> {
    let (parts, body) = request.into_parts();
    if !valid_name(&name) {
        return Err(bad_request("Invalid npm package name"));
    }
    if parts
        .headers
        .get("npm-command")
        .is_some_and(|value| value == "deprecate")
    {
        return actions::deprecate(&app, &id, &name, parts.headers, body).await;
    }
    let preliminary = grant(
        &app,
        parts.headers.clone(),
        Scope::Project,
        &id,
        &name,
        Permission::Write,
    )
    .await?;
    let project = preliminary.project.id;
    preliminary.tx.commit().await.map_err(internal)?;
    let bytes = to_bytes(body, JSON_LIMIT).await.map_err(|_| too_large())?;
    let package_name = name.clone();
    let release = tokio::task::spawn_blocking(move || Release::parse(&package_name, &bytes))
        .await
        .map_err(internal)??;
    let mut access = grant(
        &app,
        parts.headers,
        Scope::Project,
        &id,
        &name,
        Permission::Write,
    )
    .await?;
    if access.project.id != project {
        return Err(missing());
    }
    super::protection::check_push(&app, &mut access, "npm", &name).await?;
    check_namespace_version(&mut access.tx, project, &name, &release.version).await?;
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO generic_packages(project_id,package_type,name,version,creator,status,latest_pipeline_id,npm_manifest)
         VALUES($1,'npm',$2,$3,$4,'default',$5,$6)
         ON CONFLICT(project_id,package_type,name,version) WHERE status <> 'pending_destruction'
         DO NOTHING RETURNING id",
    )
    .bind(project)
    .bind(&name)
    .bind(&release.version)
    .bind((!access.actor.is_empty()).then_some(&access.actor))
    .bind(access.pipeline_id)
    .bind(Value::Object(release.manifest))
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::CONFLICT, "Package already exists."))?;
    sqlx::query(
        "INSERT INTO generic_package_files(package_id,path,data,sha256,sha1,pipeline_id) VALUES($1,$2,$3,$4,$5,$6)",
    )
    .bind(id)
    .bind(&release.file)
    .bind(&release.data)
    .bind(&release.sha256)
    .bind(&release.sha1)
    .bind(access.pipeline_id)
    .execute(&mut *access.tx)
    .await
    .map_err(internal)?;
    save_tags(&mut access, &name, id, &release.tags).await?;
    access.tx.commit().await.map_err(internal)?;
    Ok(Json(json!({"id":id,"name":name,"version":release.version,"package_type":"npm","status":"default"})).into_response())
}

async fn check_namespace_version(
    db: &mut sqlx::PgConnection,
    project: uuid::Uuid,
    name: &str,
    version: &str,
) -> WebResult<()> {
    let Some((scope, _)) = name.strip_prefix('@').and_then(|name| name.split_once('/')) else {
        return Ok(());
    };
    let root: Option<i64> = sqlx::query_scalar(
        "SELECT root.id FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
         JOIN namespaces root ON root.id=n.traversal_ids[1]
         WHERE p.id=$1 AND root.path=$2",
    )
    .bind(project)
    .bind(scope)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?;
    let Some(root) = root else { return Ok(()) };
    // The usual unique index is per project. Serialize publishers of the same scoped
    // version across this top-level namespace before checking the other projects.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 268))")
        .bind(format!("{root}/{name}/{version}"))
        .execute(&mut *db)
        .await
        .map_err(internal)?;
    let duplicate: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM generic_packages x JOIN forge_projects p ON p.id=x.project_id AND p.ready
         JOIN namespaces n ON n.id=p.namespace_id WHERE n.traversal_ids[1]=$1 AND x.project_id<>$2
           AND x.package_type='npm' AND x.name=$3 AND x.version=$4 AND x.status<>'pending_destruction')",
    )
    .bind(root)
    .bind(project)
    .bind(name)
    .bind(version)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    if duplicate {
        return Err(WebError(StatusCode::CONFLICT, "Package already exists."));
    }
    Ok(())
}

pub(super) async fn get(
    State(app): State<App>,
    Extension(scope): Extension<Scope>,
    Path(RegistryPath { id, resource }): Path<RegistryPath>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (name, file) = npm_resource(&resource).ok_or_else(missing)?;
    match (scope, file) {
        (Scope::Project, Some(file)) => download(&app, headers, &id, name, file, &method).await,
        (Scope::Project, None) => project_metadata(&app, headers, &id, name, &method).await,
        _ => namespace_metadata(&app, headers, scope, &id, &resource, &method).await,
    }
}

fn npm_resource(resource: &str) -> Option<(&str, Option<&str>)> {
    let segments = usize::from(resource.starts_with('@'));
    if let Some((end, _)) = resource.match_indices('/').nth(segments) {
        let name = &resource[..end];
        let file = resource[end..].strip_prefix("/-/")?;
        let basename = if let Some((prefix, file)) = file.split_once('/') {
            let (scope, _) = name.split_once('/')?;
            if prefix != scope {
                return None;
            }
            file
        } else {
            file
        };
        if valid_name(name)
            && !basename.is_empty()
            && !matches!(basename, "." | "..")
            && file.len() <= 512
            && basename
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"-_.+".contains(&byte))
        {
            return Some((name, Some(file)));
        }
        return None;
    }
    valid_name(resource).then_some((resource, None))
}

async fn project_metadata(
    app: &App,
    headers: HeaderMap,
    id: &str,
    name: &str,
    method: &Method,
) -> WebResult<Response> {
    let (owner, project) = id.rsplit_once('/').unwrap_or(("", ""));
    let selected: Option<(i64, bool)> = sqlx::query_as(
        "SELECT p.namespace_id,EXISTS(SELECT FROM generic_packages x WHERE x.project_id=p.id
            AND x.package_type='npm' AND x.name=$4 AND x.status IN ('default','hidden','deprecated'))
         FROM forge_projects p WHERE p.ready AND (p.api_id=$1 OR p.id=forge_project_for_route($2,$3))",
    )
    .bind(id.parse::<i64>().ok())
    .bind(owner)
    .bind(project)
    .bind(name)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    if !selected.is_some_and(|(_, exists)| exists)
        && settings::npm_forwarding(app, &app.db, selected.map(|(namespace, _)| namespace)).await?
    {
        return Ok(metadata_redirect(name, method));
    }
    metadata(app, headers, Scope::Project, id, name, false).await
}

async fn namespace_metadata(
    app: &App,
    headers: HeaderMap,
    scope: Scope,
    id: &str,
    resource: &str,
    method: &Method,
) -> WebResult<Response> {
    let (name, file) = npm_resource(resource).ok_or_else(missing)?;
    let label = name
        .strip_prefix('@')
        .and_then(|name| name.split_once('/'))
        .map(|(scope, _)| scope);
    let group = matches!(scope, Scope::Group).then_some(id);
    let namespace = match (group, label) {
        (Some(group), _) => auth::group_namespace(&app.db, group).await?,
        (None, Some(label)) => auth::instance_namespace(&app.db, label).await?,
        (None, None) => None,
    };
    let candidates = if let Some(namespace) = namespace {
        auth::npm_catalog_projects(&app.db, namespace, name).await?
    } else {
        Vec::new()
    };
    if candidates.is_empty() {
        if group.is_some() {
            // Even an empty catalog must authenticate the group boundary.
            match grant(app, headers, scope, id, name, Permission::Read).await {
                Err(error) if error.1 == auth::NPM_CATALOG_MISS => {}
                Err(error) => return Err(error),
                Ok(access) if file.is_none() => {
                    return metadata_for_grant(app, access, name, false).await;
                }
                Ok(_) => return Err(missing()),
            }
        }
        return registry_miss(app, resource, method).await;
    }
    if file.is_some() {
        // Namespace endpoints do not host tarballs. Keep a locally known name private;
        // metadata already points the client to its project download endpoint.
        grant(app, headers, scope, id, name, Permission::Read).await?;
        return Err(missing());
    }
    if settings::npm_multi_project(app, &app.db, namespace).await? {
        return combined_metadata(
            app,
            &headers,
            group,
            label.unwrap_or_default(),
            name,
            &candidates,
        )
        .await;
    }
    metadata(app, headers, scope, id, name, false).await
}

async fn registry_miss(app: &App, resource: &str, method: &Method) -> WebResult<Response> {
    if settings::npm_forwarding(app, &app.db, None).await? {
        return Ok(metadata_redirect(resource, method));
    }
    Err(missing())
}

fn metadata_redirect(name: &str, method: &Method) -> Response {
    let destination = format!("https://registry.npmjs.org/{name}");
    let status = if *method == Method::HEAD {
        StatusCode::SEE_OTHER
    } else {
        StatusCode::FOUND
    };
    let body = format!("\"This resource has been moved temporarily to {destination}.\"");
    (
        status,
        [
            (header::LOCATION, destination.as_str()),
            (header::CONTENT_TYPE, "text/plain"),
        ],
        body,
    )
        .into_response()
}

pub(super) async fn tags(
    State(app): State<App>,
    Extension(scope): Extension<Scope>,
    Path(RegistryPath { id, resource }): Path<RegistryPath>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let name = resource.strip_suffix("/dist-tags").ok_or_else(missing)?;
    metadata(&app, headers, scope, &id, name, true).await
}

fn tag_address(resource: &str) -> WebResult<(&str, &str)> {
    let (name, tag) = resource.rsplit_once("/dist-tags/").ok_or_else(missing)?;
    if !valid_name(name) || !valid_tag(tag) {
        return Err(bad_request("Invalid npm package name or dist-tag"));
    }
    Ok((name, tag))
}

pub(super) async fn set_tag(
    State(app): State<App>,
    Extension(scope): Extension<Scope>,
    Path(RegistryPath { id, resource }): Path<RegistryPath>,
    request: Request,
) -> WebResult<StatusCode> {
    let (name, tag) = tag_address(&resource)?;
    let (parts, body) = request.into_parts();
    let bytes = to_bytes(body, 512)
        .await
        .map_err(|_| bad_request("Invalid npm dist-tag version"))?;
    let version: String =
        serde_json::from_slice(&bytes).map_err(|_| bad_request("Invalid npm dist-tag version"))?;
    if version.trim().is_empty() || version.len() > 255 {
        return Err(bad_request("Invalid npm dist-tag version"));
    }
    let mut access = grant(&app, parts.headers, scope, &id, name, Permission::Write).await?;
    super::protection::check_push(&app, &mut access, "npm", name).await?;
    let package: i64 = sqlx::query_scalar(
        "SELECT p.id FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='npm' AND p.name=$2 AND p.version=$3
           AND p.status IN ('default','hidden','deprecated') AND f.pending_delete_at IS NULL
         ORDER BY f.id LIMIT 1 FOR KEY SHARE OF p,f",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(version)
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    save_tags(&mut access, name, package, &[tag.to_owned()]).await?;
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn delete_tag(
    State(app): State<App>,
    Extension(scope): Extension<Scope>,
    Path(RegistryPath { id, resource }): Path<RegistryPath>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (name, tag) = tag_address(&resource)?;
    let mut access = grant(&app, headers, scope, &id, name, Permission::Maintain).await?;
    super::protection::check_push(&app, &mut access, "npm", name).await?;
    let removed = sqlx::query(
        "DELETE FROM npm_package_tags WHERE project_id=$1 AND package_name=$2 AND tag=$3",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(tag)
    .execute(&mut *access.tx)
    .await
    .map_err(internal)?;
    if removed.rows_affected() == 0 {
        return Err(missing());
    }
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn save_tags(
    access: &mut auth::Grant,
    name: &str,
    package: i64,
    tags: &[String],
) -> WebResult<()> {
    // CE moves a tag without changing its timestamp, which orders same-named tags across projects.
    sqlx::query(
        "INSERT INTO npm_package_tags(project_id,package_name,tag,package_id)
         SELECT $1,$2,tag,$3 FROM unnest($4::text[]) AS tag
         ON CONFLICT(project_id,package_name,tag) DO UPDATE SET package_id=EXCLUDED.package_id
         WHERE npm_package_tags.package_id<>EXCLUDED.package_id",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(package)
    .bind(tags)
    .execute(&mut *access.tx)
    .await
    .map_err(internal)?;
    Ok(())
}

async fn download(
    app: &App,
    headers: HeaderMap,
    id: &str,
    name: &str,
    file: &str,
    method: &Method,
) -> WebResult<Response> {
    // CE hides a private tarball from expired CI job credentials. Metadata
    // and publish still report authentication failures to the npm client.
    let conceal = !has_credential(&headers) || auth::bearer_job_token(&headers).is_some();
    let mut access = grant(
        app,
        headers.clone(),
        Scope::Project,
        id,
        name,
        Permission::Read,
    )
    .await
    .map_err(|error| {
        if conceal && error.0 == StatusCode::UNAUTHORIZED {
            missing()
        } else {
            error
        }
    })?;
    let file_data: Option<DownloadFile> = sqlx::query_as(
        "SELECT f.package_id,f.data,f.sha256,f.path,f.created_at,p.last_downloaded_at
         FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='npm' AND p.status IN ('default','hidden','deprecated')
           AND p.name=$2 AND f.path=$3 AND f.pending_delete_at IS NULL
         ORDER BY f.id DESC LIMIT 1",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(file)
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?;
    if let Some(file) = file_data {
        return respond(access, file, method, &headers, false).await;
    }
    // CE resolves the exact filename even during deferred deletion. A known
    // but no longer installable tarball must not redirect to another registry.
    let (namespace, pending): (i64, bool) = sqlx::query_as(
        "SELECT namespace_id,EXISTS(
            SELECT 1 FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
            WHERE p.project_id=$1 AND p.package_type='npm' AND p.name=$2 AND f.path=$3
              AND (p.pending_delete_at IS NOT NULL OR f.pending_delete_at IS NOT NULL)
         ) FROM forge_projects WHERE id=$1",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(file)
    .fetch_one(&mut *access.tx)
    .await
    .map_err(internal)?;
    if pending {
        return Err(missing());
    }
    if settings::npm_forwarding(app, &mut *access.tx, Some(namespace)).await? {
        return Ok(metadata_redirect(&format!("{name}/-/{file}"), method));
    }
    Err(missing())
}

fn has_credential(headers: &HeaderMap) -> bool {
    [
        "authorization",
        "private-token",
        "deploy-token",
        "job-token",
    ]
    .iter()
    .any(|name| headers.contains_key(*name))
}

#[derive(sqlx::FromRow)]
struct VersionRow {
    package_id: i64,
    project_id: i64,
    version: String,
    npm_manifest: Value,
    created_at: DateTime<Utc>,
    path: String,
    tags: sqlx::types::Json<Vec<PackageTag>>,
}

#[derive(Deserialize)]
struct PackageTag {
    name: String,
    updated_at: DateTime<Utc>,
}

async fn metadata(
    app: &App,
    headers: HeaderMap,
    scope: Scope,
    id: &str,
    name: &str,
    tags_only: bool,
) -> WebResult<Response> {
    if !valid_name(name) {
        return Err(missing());
    }
    let access = grant(app, headers, scope, id, name, Permission::Read)
        .await
        .map_err(|error| {
            if error.1 == auth::NPM_CATALOG_MISS {
                missing()
            } else {
                error
            }
        })?;
    metadata_for_grant(app, access, name, tags_only).await
}

async fn metadata_for_grant(
    app: &App,
    access: auth::Grant,
    name: &str,
    tags_only: bool,
) -> WebResult<Response> {
    metadata_response(app, name, version_rows(access, name).await?, tags_only)
}

async fn version_rows(mut access: auth::Grant, name: &str) -> WebResult<Vec<VersionRow>> {
    let rows = sqlx::query_as(
        "SELECT p.id AS package_id,$3::bigint AS project_id,p.version,p.npm_manifest,p.created_at,f.path,
            COALESCE((SELECT jsonb_agg(jsonb_build_object('name',tag,'updated_at',updated_at))
                FROM npm_package_tags WHERE package_id=p.id), '[]'::jsonb) AS tags
         FROM generic_packages p
         JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='npm' AND p.name=$2
           AND p.status IN ('default','hidden','deprecated') AND f.pending_delete_at IS NULL ORDER BY p.id",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(access.project.api_id)
    .fetch_all(&mut *access.tx)
    .await
    .map_err(internal)?;
    access.tx.commit().await.map_err(internal)?;
    Ok(rows)
}

async fn combined_metadata(
    app: &App,
    heads: &HeaderMap,
    group: Option<&str>,
    namespace: &str,
    name: &str,
    candidates: &[i64],
) -> WebResult<Response> {
    let headers = auth::with_bearer_job(heads.clone());
    let mut rows = Vec::new();
    let mut invalid = None;
    for candidate in candidates {
        match auth::npm_catalog_project(app, &headers, group, namespace, name, *candidate).await {
            Ok(access) => rows.extend(version_rows(access, name).await?),
            Err(error) if error.1 == auth::NPM_GROUP_HIDDEN || error.0.is_server_error() => {
                return Err(error);
            }
            Err(error) if error.0 == StatusCode::UNAUTHORIZED => invalid = Some(error),
            Err(error) if matches!(error.0, StatusCode::FORBIDDEN | StatusCode::NOT_FOUND) => {}
            Err(error) => return Err(error),
        }
    }
    if rows.is_empty() {
        if !has_credential(&headers) {
            return Err(WebError(
                StatusCode::UNAUTHORIZED,
                "Package authentication required",
            ));
        }
        return Err(invalid.unwrap_or_else(super::super::issues::forbidden));
    }
    rows.sort_by_key(|row| row.package_id);
    metadata_response(app, name, rows, false)
}

fn metadata_response(
    app: &App,
    name: &str,
    rows: Vec<VersionRow>,
    tags_only: bool,
) -> WebResult<Response> {
    if rows.is_empty() {
        return Err(missing());
    }
    let mut latest_tags: BTreeMap<String, (DateTime<Utc>, String)> = BTreeMap::new();
    for row in &rows {
        for tag in row.tags.iter() {
            if latest_tags
                .get(&tag.name)
                .is_none_or(|(updated, _)| *updated <= tag.updated_at)
            {
                latest_tags.insert(tag.name.clone(), (tag.updated_at, row.version.clone()));
            }
        }
    }
    let mut tags: BTreeMap<_, _> = latest_tags
        .into_iter()
        .map(|(name, (_, version))| (name, version))
        .collect();
    if let Some(latest) = rows
        .iter()
        .filter_map(|row| Version::parse(&row.version).ok())
        .max()
    {
        tags.entry("latest".to_owned())
            .or_insert_with(|| latest.to_string());
    }
    let entity = if tags_only {
        json!(tags)
    } else {
        let rows: BTreeMap<_, _> = rows
            .into_iter()
            .map(|row| (row.version.clone(), row))
            .collect();
        let mut versions = Map::new();
        let mut times = Map::new();
        let first = rows
            .values()
            .map(|row| row.created_at)
            .min()
            .expect("one version");
        let last = rows
            .values()
            .map(|row| row.created_at)
            .max()
            .expect("one version");
        times.insert(
            "created".to_owned(),
            json!(first.to_rfc3339_opts(SecondsFormat::Millis, true)),
        );
        times.insert(
            "modified".to_owned(),
            json!(last.to_rfc3339_opts(SecondsFormat::Millis, true)),
        );
        for row in rows.into_values() {
            let mut value = row.npm_manifest;
            value["name"] = json!(name);
            value["version"] = json!(row.version);
            value["dist"]["tarball"] = json!(format!(
                "{}api/v4/projects/{}/packages/npm/{name}/-/{}",
                app.origin, row.project_id, row.path
            ));
            times.insert(
                row.version.clone(),
                json!(row.created_at.to_rfc3339_opts(SecondsFormat::Millis, true)),
            );
            versions.insert(row.version, value);
        }
        json!({"name":name,"versions":versions,"dist-tags":tags,"time":times})
    };
    Ok(([(header::CACHE_CONTROL, "private, no-store")], Json(entity)).into_response())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_canonical_scoped_tarball_paths() {
        assert_eq!(
            npm_resource("@scope/-/-/@scope/--1.0.0.tgz"),
            Some(("@scope/-", Some("@scope/--1.0.0.tgz")))
        );
        assert_eq!(
            npm_resource("@scope/example/-/example-1.0.0.tgz"),
            Some(("@scope/example", Some("example-1.0.0.tgz")))
        );
        assert!(npm_resource("@scope/example/-/@other/example-1.0.0.tgz").is_none());
        assert!(npm_resource("@scope/example/-/@scope/../other.tgz").is_none());
    }

    #[test]
    fn forwards_valid_scoped_and_unscoped_metadata_to_the_public_registry() {
        for name in ["widget.v2+test", "@namespace/widget.v2+test"] {
            for (method, status) in [
                (Method::GET, StatusCode::FOUND),
                (Method::HEAD, StatusCode::SEE_OTHER),
            ] {
                let response = metadata_redirect(name, &method);
                assert_eq!(response.status(), status);
                assert_eq!(
                    response.headers()[header::LOCATION],
                    format!("https://registry.npmjs.org/{name}")
                );
            }
        }
        for name in [
            "@group/widget/child",
            "widget/child",
            "..",
            "widget?query=x",
        ] {
            assert!(!valid_name(name));
        }
    }
}
