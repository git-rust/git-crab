use super::Setting;
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{self, Project, web_repository::stock_shell, wiki::web as wiki},
};
use axum::{
    extract::{Path, State},
    http::HeaderMap,
    response::Response,
};
use serde_json::{Value, json};
use url::Url;

pub(super) fn is_link(slug: &str) -> bool {
    matches!(slug, "external-wiki" | "confluence")
}

fn safe_link(slug: &str, properties: &Value) -> Option<Url> {
    let field = match slug {
        "confluence" => "confluence_url",
        "external-wiki" => "external_wiki_url",
        _ => return None,
    };
    let url = safe_url(properties[field].as_str()?)?;
    if slug == "confluence"
        && (!url
            .domain()?
            .strip_suffix(".atlassian.net")
            .is_some_and(|tenant| !tenant.is_empty())
            || !(url.path() == "/wiki" || url.path().starts_with("/wiki/")))
    {
        return None;
    }
    Some(url)
}

pub(super) fn safe_url(raw: &str) -> Option<Url> {
    let url = Url::parse(raw).ok()?;
    if raw.chars().any(char::is_control)
        || raw.contains('\\')
        || raw.len() > 2048
        || !matches!(url.scheme(), "http" | "https")
        || !url.has_host()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return None;
    }
    Some(url)
}

pub(super) async fn validate(app: &App, slug: &str, properties: &Value) -> WebResult<()> {
    let invalid = || v4::bad_request("Failed to update integration. Invalid wiki URL.");
    let mut link = safe_link(slug, properties).ok_or_else(invalid)?;
    if slug == "external-wiki" {
        // Apply the instance's local-address policy without sending a request.
        // Fragments identify sections in a wiki and aren't part of the origin.
        link.set_fragment(None);
        app.webhook_remote
            .webhook_url(link.as_str())
            .await
            .map_err(|_| invalid())?;
    }
    Ok(())
}

#[derive(Default)]
pub(in crate::v4) struct Links {
    pub tracker: Option<super::tracker::Tracker>,
    pub external: Option<String>,
    pub confluence: Option<String>,
    pub builtin: bool,
    pub pages: bool,
    pub issues: bool,
}

// A project member can follow the same links as on the CE Plan menu without
// gaining administrator access to the integration or to other endpoints.
pub(in crate::v4) async fn links(app: &App, project: &Project, actor: &str) -> WebResult<Links> {
    let (builtin,issues)=sqlx::query_as("SELECT wiki_access_level='enabled' OR (wiki_access_level='private'
          AND EXISTS(SELECT FROM project_access WHERE id=$1 AND actor=$2)),forge_issues_available($1,$2) FROM forge_projects WHERE id=$1")
        .bind(project.id).bind(actor).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(missing)?;
    let mut result = Links {
        tracker: super::tracker::load(app, project).await?,
        builtin,
        pages: app.pages.is_some()
            && matches!(project.role.as_str(), "maintainer" | "owner")
            && sqlx::query_scalar(
                "SELECT pages_access_level<>'disabled' FROM forge_projects WHERE id=$1",
            )
            .bind(project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?,
        issues,
        ..Links::default()
    };
    let rows = sqlx::query_as::<_, Setting>(&format!(
        "SELECT {} FROM integration_sources($1,NULL) i
         WHERE i.active AND i.slug IN ('external-wiki','confluence')",
        Setting::COLUMNS
    ))
    .bind(project.id)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    for s in rows {
        if let Some(link) = safe_link(&s.slug, &s.decrypt(&app.ci_key)?) {
            if s.slug == "external-wiki" {
                result.external = Some(link.to_string());
            } else {
                result.confluence = Some(link.to_string());
            }
        }
    }
    Ok(result)
}

async fn visible(
    app: &App,
    headers: &HeaderMap,
    path: &str,
) -> WebResult<(Project, String, Links)> {
    let actor = v4::viewer(app, headers).await?;
    let project = v4::find_from(app, &actor, path, v4::VISIBLE_PROJECTS).await?;
    let links = links(app, &project, &actor).await?;
    Ok((project, actor, links))
}

pub(crate) async fn navigation(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<String>,
) -> WebResult<Response> {
    let (_, _, links) = visible(&app, &headers, &path).await?;
    let mut result = json!({
        "external":links.external,
        "confluence":links.confluence.is_some(),
        "builtin":links.builtin,
    });
    if links.pages {
        result["pages"] = json!(true);
    }
    if !links.issues {
        result["issues"] = json!(false);
    }
    if let Some(tracker) = links.tracker {
        result["tracker"] = json!({"title":tracker.title,"link":tracker.link});
    }
    Ok(super::private(result))
}

pub(crate) async fn confluence(app: &App, headers: &HeaderMap, path: &str) -> WebResult<Response> {
    let (project, actor, links) = visible(app, headers, path).await?;
    let href = links.confluence.ok_or_else(missing)?;
    let lang = crate::sessions::page_locale(headers);
    let (title, description, button) = if lang == "ru" {
        (
            "Confluence включён",
            r#"Интеграция с рабочей областью Confluence включена. Вики проекта доступна в Confluence. Следите за обновлениями в <a href="https://gitlab.com/groups/gitlab-org/-/epics/3629" target="_blank" rel="noopener noreferrer">эпике Confluence</a>."#,
            "Перейти в Confluence",
        )
    } else {
        (
            "Confluence is enabled",
            r#"You've enabled the Confluence Workspace integration. Your wiki will be viewable directly within Confluence. If you'd like to stay up to date, follow the <a href="https://gitlab.com/groups/gitlab-org/-/epics/3629" target="_blank" rel="noopener noreferrer">Confluence epic</a>."#,
            "Go to Confluence",
        )
    };
    let body = wiki::empty_state(title, description, Some((button, &href)));
    stock_shell::render(
        app,
        &project,
        &actor,
        stock_shell::Page {
            lang,
            active: "confluence",
            id: "projects:confluences:show",
            type_id: "projects:confluences",
            title: "Confluence",
            body: &body,
            assets: wiki::STYLESHEET,
            reference: None,
            globals: None,
        },
    )
    .await
}
