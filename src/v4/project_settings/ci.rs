//! GitLab FOSS projects/settings/ci_cd/show and its original Vue applications.
use super::{
    App, HeaderMap, Path, State, WebResult, access, escape, page_locale, stock_shell, write,
};
use crate::{
    access::{internal, missing},
    sessions,
    v4::{bad_request, project_creation::WriteError, project_summary},
};
use axum::{
    Form,
    response::{Redirect, Response},
};
use serde_json::json;
use std::collections::HashMap;

pub(super) async fn page(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let (actor, p) = access(&app, &headers, &owner, &slug).await?;
    let info = project_summary::full(&app, &actor, &p).await?;
    let enabled: bool =
        sqlx::query_scalar("SELECT keep_latest_artifact FROM ci_artifact_settings WHERE singleton")
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    let checked = |key: &str| {
        if info[key] == true {
            " checked=\"checked\""
        } else {
            ""
        }
    };
    let path = escape(&format!("{}/{}", p.owner, p.name));
    let timeout = info["build_timeout"].as_i64().ok_or_else(missing)?;
    let timeout = if timeout % 3600 == 0 {
        format!("{}h", timeout / 3600)
    } else if timeout % 60 == 0 {
        format!("{}m", timeout / 60)
    } else {
        timeout.to_string()
    };
    let body = format!(
        include_str!("../../../web/project_settings/ci.html"),
        path = path,
        id = p.api_id,
        timeout = timeout,
        public_jobs = checked("public_jobs"),
        forward = checked("ci_forward_deployment_enabled"),
        rollback = checked("ci_forward_deployment_rollback_allowed"),
        caches = checked("ci_separated_caches"),
        artifacts = if enabled {
            format!(
                include_str!("../../../web/project_settings/artifacts.html"),
                path = path
            )
        } else {
            String::new()
        }
    );
    let mut assets = stock_shell::scripts(&["pages.projects.settings.ci_cd.show"]);
    assets.push_str(super::SETTINGS_STYLE);
    stock_shell::render(
        &app,
        &p,
        &actor,
        stock_shell::Page {
            active: "ci_cd",
            lang: page_locale(&headers),
            title: "CI/CD",
            id: "projects:settings:ci_cd:show",
            body: &body,
            assets: &assets,
            reference: None,
            type_id: "",
            globals: None,
        },
    )
    .await
}

pub(super) async fn save(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
    Form(input): Form<HashMap<String, String>>,
) -> Result<Redirect, WriteError> {
    if !sessions::same_origin(&app, &headers) {
        return Err(missing().into());
    }
    let (_, p) = access(&app, &headers, &owner, &slug).await?;
    let checked = |name: &str| input.get(name).is_some_and(|s| s == "1");
    let timeout = input
        .get("project[build_timeout_human_readable]")
        .ok_or_else(|| bad_request("Missing timeout"))?;
    let seconds = crate::ci::artifact_expiry::seconds(timeout)
        .ok()
        .flatten()
        .filter(|n| n.fract() == 0.0)
        .ok_or_else(|| bad_request("Invalid timeout"))?;
    let changes = json!({
        "build_timeout":seconds as i32,
        "public_jobs":checked("project[public_builds]"),
        "ci_forward_deployment_enabled":checked("project[ci_cd_settings_attributes][forward_deployment_enabled]"),
        "ci_forward_deployment_rollback_allowed":checked("project[ci_cd_settings_attributes][forward_deployment_rollback_allowed]"),
        "ci_separated_caches":checked("project[ci_separated_caches]"),
    });
    write::change(app, headers, &p, changes, None).await?;
    Ok(Redirect::to(&format!(
        "/{}/{}/-/settings/ci_cd#js-general-pipeline-settings",
        p.owner, p.name
    )))
}
