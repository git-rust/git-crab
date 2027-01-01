//! Mount GitLab CE's projects/wikis pages on the same repository and access
//! checks as the wiki API. Form field names come from wikis/components/wiki_form.
mod diff;
mod history;

use super::*;
use crate::{
    sessions::page_locale,
    v4::web_repository::{markdown, stock_shell},
    web::escape,
};
use axum::{Form, http::Uri, response::Redirect};

pub(in crate::v4) const STYLESHEET: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/wiki-4d8b8c31a81368369cacf0804320c299f31dd310648174ac8028408a9824908d.css">"#;

// CE renders both a new wiki and the Confluence landing page with
// Pajamas::EmptyStateComponent and the empty-wiki-md illustration.
pub(in crate::v4) fn empty_state(
    title: &str,
    description: &str,
    button: Option<(&str, &str)>,
) -> String {
    let action = button.map_or_else(String::new, |(label, href)| {
        format!(
            r#"<div class="gl-flex gl-flex-wrap gl-mt-5 gl-gap-3 gl-justify-center"><a class="gl-button btn btn-md btn-confirm !gl-ml-0" href="{}" rel="noopener noreferrer"><span class="gl-button-text">{}</span></a></div>"#,
            escape(href), escape(label)
        )
    });
    format!(
        include_str!("../../../web/wiki/empty.html"),
        title = escape(title),
        description = description,
        action = action
    )
}

fn encoded<'a>(
    app: &App,
    project: impl Iterator<Item = &'a str>,
    slug: Option<&'a str>,
) -> WebResult<String> {
    Ok(stock_shell::with_path(
        &app.origin,
        project
            .chain(["-", "wikis"])
            .chain(slug.into_iter().flat_map(|s| s.split('/'))),
    )?
    .path()
    .to_owned())
}

pub(crate) fn path(app: &App, owner: &str, name: &str, slug: Option<&str>) -> WebResult<String> {
    encoded(app, owner.split('/').chain([name]), slug)
}

// A page title cannot contain a segment with a leading dot, so no slug starts with these prefixes.
const ARTICLE: &str = ".page/";
const ACTION: &str = ".action/";

/// The path of an article below `/-/wikis/`. A title such as `pages` or `Manual/history` is valid,
/// but its plain path belongs to a list or an action. The prefix always selects the article.
fn article_reference(slug: &str) -> String {
    let reserved = matches!(slug, "pages" | "templates" | "new" | "-/confluence")
        || ["/raw", "/edit", "/history", "/diff"]
            .iter()
            .any(|action| slug.ends_with(action))
        || attachments::is_path(slug);
    if reserved {
        format!("{ARTICLE}{slug}")
    } else {
        slug.to_owned()
    }
}

pub(crate) fn article_path(app: &App, owner: &str, name: &str, slug: &str) -> WebResult<String> {
    path(app, owner, name, Some(&article_reference(slug)))
}

/// The part of `article_path` that follows the project path.
pub(in crate::v4) fn article_suffix(app: &App, slug: &str) -> WebResult<String> {
    encoded(app, std::iter::empty(), Some(&article_reference(slug)))
}

/// The path of `history`, `diff`, `raw` or `edit` for an article. The article `uploads/<hash>`
/// shares its plain action paths with attachments, so the prefix selects the action there.
fn action_path(app: &App, owner: &str, name: &str, slug: &str, action: &str) -> WebResult<String> {
    let plain = format!("{slug}/{action}");
    let prefix = if attachments::is_path(&plain) {
        ACTION
    } else {
        ""
    };
    path(app, owner, name, Some(&format!("{prefix}{plain}")))
}

fn body(page: &Page) -> &str {
    if page.front_matter.as_object().is_some_and(|o| !o.is_empty())
        && let Some((_, body)) = page
            .content
            .strip_prefix("---\n")
            .and_then(|s| s.split_once("\n---\n"))
    {
        return body;
    }
    &page.content
}

/// Renders a page of the wiki at `base`, the path that attachment links start from.
pub(super) fn rendered(page: &Page, base: &str) -> String {
    if page.format == "markdown" {
        markdown::render_wiki(body(page), base)
    } else {
        format!("<pre>{}</pre>", escape(body(page)))
    }
}

pub(super) async fn rendered_article(
    app: &App,
    project: &Project,
    actor: &str,
    page: &Page,
    base: &str,
) -> WebResult<String> {
    if page.format != "markdown" {
        return Ok(rendered(page, base));
    }
    let tracker = crate::v4::integrations::tracker::load(app, project).await?;
    markdown::render_gfm_with_uploads(
        app,
        actor,
        Some(project),
        body(page),
        tracker.as_ref(),
        Some(markdown::Uploads::Wiki(base)),
    )
    .await
}

fn title(page: &Page) -> &str {
    page.front_matter["title"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(if page.title == "home" {
            "Home"
        } else {
            &page.title
        })
}
fn basic(row: &Page, path: &str) -> Value {
    json!({"slug":row.slug,"title":row.title,"format":row.format,"path":path})
}

pub(in crate::v4) async fn preview(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    text: &str,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(app, headers, project).await?;
    if repo.permission < Permission::Write {
        return Err(missing());
    }
    access(
        &mut *app.db.acquire().await.map_err(internal)?,
        repo.id,
        &repo.actor,
    )
    .await?;
    let base = path(app, &project.owner, &project.name, None)?;
    Ok(markdown::preview(text, Some(&base))?.into_response())
}

pub(crate) async fn autocomplete(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    access(&mut db, repo.id, &repo.actor).await?;
    let rows = pages(&mut db, repo.id, false).await?;
    Ok(Json(
        rows.iter()
            .filter(|p| p.slug != "_sidebar")
            .map(|p| {
                Ok(basic(
                    p,
                    &article_path(app, &project.owner, &project.name, &p.slug)?,
                ))
            })
            .collect::<WebResult<Vec<_>>>()?,
    )
    .into_response())
}

fn attr(key: &str, value: &Value) -> String {
    let encoded = match value {
        Value::String(s) => escape(s),
        v => escape(&v.to_string()),
    };
    format!(r#" data-{key}="{encoded}""#)
}

async fn archived(db: &mut sqlx::PgConnection, id: Uuid) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT archived OR deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(namespace_id)
        OR forge_group_archived(namespace_id) FROM forge_projects WHERE id=$1",
    )
    .bind(id)
    .fetch_one(db)
    .await
    .map_err(internal)
}

pub(in crate::v4) enum Shortcut {
    Open,
    Create,
}

pub(in crate::v4) async fn home_slug(app: &App, repo: &Repo) -> WebResult<Option<String>> {
    let mut db = app.db.acquire().await.map_err(internal)?;
    match access(&mut db, repo.id, &repo.actor).await {
        Err(WebError(StatusCode::FORBIDDEN, _)) => return Ok(None),
        result => result?,
    }
    sqlx::query_scalar(
        "SELECT slug FROM (SELECT DISTINCT ON (slug) slug,removed FROM wiki_edits
             WHERE project_id=$1 AND lower(slug)='home' ORDER BY slug,seq DESC) AS current
         WHERE NOT removed ORDER BY slug COLLATE \"C\" LIMIT 1",
    )
    .bind(repo.id)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)
}

pub(in crate::v4) async fn shortcut(
    app: &App,
    project: &Project,
    repo: &Repo,
) -> WebResult<Option<Shortcut>> {
    if repo.actor.is_empty() {
        return Ok(None);
    }
    let links = crate::v4::integrations::wiki::links(app, project, &repo.actor).await?;
    if !links.builtin || links.confluence.is_some() {
        return Ok(None);
    }
    if storage::head(&app.db, repo.id).await?.is_some() {
        return Ok(Some(Shortcut::Open));
    }
    if repo.permission >= Permission::Write
        && !archived(&mut *app.db.acquire().await.map_err(internal)?, repo.id).await?
    {
        return Ok(Some(Shortcut::Create));
    }
    Ok(None)
}

/// A rename preserves the metadata ID. Reusing the destination slug after
/// deleting the article must never redirect an old bookmark to a different page.
async fn moved_page<'a>(
    db: &mut sqlx::PgConnection,
    project: Uuid,
    slug: &str,
    rows: &'a [Page],
) -> WebResult<Option<&'a Page>> {
    let latest: Option<(i64, bool)> = sqlx::query_as(
        "SELECT page_id,removed FROM wiki_edits WHERE project_id=$1 AND slug=$2 ORDER BY seq DESC LIMIT 1"
    ).bind(project).bind(slug).fetch_optional(db).await.map_err(internal)?;
    Ok(match latest {
        Some((id, true)) => rows
            .iter()
            .find(|row| row.page_id == id && row.slug != slug),
        _ => None,
    })
}

pub(crate) async fn show(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    slug: Option<&str>,
    uri: &Uri,
) -> WebResult<Response> {
    let (p, repo) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    access(&mut db, repo.id, &repo.actor).await?;
    if p.owner != owner {
        let mut target = path(app, &p.owner, name, slug)?;
        if let Some(q) = uri.query() {
            target.push('?');
            target.push_str(q);
        }
        return Ok(Redirect::temporary(&target).into_response());
    }
    let base = path(app, owner, name, None)?;
    let article = slug.and_then(|s| s.strip_prefix(ARTICLE));
    let action = slug
        .filter(|_| article.is_none())
        .map(|s| s.strip_prefix(ACTION).unwrap_or(s));
    let slug = article.or(action);
    let query = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes());
    let has = |param: &str, value: &str| {
        query
            .clone()
            .any(|(k, v)| k == param && (value.is_empty() || v == value))
    };
    let selected = query
        .clone()
        .find(|(k, _)| k == "version_id")
        .map(|(_, sha)| sha);
    if let Some(raw) = action.and_then(|s| s.strip_suffix("/raw")) {
        let row = history::Revision::load(&mut db, repo.id, raw, selected.as_deref())
            .await?
            .ok_or_else(missing)?;
        return Ok((
            [(axum::http::header::X_CONTENT_TYPE_OPTIONS, "nosniff")],
            body(&row.page).to_string(),
        )
            .into_response());
    }
    let archived = archived(&mut db, repo.id).await?;
    let can_write = !archived && repo.permission >= Permission::Write;
    let new = action == Some("new") || has("new_wiki_page", "1");
    let edit = action.and_then(|s| s.strip_suffix("/edit"));
    if !can_write && (new || edit.is_some() || has("edit", "") || has("view", "create")) {
        return Err(WebError(StatusCode::FORBIDDEN, "Write access required"));
    }
    if new {
        let mut target = stock_shell::with_path(
            &app.origin,
            owner
                .split('/')
                .chain([name, "-", "wikis", &Uuid::new_v4().to_string()]),
        )?;
        target.set_query(Some("random_title=true&view=create"));
        if let Some((_, value)) = query.clone().find(|(k, _)| k == "selected_template_slug") {
            target
                .query_pairs_mut()
                .append_pair("selected_template_slug", &value);
        }
        return Ok(Redirect::temporary(target.as_str()).into_response());
    }
    if let Some(s) = edit {
        return Ok(Redirect::temporary(&format!(
            "{}?edit=true",
            article_path(app, owner, name, s)?
        ))
        .into_response());
    }
    let mut rows = pages(&mut db, repo.id, false).await?;
    if slug.is_none()
        && let Some(home) = rows.iter().find(|r| r.slug.eq_ignore_ascii_case("home"))
    {
        return Ok(Redirect::temporary(&path(app, owner, name, Some(&home.slug))?).into_response());
    }
    let project = p.json(app);
    let clone_url = |field: &str| {
        project[field]
            .as_str()
            .and_then(|url| url.strip_suffix(".git"))
            .map(|url| format!("{url}.wiki.git"))
            .unwrap_or_default()
    };
    let http = clone_url("http_url_to_repo");
    let ssh = clone_url("ssh_url_to_repo");
    let mut type_id = String::new();
    let mut heading = String::from("Wiki");
    let mut page_kind = "projects:wikis:show";
    let mut entry = "pages.projects.wikis.show";
    let mut extra_styles = "";
    let mut missing_article = false;
    let content = match slug {
        None => {
            let (title, usage) = if can_write {
                ("Get started with wikis", "Use")
            } else {
                ("This wiki doesn't have any content yet", "You can use")
            };
            let href = format!("{base}/home?view=create");
            empty_state(
                title,
                &format!(
                    "{usage} GitCrab Wiki to collaborate on documentation in a project or group. You can store wiki pages written in markup formats like Markdown or AsciiDoc in a separate Git repository, and access the wiki through Git, the GitCrab web interface, or the API."
                ),
                can_write.then_some(("Create your first page", href.as_str())),
            )
        }
        Some(s @ ("pages" | "templates")) if article.is_none() => {
            page_kind = "projects:wikis:pages";
            entry = "pages.projects.wikis.pages";
            let action = if can_write {
                format!(
                    r#"<a class="gl-button btn btn-md btn-confirm" href="{base}/new"><span class="gl-button-text">New page</span></a>"#
                )
            } else {
                String::new()
            };
            let mut listing = include_str!("../../../web/wiki/pages.html")
                .replace("@ACTION@", &action)
                .replace("@BASE@", &base)
                .replace("@SCOPE@", s)
                .replace("@SSH@", &escape(&ssh))
                .replace("@HTTP@", &escape(&http));
            if has("direction", "desc") {
                rows.reverse();
                listing = listing
                    .replace("direction=desc", "direction=asc")
                    .replace("Ascending", "Descending")
                    .replace("sort-lowest", "sort-highest");
            }
            for row in rows.iter().filter(|r| {
                r.slug != "_sidebar" && (s == "pages" || r.slug.starts_with("templates/"))
            }) {
                let href = article_path(app, owner, name, &row.slug)?;
                listing.push_str(&format!(r#"<li class="!gl-border-b-0"><div class="gl-flex gl-items-center gl-justify-between gl-gap-5"><div class="gl-flex gl-items-baseline gl-gap-5 gl-w-full"><div class="gl-flex gl-items-baseline gl-grow gl-gap-2"><a data-testid="wiki-page-link" data-qa-page-name="{}" href="{href}">{}</a></div></div></div></li>"#,escape(&row.slug),escape(title(row))));
            }
            listing.push_str("</ul>");
            listing
        }
        Some(s) if article.is_none() && (s.ends_with("/history") || s.ends_with("/diff")) => {
            let (slug, action) = s.rsplit_once('/').ok_or_else(missing)?;
            let revision = history::Revision::load(&mut db, repo.id, slug, selected.as_deref())
                .await?
                .ok_or_else(missing)?;
            type_id = revision.page.page_id.to_string();
            heading = title(&revision.page).to_owned();
            let page_url = article_path(app, owner, name, slug)?;
            let history_url = action_path(app, owner, name, slug, "history")?;
            let diff_url = action_path(app, owner, name, slug, "diff")?;
            let header = history::Header {
                page_url: &page_url,
                history_url: &history_url,
                diff_url: &diff_url,
                base: &base,
                http: &http,
                ssh: &ssh,
            };
            extra_styles = diff::STYLESHEET;
            if action == "history" {
                page_kind = "projects:wikis:history";
                entry = "pages.projects.wikis.history";
                history::table(&mut db, &repo, &revision.page, &header, uri).await?
            } else {
                page_kind = "projects:wikis:diff";
                entry = "pages.projects.wikis.diff";
                diff::changes(
                    &repo,
                    &revision,
                    &header,
                    has("view", "parallel"),
                    has("w", "1"),
                )
                .await?
            }
        }
        Some(slug) => 'article: {
            let revision =
                history::Revision::load(&mut db, repo.id, slug, selected.as_deref()).await?;
            let historical = revision.as_ref().is_some_and(history::Revision::historical);
            let row = revision.as_ref().map(|revision| &revision.page);
            if historical && (has("edit", "") || has("view", "create")) {
                return Err(bad_request(
                    "Use Restore this version to edit historical content",
                ));
            }
            if has("render_html", "true") {
                drop(db);
                let content = match row {
                    Some(page) => rendered_article(app, &p, &repo.actor, page, &base).await?,
                    None => String::new(),
                };
                return Ok(Json(json!({"content":content})).into_response());
            }
            if row.is_none() && !has("view", "create") && !has("edit", "") {
                if let Some(target) = moved_page(&mut db, repo.id, slug, &rows).await? {
                    let path = article_path(app, owner, name, &target.slug)?;
                    let query = url::form_urlencoded::Serializer::new(String::new())
                        .append_pair("redirected_from", slug)
                        .finish();
                    return Ok((
                        StatusCode::FOUND,
                        [(axum::http::header::LOCATION, format!("{path}?{query}"))],
                    )
                        .into_response());
                }
                let create = format!("{}?view=create", article_path(app, owner, name, slug)?);
                if rows.is_empty() && can_write {
                    return Ok(Redirect::temporary(&create).into_response());
                }
                missing_article = true;
                heading = "Wiki page not found".into();
                break 'article empty_state(
                    &heading,
                    "The wiki page you requested does not exist.",
                    can_write.then_some(("Create page", create.as_str())),
                );
            }
            let persisted = row.is_some();
            let sha = revision.as_ref().map(|r| r.latest.as_str());
            let mut version = Value::Null;
            if let Some(hash) = revision.as_ref().map(|r| r.sha.as_str())
                && let Ok(log) = repo
                    .read(&["show", "-s", "--format=%an%x00%aI", hash, "--"], 65536)
                    .await
                && let Ok(text) = std::str::from_utf8(&log)
                && let Some((author, date)) = text.trim().split_once('\0')
            {
                version = json!({"author_name":author,"authored_date":date});
            }
            if let Some(row) = &row {
                type_id = row.page_id.to_string();
            }
            heading = row.map(title).unwrap_or(slug).to_string();
            let url = article_path(app, owner, name, slug)?;
            let api = format!("/api/v4/projects/{}/wikis", p.api_id);
            let content_api = if let Some(revision) = &revision {
                let endpoint = stock_shell::with_path(
                    &app.origin,
                    api.trim_start_matches('/')
                        .split('/')
                        .chain([revision.page.slug.as_str()]),
                )?;
                format!("{}?version={}", endpoint.path(), revision.sha)
            } else {
                String::new()
            };
            let history_url = if persisted {
                action_path(app, owner, name, slug, "history")?
            } else {
                String::new()
            };
            // The upstream restore modal posts pageInfo.content to the current
            // page. Carry the original front matter along with the old body.
            let source = row.map_or("", |page| {
                if historical {
                    &page.content
                } else {
                    body(page)
                }
            });
            let preview = format!("/{owner}/{name}/-/preview_markdown?target_type=Wiki");
            let info = json!({"last_commit_sha":sha,"persisted":persisted,"title":revision.as_ref().map_or(slug, |r| r.current_title.as_str()),"content":source,
                "front_matter":row.as_ref().map(|r|r.front_matter.clone()).unwrap_or_else(||json!({})),
                "format":row.as_ref().map(|r|r.format.as_str()).unwrap_or("markdown"),"uploads_path":format!("{api}/attachments"),"slug":slug,
                "path":url,"wiki_path":base,"help_path":"/help/user/project/wiki/_index.md","markdown_help_path":"/help/user/markdown.md",
                "markdown_preview_path":preview,"create_path":base,"container_full_path":format!("{owner}/{name}")});
            let templates = rows
                .iter()
                .filter(|r| r.slug.starts_with("templates/"))
                // The editor appends /raw to load the text, so this is the path for actions.
                .map(|r| Ok(basic(r, &path(app, owner, name, Some(&r.slug))?)))
                .collect::<WebResult<Vec<_>>>()?;
            let mut data = json!({"can-create-new-page":can_write,"show-edit-button":can_write&&persisted&&!historical,"show-restore-version-button":can_write&&historical,"page-persisted":can_write&&persisted&&repo.permission>=Permission::Maintain,
                "is-container-archived":archived,
                "page-heading":heading,"page-info":info,"content-api":content_api,"page-version":version,
                "container-id":p.api_id,"container-name":p.display_name,"container-type":"project","clone-http-url":http,"clone-ssh-url":ssh,
                "new-url":format!("{base}/new"),"wiki-url":url,"wiki-path":format!("{name}.wiki"),"history-url":history_url,"templates-url":format!("{base}/templates"),
                "templates":templates,"format-options":{"Markdown":"markdown","RDoc":"rdoc","AsciiDoc":"asciidoc","Org":"org"},
                "is-page-template":slug.starts_with("templates/"),"is-page-historical":historical,"noteable-type":"Wiki","markdown-preview-path":preview,
                "sign-in-path":"/users/sign_in?redirect_to_referer=yes","register-path":"/users/sign_up","report-abuse-path":"/-/abuse_reports/add_category"});
            if !repo.actor.is_empty() {
                let (id, display_name): (i64, String) = sqlx::query_as(
                    "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1",
                )
                .bind(&repo.actor)
                .fetch_one(&mut *db)
                .await
                .map_err(internal)?;
                let mut user = crate::v4::profiles::basic(app, id, &repo.actor);
                user["name"] = json!(display_name);
                user["path"] = json!(format!("/{}", repo.actor));
                data["current-user-data"] = user;
            }
            if slug.starts_with("templates/") {
                let template = url::form_urlencoded::Serializer::new(String::new())
                    .append_pair("selected_template_slug", slug)
                    .finish();
                data["create-from-template-url"] = json!(format!("{base}/new?{template}"));
            }
            if !version.is_null() {
                data["last-version"] = json!(sha);
            }
            let attrs = data
                .as_object()
                .unwrap()
                .iter()
                .map(|(k, v)| attr(k, v))
                .collect::<String>();
            let notice = if let Some(page) = row
                && let Some((_, from)) = query.clone().find(|(k, _)| k == "redirected_from")
                && moved_page(&mut db, repo.id, &from, &rows)
                    .await?
                    .is_some_and(|target| target.page_id == page.page_id)
            {
                format!(
                    r#"<p class="gl-alert gl-alert-info" role="status">This page was moved from {}.</p>"#,
                    escape(&from)
                )
            } else {
                String::new()
            };
            format!(r#"{notice}<div id="js-vue-wiki-app" data-testid="wiki-app"{attrs}></div>"#)
        }
    };
    let body = if slug.is_some() {
        let sidebar = page(&mut db, repo.id, "_sidebar", None).await?;
        let edit_sidebar = if sidebar.is_some() {
            "edit=true"
        } else {
            "view=create"
        };
        format!(
            r#"<div class="wiki-overview js-wiki-overview layout-limited-width"><div id="js-wiki-sidebar" data-has-custom-sidebar="{}" data-custom-sidebar-content="{}" data-can-create="{can_write}" data-view-all-pages-path="{base}/pages" data-edit-sidebar-url="{base}/_sidebar?{edit_sidebar}"></div><div class="wiki-page-details">{content}</div></div>"#,
            sidebar.is_some(),
            escape(
                &sidebar
                    .map(|page| rendered(&page, &base))
                    .unwrap_or_default()
            )
        )
    } else {
        content
    };
    drop(db);
    let assets = format!(
        "{STYLESHEET}{extra_styles}{}",
        stock_shell::scripts(&["pages.projects.wikis", entry])
    );
    let wikis = format!("/{owner}/{name}/-/autocomplete_sources/wikis");
    let mut response = stock_shell::render(
        app,
        &p,
        &repo.actor,
        stock_shell::Page {
            lang: page_locale(headers),
            active: "project_wiki",
            body: &body,
            assets: &assets,
            id: page_kind,
            type_id: &type_id,
            title: &heading,
            reference: None,
            globals: Some(json!({"GfmAutoComplete":{"dataSources":{"wikis":wikis}}})),
        },
    )
    .await?;
    if missing_article {
        *response.status_mut() = StatusCode::NOT_FOUND;
        response
            .extensions_mut()
            .insert(crate::web::RenderedNotFound);
    }
    Ok(response)
}

#[derive(Deserialize)]
pub(crate) struct WikiForm {
    _method: Option<String>,
    #[serde(rename = "wiki[title]")]
    title: Option<String>,
    #[serde(rename = "wiki[content]")]
    content: Option<String>,
    #[serde(rename = "wiki[message]")]
    message: Option<String>,
    #[serde(rename = "wiki[format]")]
    format: Option<String>,
    #[serde(rename = "wiki[last_commit_sha]")]
    version: Option<String>,
}

async fn save(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    slug: Option<&str>,
    form: WikiForm,
) -> WebResult<Redirect> {
    let edit = match (slug, form._method.as_deref()) {
        (Some(_), Some("delete")) => None,
        (Some(_), Some("put")) if form.version.as_deref().is_none_or(str::is_empty) => {
            return Err(bad_request("Missing wiki page version"));
        }
        (Some(_), Some("put")) | (None, None) => Some(Edit {
            title: form.title,
            content: form.content.map(|s| s.replace("\r\n", "\n")),
            format: form.format,
            message: form.message.filter(|s| !s.trim().is_empty()),
            front_matter: None,
        }),
        _ => return Err(bad_request("Unsupported wiki action")),
    };
    let page = change(
        app,
        headers,
        &format!("{owner}/{name}"),
        slug,
        edit,
        form.version.as_deref().filter(|v| !v.is_empty()),
    )
    .await?;
    let target = match &page {
        Some(page) => article_path(app, owner, name, &page.slug)?,
        None => path(app, owner, name, None)?,
    };
    Ok(Redirect::to(&target))
}

pub(crate) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    Form(form): Form<WikiForm>,
) -> WebResult<Redirect> {
    save(&app, &headers, &owner, &name, None, form).await
}
pub(crate) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name, kind, slug)): Path<(String, String, String, String)>,
    Form(form): Form<WikiForm>,
) -> WebResult<Redirect> {
    if kind != "wikis" {
        return Err(missing());
    }
    let slug = slug.strip_prefix(ARTICLE).unwrap_or(&slug);
    save(&app, &headers, &owner, &name, Some(slug), form).await
}
