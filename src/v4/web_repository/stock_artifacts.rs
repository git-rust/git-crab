use super::stock_shell;
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    sessions,
    v4::{ci_visibility, readable_repository},
    web::escape,
};
use axum::{
    extract::{Path, State},
    http::HeaderMap,
    response::Response,
};

const ENTRY: &str = "/assets/webpack/pages.projects.artifacts.635ded8f.chunk.js";
const ASSETS: &str = r#"
<script defer src="/assets/webpack/31663.61673d72.chunk.js"></script>
<script defer src="/assets/webpack/40766.1f98c195.chunk.js"></script>
<script defer src="/assets/webpack/pages.projects.artifacts.635ded8f.chunk.js"></script>
"#;

pub(super) fn enabled(app: &App) -> bool {
    stock_shell::enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(ENTRY))
}

pub(crate) async fn page(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Response> {
    if !enabled(&app) {
        return Err(missing());
    }
    let (project, repo) = readable_repository(&app, &headers, &format!("{owner}/{name}")).await?;
    if repo.permission < Permission::Read || repo.actor.is_empty() {
        return Err(missing());
    }
    ci_visibility::existing_reader(&app.db, &project).await?;
    let can_destroy = if repo.permission >= Permission::Maintain {
        sqlx::query_scalar(
            "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
        )
        .bind(project.id)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?
    } else {
        false
    };
    let project_path = format!("{}/{}", project.owner, project.name);
    let body = format!(
        r#"<div id="js-artifact-management" data-project-path="{}"
data-project-id="{}" data-can-destroy-artifacts="{can_destroy}" data-job-artifacts-count-limit="100"></div>"#,
        escape(&project_path),
        project.api_id,
    );
    stock_shell::render(
        &app,
        &project,
        &repo.actor,
        stock_shell::Page {
            lang: sessions::page_locale(&headers),
            active: "project_artifacts",
            body: &body,
            assets: ASSETS,
            id: "projects:artifacts:index",
            type_id: "",
            title: "Artifacts",
            reference: None,
            globals: None,
        },
    )
    .await
}
