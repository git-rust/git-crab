use super::{reference_type, stock_shell};
use crate::{
    App,
    access::{WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo},
    v4::{Project, tree},
    web::escape,
};
use axum::{
    Json,
    http::header,
    response::{IntoResponse, Response},
};
use serde::Serialize;

#[derive(Serialize)]
struct Contribution<'a> {
    author_name: &'a str,
    author_email: &'a str,
    date: &'a str,
}

async fn data(repo: &Repo, reference: &str) -> WebResult<Response> {
    let sha = tree::resolve(repo, Some(reference)).await?;
    let log = repo
        .read(
            &[
                "log",
                "--no-merges",
                "--max-count=6000",
                "--no-show-signature",
                "--format=%an%x00%ae%x00%cs",
                &sha,
                "--",
            ],
            LIST_LIMIT,
        )
        .await?;
    let log = String::from_utf8_lossy(&log);
    let commits = log
        .lines()
        .map(|line| {
            let mut fields = line.split('\0');
            let (Some(author_name), Some(author_email), Some(date), None) =
                (fields.next(), fields.next(), fields.next(), fields.next())
            else {
                return Err(internal("Malformed Git contributor record"));
            };
            Ok(Contribution {
                author_name,
                author_email,
                date,
            })
        })
        .collect::<WebResult<Vec<_>>>()?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(commits)).into_response())
}

pub(super) async fn show(
    app: &App,
    project: &Project,
    repo: &Repo,
    reference: &str,
    lang: &'static str,
    format: Option<&str>,
) -> WebResult<Response> {
    match format {
        Some("json") => return data(repo, reference).await,
        Some(_) => return Err(missing()),
        None => {}
    }
    let kind = reference_type(reference);
    let branch = reference
        .strip_prefix("refs/heads/")
        .or_else(|| reference.strip_prefix("refs/tags/"))
        .unwrap_or(reference);
    let encoded = stock_shell::with_path(&app.origin, branch.split('/'))?;
    let name = encoded.path().trim_start_matches('/');
    let root = repo.project_url.as_ref().ok_or_else(missing)?;
    let query = kind.map(|t| format!("ref_type={t}")).unwrap_or_default();
    let title = if lang == "ru" {
        "Аналитика участников"
    } else {
        "Contributor analytics"
    };
    let body = format!(
        r#"<header class="gl-flex gl-flex-wrap gl-items-center gl-justify-between gl-gap-y-3 gl-mt-2 gl-mb-5">
<div class="gl-flex gl-flex-wrap gl-justify-between gl-gap-x-5 gl-gap-y-3 gl-w-full @md/panel:gl-flex-nowrap">
<h1 class="gl-heading-1 !gl-m-0" data-testid="page-heading">{title}</h1></div></header>
<div class="js-contributors-graph" data-project-graph-path="{root}/-/graphs/{name}?format=json&amp;{query}"
 data-project-branch="{branch}" data-default-branch="{default}" data-project-id="{id}" data-commits-path="{root}/-/commits/{name}?{query}"></div>"#,
        root = escape(root.path()),
        name = escape(name),
        branch = escape(branch),
        default = escape(&project.default_branch),
        id = project.api_id,
    );
    let assets = stock_shell::scripts(&["pages.projects.graphs.show"]);
    stock_shell::render(
        app,
        project,
        &repo.actor,
        stock_shell::Page {
            id: "projects:graphs:show",
            active: "contributors",
            title,
            lang,
            body: &body,
            assets: &assets,
            type_id: "",
            reference: Some((name, kind.unwrap_or(""))),
            globals: None,
        },
    )
    .await
}
