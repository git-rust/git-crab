//! Global built-in file templates imported from GitLab FOSS CE 19.6.2.
use super::Pagination;
use crate::{
    App,
    access::{WebResult, missing},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    response::Response,
    routing::get,
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::sync::LazyLock;

#[derive(Deserialize, Serialize)]
struct Template {
    name: String,
    content: String,
}

fn parse(source: &'static str) -> Vec<Template> {
    serde_json::from_str(source).expect("valid built-in template catalogue")
}

static CI: LazyLock<Vec<Template>> = LazyLock::new(|| parse(include_str!("gitlab_ci_ymls.json")));
static DOCKER: LazyLock<Vec<Template>> = LazyLock::new(|| parse(include_str!("dockerfiles.json")));
static IGNORE: LazyLock<Vec<Template>> = LazyLock::new(|| parse(include_str!("gitignores.json")));

pub(super) fn routes() -> Router<App> {
    let mut routes = Router::new()
        .route("/templates/licenses", get(licenses))
        .route("/templates/licenses/{key}", get(license));
    for kind in ["gitlab_ci_ymls", "dockerfiles", "gitignores"] {
        routes = routes
            .route(
                &format!("/templates/{kind}"),
                get(list).layer(Extension(kind)),
            )
            .route(
                &format!("/templates/{kind}/{{name}}"),
                get(show).layer(Extension(kind)),
            );
    }
    routes
}

fn catalogue(kind: &str) -> WebResult<&'static [Template]> {
    match kind {
        "gitlab_ci_ymls" => Ok(&CI),
        "dockerfiles" => Ok(&DOCKER),
        "gitignores" => Ok(&IGNORE),
        _ => Err(missing()),
    }
}

async fn list(
    State(app): State<App>,
    Extension(kind): Extension<&'static str>,
    OriginalUri(uri): OriginalUri,
    Query(params): Query<Pagination>,
) -> WebResult<Response> {
    let page = params.validate()?;
    let available = catalogue(kind)?;
    // The global finder resolves SAST by name from Security/, while the list
    // walks only General, Pages, Verify and autodeploy.
    let items = available
        .iter()
        .filter(|t| !(kind == "gitlab_ci_ymls" && t.name == "SAST"))
        .map(|t| json!({"name":t.name,"key":t.name}))
        .collect::<Vec<_>>();
    let total = items.len() as u64;
    page.response(&app.origin, &uri, page.slice(items), total)
}

async fn show(
    Extension(kind): Extension<&'static str>,
    Path(name): Path<String>,
) -> WebResult<Json<&'static Template>> {
    if !name
        .chars()
        .all(|c| c.is_alphanumeric() || matches!(c, '_' | '-' | '.'))
    {
        return Err(missing());
    }
    catalogue(kind)?
        .iter()
        .find(|template| template.name == name)
        .map(Json)
        .ok_or_else(missing)
}

pub(super) fn editor(project: i64) -> serde_json::Value {
    let items = |templates: &[Template]| {
        templates
            .iter()
            .filter(|t| t.name != "SAST")
            .map(|t| json!({"name":t.name,"key":t.name,"id":t.name,"project_id":project}))
            .collect::<Vec<_>>()
    };
    json!({"gitlab_ci_ymls":{"General":items(&CI)},"dockerfile_names":{"General":items(&DOCKER)},"gitignore_names":{"Languages":items(&IGNORE)},"licenses":{}})
}

pub(super) fn built_in(kind: &str, name: &str) -> Option<&'static str> {
    catalogue(kind)
        .ok()?
        .iter()
        .find(|t| t.name == name)
        .map(|t| t.content.as_str())
}

static LICENSES: LazyLock<Vec<serde_json::Value>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("licenses.json")).expect("valid license catalogue")
});

pub(in crate::v4) fn bsd_license(text: &str) -> Option<&'static str> {
    let template = LICENSES.iter().find(|row| row["key"] == "bsd-3-clause")?;
    let marker = "Redistribution and use in source and binary forms";
    let (_, expected) = template["content"].as_str()?.split_once(marker)?;
    let (header, body) = text.split_once(marker)?;
    // The title and copyright notice vary. Match the complete conditions
    // and disclaimer, allowing wrapped lines and different spacing.
    if header.trim().lines().map(str::trim).all(|line| {
        line.is_empty() || line == "BSD 3-Clause License" || line.starts_with("Copyright ")
    }) && body.split_whitespace().eq(expected.split_whitespace())
    {
        template["name"].as_str()
    } else {
        None
    }
}

#[cfg(test)]
#[test]
fn recognizes_bsd_terms_without_relying_on_the_filename() {
    let bsd = LICENSES
        .iter()
        .find(|row| row["key"] == "bsd-3-clause")
        .unwrap();
    let text = bsd["content"]
        .as_str()
        .unwrap()
        .split_once("Redistribution")
        .unwrap()
        .1;
    let license = format!("Copyright 2024 Example\n\nRedistribution{text}");
    assert_eq!(
        bsd_license(&license),
        Some(r#"BSD 3-Clause "New" or "Revised" License"#)
    );
    assert!(bsd_license(&license.replace("Neither", "Only")).is_none());
    assert!(bsd_license("An unrelated LICENSE").is_none());
}

#[derive(Deserialize)]
struct LicenseSearch {
    #[serde(flatten)]
    pagination: Pagination,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    popular: Option<bool>,
}

async fn licenses(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<LicenseSearch>,
) -> WebResult<Response> {
    let page = q.pagination.validate()?;
    let rows = LICENSES
        .iter()
        .filter(|license| {
            q.popular
                .is_none_or(|popular| license["popular"] == popular)
        })
        .collect::<Vec<_>>();
    let total = rows.len() as u64;
    page.response(&app.origin, &uri, page.slice(rows), total)
}

#[derive(Deserialize)]
struct LicenseOptions {
    fullname: Option<String>,
    project: Option<String>,
}

async fn license(
    State(app): State<App>,
    headers: axum::http::HeaderMap,
    Path(key): Path<String>,
    Query(q): Query<LicenseOptions>,
) -> WebResult<Json<serde_json::Value>> {
    let mut entry = LICENSES
        .iter()
        .find(|row| row["key"] == key)
        .cloned()
        .ok_or_else(missing)?;
    let viewer = super::viewer(&app, &headers).await?;
    let fullname = match q.fullname.filter(|v| !v.is_empty()) {
        None if !viewer.is_empty() => sqlx::query_scalar(
            "SELECT coalesce(display_name,username) FROM accounts WHERE username=$1",
        )
        .bind(&viewer)
        .fetch_optional(&app.db)
        .await
        .map_err(crate::access::internal)?,
        value => value,
    };
    let year = chrono::DateTime::<chrono::Utc>::from(std::time::SystemTime::now())
        .format("%Y")
        .to_string();
    let mut content = entry["content"].as_str().ok_or_else(missing)?.to_owned();
    for field in ["[year]", "<year>", "[yyyy]", "{year}"] {
        content = content.replace(field, &year);
    }
    if let Some(project) = q.project.filter(|v| !v.is_empty()) {
        for field in [
            "[project]",
            "[description]",
            "<one line to give the program's name and a brief idea of what it does.>",
            "<one line to give the library's name and a brief idea of what it does.>",
        ] {
            content = content.replace(field, &project);
        }
    }
    if let Some(name) = fullname {
        for field in [
            "[fullname]",
            "<name of author>",
            "[name of copyright owner]",
        ] {
            content = content.replace(field, &name);
        }
    }
    entry["content"] = json!(content);
    Ok(Json(entry))
}
