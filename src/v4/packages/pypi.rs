//! Project-scoped Python package uploads and the PEP 503 / 691 Simple API.
use super::{bad_request, formats, settings};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    web::escape,
};
use axum::{
    Json, Router,
    extract::{Path, Request, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use regex::Regex;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::sync::LazyLock;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/packages/pypi", post(upload))
        .route("/projects/{id}/packages/pypi/", post(upload))
        .route("/projects/{id}/packages/pypi/simple", get(index))
        .route("/projects/{id}/packages/pypi/simple/", get(index))
        .route("/projects/{id}/packages/pypi/simple/{name}", get(versions))
        .route("/projects/{id}/packages/pypi/simple/{name}/", get(versions))
        .route(
            "/projects/{id}/packages/pypi/files/{sha256}/{file}",
            get(download),
        )
        .layer(axum::middleware::map_response(formats::challenge))
}

fn normalize(name: &str) -> String {
    static SEPARATOR: LazyLock<Regex> = LazyLock::new(|| Regex::new("[-_.]+").unwrap());
    SEPARATOR.replace_all(name, "-").to_ascii_lowercase()
}

fn valid_name(name: &str) -> bool {
    static NAME: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$").unwrap());
    name.len() <= 255 && NAME.is_match(name)
}

// Packages::Pypi::Metadatum truncates long descriptive fields, counting
// characters and including the ellipsis in the limit.
fn truncate_metadata(key: &str, text: &mut String) {
    let limit = match key {
        "requires_python" | "summary" => 255,
        "metadata_version" => 16,
        "author_email" => 2048,
        "description" => 4000,
        "description_content_type" => 128,
        "keywords" => 1024,
        _ => return,
    };
    if text.chars().nth(limit).is_some() {
        text.truncate(text.char_indices().nth(limit - 3).unwrap().0);
        text.push_str("...");
    }
}

async fn upload(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    let (mut access, data) = formats::upload(&app, &headers, &id, request).await?;
    let mut form = formats::multipart(&headers, data).await?;
    let invalid = |_| bad_request("Invalid PyPI upload");
    let mut content = None;
    let mut fields = serde_json::Map::new();
    while let Some(field) = form.next_field().await.map_err(invalid)? {
        match field.name() {
            Some("content") => {
                if content.is_some() {
                    return Err(bad_request("Multiple content fields"));
                }
                let filename = field
                    .file_name()
                    .ok_or_else(|| bad_request("Missing filename"))?
                    .to_owned();
                content = Some((filename, field.bytes().await.map_err(invalid)?));
            }
            Some(
                key @ ("name"
                | "version"
                | "requires_python"
                | "sha256_digest"
                | "md5_digest"
                | "metadata_version"
                | "author_email"
                | "description"
                | "description_content_type"
                | "summary"
                | "keywords"),
            ) => {
                let key = key.to_owned();
                let mut text = field.text().await.map_err(invalid)?;
                truncate_metadata(&key, &mut text);
                if text.contains('\0') || fields.insert(key, Value::String(text)).is_some() {
                    return Err(bad_request("Invalid PyPI metadata"));
                }
            }
            _ => {}
        }
    }
    let Some((filename, data)) = content else {
        return Ok(crate::v4::parameter_error("content is missing").into_response());
    };
    let metadata = Value::Object(fields);
    let (name, version) = match (metadata["name"].as_str(), metadata["version"].as_str()) {
        (Some(name), Some(version)) => (name, version),
        (None, None) => {
            return Ok(
                crate::v4::parameter_error("name is missing, version is missing").into_response(),
            );
        }
        (None, _) => return Ok(crate::v4::parameter_error("name is missing").into_response()),
        (_, None) => return Ok(crate::v4::parameter_error("version is missing").into_response()),
    };

    static FILE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$").unwrap());
    // PEP 440, including epochs, pre/post releases and local versions.
    static VERSION: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?i-u)^v?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*",
            r"(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?",
            r"(?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?",
            r"(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?$"
        ))
        .unwrap()
    });
    if !valid_name(name)
        || version.len() > 255
        || !VERSION.is_match(version)
        || filename.len() > 255
        || !FILE.is_match(&filename)
    {
        return Err(bad_request("Invalid PyPI metadata"));
    }
    if metadata["sha256_digest"]
        .as_str()
        .is_some_and(|sha| sha.len() != 64 || !sha.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Ok(crate::v4::parameter_error("sha256_digest is invalid").into_response());
    }
    if metadata["sha256_digest"]
        .as_str()
        .is_some_and(|digest| !digest.eq_ignore_ascii_case(&format!("{:x}", Sha256::digest(&data))))
        || metadata["md5_digest"].as_str().is_some_and(|digest| {
            !digest.eq_ignore_ascii_case(&format!("{:x}", md5::compute(&data)))
        })
    {
        return Err(bad_request("Package digest mismatch"));
    }
    formats::publish(
        &app,
        &mut access,
        formats::Artifact {
            kind: "pypi",
            name,
            version,
            path: &filename,
            data: &data,
            metadata: &metadata,
            replace: false,
        },
    )
    .await?;
    access.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(json!({"message":"201 Created"}))).into_response())
}

fn wants_json(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::ACCEPT)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|accept| accept.split(','))
        .map(|part| part.trim())
        .any(|media| {
            media.starts_with("application/vnd.pypi.simple.v1+json")
                || media.starts_with("application/vnd.pypi.simple.latest+json")
        })
}

fn simple_json(data: Value) -> Response {
    (
        [
            (
                header::CONTENT_TYPE,
                "application/vnd.pypi.simple.v1+json; charset=utf-8",
            ),
            (header::VARY, "Accept"),
            (header::CACHE_CONTROL, "max-age=0, private, must-revalidate"),
        ],
        Json(data),
    )
        .into_response()
}

fn link(url: &str, requires_python: &str, text: &str) -> String {
    format!(
        r#"<a href="{}" data-requires-python="{}">{}</a>"#,
        escape(url),
        escape(requires_python),
        escape(text)
    )
}

fn simple_html(title: &str, links: String) -> Response {
    let title = escape(title);
    let html = format!(
        r#"<!DOCTYPE html>
        <html>
          <head>
            <title>Links for {title}</title>
          </head>
          <body>
            <h1>Links for {title}</h1>
            {links}
          </body>
        </html>
"#
    );
    (
        [
            (header::CONTENT_TYPE, "text/html; charset=utf-8"),
            (header::VARY, "Accept"),
            (header::CACHE_CONTROL, "max-age=0, private, must-revalidate"),
        ],
        html,
    )
        .into_response()
}

async fn index(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut access = formats::read(&app, &headers, &id).await?;
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT DISTINCT ON (p.id) p.name, COALESCE(f.metadata->>'requires_python','')
         FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='pypi' AND p.status='default'
           AND f.pending_delete_at IS NULL ORDER BY p.id,f.id DESC",
    )
    .bind(access.project.id)
    .fetch_all(&mut *access.tx)
    .await
    .map_err(internal)?;
    if wants_json(&headers) {
        let names = rows
            .iter()
            .map(|(name, _)| normalize(name))
            .collect::<std::collections::BTreeSet<_>>();
        let projects = names
            .into_iter()
            .map(|name| json!({"name":name}))
            .collect::<Vec<_>>();
        return Ok(simple_json(
            json!({"meta":{"api-version":"1.0"},"projects":projects}),
        ));
    }
    let title: String =
        sqlx::query_scalar("SELECT COALESCE(display_name,name) FROM forge_projects WHERE id=$1")
            .bind(access.project.id)
            .fetch_one(&mut *access.tx)
            .await
            .map_err(internal)?;
    let base = format!(
        "{}api/v4/projects/{}/packages/pypi/simple",
        app.origin, access.project.api_id
    );
    let links = rows
        .into_iter()
        .map(|(name, requires)| link(&format!("{base}/{}", normalize(&name)), &requires, &name))
        .collect();
    Ok(simple_html(&title, links))
}

#[derive(sqlx::FromRow)]
struct Distribution {
    name: String,
    path: String,
    sha256: String,
    requires_python: String,
}

async fn versions(
    State(app): State<App>,
    Path((id, name)): Path<(String, String)>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut access = formats::read(&app, &headers, &id).await?;
    let absent = WebError(StatusCode::NOT_FOUND, "404 Package Not Found");
    if !valid_name(&name) {
        return Err(absent);
    }
    let normalized = name.to_ascii_lowercase();
    let rows: Vec<Distribution> = sqlx::query_as(
        "SELECT p.name, f.path, f.sha256, COALESCE(f.metadata->>'requires_python','') AS requires_python
         FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='pypi' AND p.status='default'
           AND f.pending_delete_at IS NULL AND lower(regexp_replace(p.name,'[-_.]+','-','g'))=$2
         ORDER BY p.id,f.id")
        .bind(access.project.id).bind(&normalized).fetch_all(&mut *access.tx).await.map_err(internal)?;
    let Some(first) = rows.first() else {
        // Clients may retain custom token headers across redirects. Only
        // anonymous and standard authorization requests can leave this host.
        if ["private-token", "deploy-token", "job-token"]
            .iter()
            .any(|key| headers.contains_key(*key))
        {
            return Err(absent);
        }
        let namespace = sqlx::query_scalar("SELECT namespace_id FROM forge_projects WHERE id=$1")
            .bind(access.project.id)
            .fetch_one(&mut *access.tx)
            .await
            .map_err(internal)?;
        if !settings::forwarding(
            &app,
            &mut *access.tx,
            Some(namespace),
            settings::Forwarding::Pypi,
        )
        .await?
        {
            return Err(absent);
        }
        // Build from the validated path segment alone, never the incoming
        // URI, query parameters, cookies or credentials.
        let destination = format!("https://pypi.org/simple/{name}/");
        let body = format!("\"This resource has been moved temporarily to {destination}.\"");
        let status = if method == Method::HEAD {
            StatusCode::SEE_OTHER
        } else {
            StatusCode::FOUND
        };
        return Ok((
            status,
            [
                (header::LOCATION, destination.as_str()),
                (header::CONTENT_TYPE, "text/plain"),
                (header::CACHE_CONTROL, "no-store"),
                (header::REFERRER_POLICY, "no-referrer"),
            ],
            body,
        )
            .into_response());
    };
    let base = format!(
        "{}api/v4/projects/{}/packages/pypi/files",
        app.origin, access.project.api_id
    );
    let url =
        |row: &Distribution| format!("{base}/{}/{}#sha256={}", row.sha256, row.path, row.sha256);
    if wants_json(&headers) {
        let files = rows
            .iter()
            .map(|row| {
                let mut file =
                    json!({"filename":row.path,"url":url(row),"hashes":{"sha256":row.sha256}});
                if !row.requires_python.trim().is_empty() {
                    file["requires-python"] = json!(row.requires_python);
                }
                file
            })
            .collect::<Vec<_>>();
        return Ok(simple_json(
            json!({"meta":{"api-version":"1.0"},"name":normalized,"files":files}),
        ));
    }
    let links = rows
        .iter()
        .map(|row| link(&url(row), &row.requires_python, &row.path))
        .collect();
    Ok(simple_html(&first.name, links))
}

async fn download(
    State(app): State<App>,
    Path((id, sha256, file)): Path<(String, String, String)>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut access = formats::read(&app, &headers, &id).await?;
    let file_id = sqlx::query_scalar(
        "SELECT f.id FROM generic_packages p JOIN generic_package_files f ON f.package_id=p.id
         WHERE p.project_id=$1 AND p.package_type='pypi' AND p.status='default'
           AND f.pending_delete_at IS NULL AND f.sha256=$2 AND f.path=$3
         ORDER BY f.id DESC LIMIT 1",
    )
    .bind(access.project.id)
    .bind(sha256)
    .bind(file)
    .fetch_optional(&mut *access.tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::NOT_FOUND, "404 Not found"))?;
    formats::download_id(access, "pypi", file_id, &method, &headers).await
}
