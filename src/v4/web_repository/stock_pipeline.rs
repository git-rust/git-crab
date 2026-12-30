use super::stock_shell;
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    ci::OverrideRole,
    sessions,
    v4::{ci_visibility, issues, pipelines::test_reports, readable_repository},
    web::escape,
};
use axum::{
    Json,
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Response},
};
use std::collections::BTreeMap;

const ENTRY: &str = "/assets/webpack/pages.projects.pipelines.show.34e10166.chunk.js";
const ASSETS: &str = include_str!("stock_pipeline_assets.html");
const NEW_ENTRY: &str = "/assets/webpack/pages.projects.pipelines.new.f2666dd4.chunk.js";

pub(in crate::v4) fn new_enabled(app: &App) -> bool {
    stock_shell::enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(NEW_ENTRY))
}

pub(in crate::v4) async fn index(
    app: &App,
    headers: &HeaderMap,
    ctx: &issues::Context,
    uri: &Uri,
) -> WebResult<Response> {
    let project = &ctx.project;
    ci_visibility::existing_reader(&app.db, project).await?;
    let (_, repo) = crate::v4::open_repository(app, ctx.actor.clone(), project.clone())?;
    let (has_ci, can_create) =
        crate::v4::pipeline_index::configuration_for(app, project, &repo).await?;
    let path = escape(&format!("{}/{}", project.owner, project.name));
    let iid:bool=sqlx::query_scalar("SELECT coalesce(profile_details->>'visibility_pipeline_id_type'='iid',false) FROM accounts WHERE username=$1")
        .bind(&ctx.actor).fetch_one(&app.db).await.map_err(internal)?;
    let params = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .filter(|(k, _)| {
            matches!(
                k.as_ref(),
                "scope" | "status" | "source" | "ref" | "username" | "page" | "before" | "after"
            )
        })
        .collect::<BTreeMap<_, _>>();
    let body = format!(
        include_str!("../../../web/pipelines.html"),
        path = path,
        project_id = project.api_id,
        branch = escape(&project.default_branch),
        has_ci = has_ci,
        templates = if can_create && !has_ci {
            escape(include_str!("../../../web/ci_templates.json"))
        } else {
            "[]".to_owned()
        },
        can_create = can_create,
        id_type = if iid { "iid" } else { "id" },
        reset_path = if can_create {
            format!("/{path}/-/settings/ci_cd/reset_cache")
        } else {
            String::new()
        },
        params = escape(&serde_json::to_string(&params).map_err(internal)?),
    );
    let assets = format!(
        r#"<link rel="stylesheet" href="/assets/page_bundles/pipelines-970352b2949b9e2c3b07b26ab60ad7b8f672fa113f6346079a05fa2984a79f34.css">
<link rel="stylesheet" href="/assets/page_bundles/ci_status-a006c60710290cfcd08d0078175fd4a707bd5222916575db6bd236cbd8a8bbe8.css">{}"#,
        stock_shell::scripts(&["pages.projects.pipelines.index"])
    );
    stock_shell::render(
        app,
        project,
        &ctx.actor,
        stock_shell::Page {
            lang: sessions::page_locale(headers),
            active: "pipelines",
            body: &body,
            assets: &assets,
            id: "projects:pipelines:index",
            type_id: "",
            title: "Pipelines",
            reference: None,
            globals: None,
        },
    )
    .await
}

pub(crate) async fn editor(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    uri: &Uri,
) -> WebResult<Response> {
    let (project, repo) = crate::v4::ci_lint::editor_repository(app, headers, path).await?;
    let initial = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .find(|(key, _)| key == "branch_name")
        .map(|(_, branch)| branch)
        .unwrap_or_default();
    let refs = repo
        .read(
            &["for-each-ref", "--format=.", "refs/heads/"],
            crate::repository::LIST_LIMIT,
        )
        .await?;
    let body = format!(
        include_str!("../../../web/pipeline_editor.html"),
        path = escape(&format!("{}/{}", project.owner, project.name)),
        branch = escape(&project.default_branch),
        initial = escape(&initial),
        branches = refs.iter().filter(|&&byte| byte == b'\n').count(),
    );
    let assets = format!(
        r#"<link rel="stylesheet" href="/assets/page_bundles/editor-44f6ab0754ea16005ebcdfca3dd42a02fc986ba7abc951cd8ffd0f61cd4770cf.css">
<link rel="stylesheet" href="/assets/page_bundles/pipelines-970352b2949b9e2c3b07b26ab60ad7b8f672fa113f6346079a05fa2984a79f34.css">
<link rel="stylesheet" href="/assets/page_bundles/pipeline_editor-29fc943a0002301b10d9af334d51ef1d99a77817eadb3c8d8461dfeb5348577d.css">{}"#,
        stock_shell::scripts(&["pages.projects.ci.pipeline_editor.show"])
    );
    stock_shell::render(
        app,
        &project,
        &repo.actor,
        stock_shell::Page {
            lang: sessions::page_locale(headers),
            active: "pipeline_editor",
            body: &body,
            assets: &assets,
            id: "projects:ci:pipeline_editor:show",
            type_id: "",
            title: "Pipeline editor",
            reference: None,
            globals: None,
        },
    )
    .await
}

pub(in crate::v4) async fn new_page(
    app: &App,
    headers: &HeaderMap,
    ctx: &issues::Context,
    uri: &Uri,
    variable_role: OverrideRole,
) -> WebResult<Response> {
    let project = &ctx.project;
    let project_path = format!("{}/{}", project.owner, project.name);
    let url = stock_shell::with_path(&app.origin, project_path.split('/'))?;
    let root = escape(url.path());
    let default_branch = &project.default_branch;
    let mut reference = default_branch.as_str().into();
    let mut variables = BTreeMap::new();
    let mut files = BTreeMap::new();
    for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if key == "ref" {
            reference = value;
        } else if let Some(name) = key
            .strip_prefix("var[")
            .and_then(|name| name.strip_suffix(']'))
        {
            variables.insert(name.to_owned(), value);
        } else if let Some(name) = key
            .strip_prefix("file_var[")
            .and_then(|name| name.strip_suffix(']'))
        {
            files.insert(name.to_owned(), value);
        }
    }
    let can_set = variable_role.allows(ctx.permission);
    let role = match ctx.permission {
        Permission::Manage => "Owner",
        Permission::Maintain => "Maintainer",
        _ => "Developer",
    };
    let lang = sessions::page_locale(headers);
    let (title, heading) = if lang == "ru" {
        ("Новый конвейер", "Запустить новый конвейер")
    } else {
        ("New pipeline", "Run new pipeline")
    };
    let body = format!(
        r#"<header class="gl-mt-2 gl-mb-5"><h1 class="gl-heading-1 !gl-m-0" data-testid="page-heading">{heading}</h1></header>
<div id="js-new-pipeline" data-project-id="{id}" data-project-path="{project_path}"
 data-default-branch="{default_branch}" data-ref-param="{reference}"
 data-var-param="{variables}" data-file-param="{files}"
 data-pipelines-path="{root}/-/pipelines" data-pipeline-editor-path="{root}/-/ci/editor"
 data-can-view-pipeline-editor="false" data-can-set-pipeline-variables="{can_set}"
 data-settings-link="{root}/-/settings/ci_cd" data-user-role="{role}" data-max-warnings="25"></div>"#,
        id = project.api_id,
        project_path = escape(&project_path),
        default_branch = escape(default_branch),
        reference = escape(&reference),
        variables = escape(&serde_json::to_string(&variables).map_err(internal)?),
        files = escape(&serde_json::to_string(&files).map_err(internal)?),
    );
    let assets = format!(
        r#"<script defer src="/assets/webpack/59152.420969e2.chunk.js"></script>
<script defer src="{NEW_ENTRY}"></script>"#,
    );
    stock_shell::render(
        app,
        project,
        &ctx.actor,
        stock_shell::Page {
            lang,
            active: "build/pipelines",
            body: &body,
            assets: &assets,
            id: "projects:pipelines:new",
            type_id: "projects:pipelines",
            title,
            reference: None,
            globals: None,
        },
    )
    .await
}

#[derive(Clone, Copy)]
pub(crate) enum Read {
    Page,
    TestSummary,
    TestSuite,
}

pub(crate) fn read_action(app: &App, reference: &str) -> Option<(i64, Read)> {
    let (id, suffix) = reference.split_once('/').unwrap_or((reference, ""));
    let id = id.parse().ok().filter(|id| *id > 0)?;
    let action = match suffix {
        "tests/summary.json" => Read::TestSummary,
        "tests/suite.json" => Read::TestSuite,
        "" | "test_report" | "builds" | "failures" | "manual_variables"
            if stock_shell::enabled(app)
                && app
                    .stock_ce_assets
                    .as_ref()
                    .is_some_and(|assets| assets.contains(ENTRY)) =>
        {
            Read::Page
        }
        _ => return None,
    };
    Some((id, action))
}

pub(crate) async fn read(
    app: &App,
    headers: &HeaderMap,
    route: &str,
    id: i64,
    action: Read,
    uri: &Uri,
) -> WebResult<Response> {
    let response = match action {
        Read::Page => return page(app, headers, route, id).await,
        Read::TestSummary => test_reports::web_summary(app, headers, route, id).await,
        Read::TestSuite => {
            test_reports::web_suite(app, headers, route, id, uri.query().unwrap_or_default()).await
        }
    };
    let value = match response {
        Ok(value) => value,
        Err(error) if matches!(action, Read::TestSuite) && error.0 == StatusCode::NOT_FOUND => {
            return Ok(StatusCode::NOT_FOUND.into_response());
        }
        Err(error) => return Err(error),
    };
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response())
}

#[derive(sqlx::FromRow)]
struct Pipeline {
    iid: i64,
    sha: String,
    jobs: i64,
    failures: i64,
    variables: i64,
    config_error: Option<String>,
}

async fn page(app: &App, headers: &HeaderMap, route: &str, id: i64) -> WebResult<Response> {
    let (project, repo) = readable_repository(app, headers, route).await?;
    ci_visibility::existing_reader(&app.db, &project).await?;
    let pipeline: Pipeline = sqlx::query_as(
        "SELECT p.iid,p.sha,p.config_error,
           (SELECT count(*) FROM ci_jobs j WHERE j.pipeline_id=p.id AND NOT j.retried) AS jobs,
           (SELECT count(*) FROM ci_jobs j WHERE j.pipeline_id=p.id AND NOT j.retried
                AND j.bridge_includes IS NULL AND j.status='failed') AS failures,
           (SELECT count(*) FROM ci_pipeline_variables v WHERE v.pipeline_id=p.id) AS variables
         FROM ci_pipelines p WHERE p.id=$1 AND p.project_id=$2",
    )
    .bind(id)
    .bind(project.id)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let project_path = format!("{}/{}", project.owner, project.name);
    let project_url = stock_shell::with_path(&app.origin, project_path.split('/'))?;
    let root = escape(project_url.path());
    let path = format!("{root}/-/pipelines/{id}");
    let project_path = escape(&project_path);
    let title = format!("Pipeline #{id}");
    let iid = pipeline.iid;
    let mut body = format!(
        r#"<div id="js-pipeline-header" data-full-path="{project_path}"
        data-graphql-resource-etag="/api/graphql:pipelines/id/{id}" data-pipeline-iid="{iid}"
        data-pipelines-path="{root}/-/pipelines"></div>"#,
    );
    if let Some(error) = pipeline.config_error.filter(|_| pipeline.jobs == 0) {
        body.push_str(&format!(
            r#"<section class="gl-alert gl-alert-danger gl-my-5" role="alert"><h2>Unable to run pipeline</h2><p>{}</p></section>"#,
            escape(&error)
        ));
    } else {
        let summary = test_reports::web_summary(app, headers, route, id).await?;
        let has_report = summary["test_suites"]
            .as_array()
            .is_some_and(|items| !items.is_empty());
        let tests = summary["total"]["count"].as_u64().unwrap_or_default();
        let report_attr = if has_report {
            " data-has-test-report"
        } else {
            ""
        };
        body.push_str(&format!(
            r#"<div id="js-pipeline-tabs" data-project-path="{project_path}"
            data-pipeline-project-path="{project_path}" data-pipeline-path="{path}" data-pipeline-iid="{iid}"
            data-graphql-resource-etag="/api/graphql:pipelines/id/{id}" data-failed-jobs-count="{failures}"
            data-total-job-count="{jobs}" data-tests-count="{tests}"{report_attr}
            data-summary-endpoint="{path}/tests/summary.json" data-suite-endpoint="{path}/tests/suite.json"
            data-blob-path="{root}/-/blob/{sha}" data-manual-variables-count="{variables}"
            data-manual-variables-file-missing="false" data-can-read-variables="{can_read_variables}"
            data-display-pipeline-variables="false"></div>"#,
            failures = pipeline.failures,
            jobs = pipeline.jobs,
            variables = pipeline.variables,
            can_read_variables = repo.permission >= Permission::Maintain,
            sha = escape(&pipeline.sha),
        ));
    }
    stock_shell::render(
        app,
        &project,
        &repo.actor,
        stock_shell::Page {
            lang: sessions::page_locale(headers),
            active: "build/pipelines",
            body: &body,
            assets: ASSETS,
            id: "projects:pipelines:show",
            type_id: "projects:pipelines",
            title: &title,
            reference: None,
            globals: None,
        },
    )
    .await
}
