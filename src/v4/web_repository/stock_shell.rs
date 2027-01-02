mod dashboard;
use crate::{
    App,
    access::{WebResult, internal},
    navigation::read_current_pins,
    v4::{Project, personal},
    web::escape,
};
use axum::{
    http::{HeaderValue, header},
    response::{Html, IntoResponse, Response},
};
pub(crate) use dashboard::application;
pub(in crate::v4) use dashboard::application_with_profile;
use serde_json::{Value, json};
use url::Url;

const ASSET_TAGS: &str = include_str!("stock_blob_assets.html");
pub(crate) const NO_AVATAR: &str =
    "/assets/no_avatar-849f9c04a3a0d0cea2424ae97b27447dc64a7dbfae83c036c45b403392f0e8ba.png";
pub(in crate::v4) const SPRITE_ICONS: &str =
    "/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg";
pub(super) const ILLUSTRATIONS: &str =
    "/assets/illustrations-abf0747f9891deb08a469a5f72715538ac6f7b700051333c9c5d86bffcbd1fc3.svg";
// Inline styles emitted by the pinned webpack chunks for the stock pages.
// The loader inserts an empty style element before applying the bundled CSS.
const STOCK_STYLE_HASHES: &str = concat!(
    "'sha256-NCokRQD8KvoouVeW8v/Gd0HJ09SFkBljykNWKtPXDg8=' ",
    "'sha256-TuOaQ7drobgig2mdALDkOayHjjFZkLRLVzj26793Azw=' ",
    "'sha256-2VyFXM/OOYoPtWrxyZ80u1jh02gHsrIlIXOyKFQlM00=' ",
    "'sha256-W7n2kEBv+G6XvKH85YLKSI4fXj/UjWH+pJm+Nc1GoeE=' ",
    "'sha256-PeaBxOfnGjdaloAHXkV1KeUDzm+IkySeood6ugLiFZA=' ",
    "'sha256-0m4RDH5XAiSphI+u4vFSHwQBIbu74TRmLDPrl2D8El0=' ",
    "'sha256-2nUuXX2BnQCRjv+IUNqLJLY1SPI9QujJPYPUbWcXuH8=' ",
    "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=' ",
    "'sha256-6ssuG+3b9wLA8AJrn6XaN9iBEKA10o/aE2b1Q3OEt+E=' ",
    "'sha256-CR975iMXo9JWOs8MqDFmBhjkMoXt7KBOk9VlhTezp5U=' ",
    "'sha256-Cnc/UUSAlBmxyRTdfDz539KJ2dYQeR/PVB0O4VOV7Rg=' ",
    "'sha256-iIwbLiDxQlZE/Ggec11mzphZTLE5ie9M3fY9+lr+u4E=' ",
    "'sha256-IqkAwhawGVlrH1gwqwjD3ALJcaa/tzeHf9qLXCeNyts=' ",
    "'sha256-iQi8HnDMYhR/rg/stOXBtxyJeqmkqxpSKKGnAlAKC1w=' ",
    "'sha256-idfRp7D3sRe86Pj6u7dPQaRs9ovplJNd0OZ7jAltTho=' ",
    "'sha256-lXlJYeyC1JKGGk/TTSt/C8jVtWRiZYKKEtI5WT9Jtg8=' ",
    "'sha256-U5z6lPSkjoPaEuFHlUzQKYvdWcpUyVv5MCpZw9gvzCs=' ",
    "'sha256-zisRE3ufxWo5wCyGP6QFuJ7bRaalgv8sGEe8iTW9yRU='",
);

pub(in crate::v4) struct Page<'a> {
    pub lang: &'static str,
    pub active: &'a str,
    pub body: &'a str,
    pub assets: &'a str,
    pub id: &'a str,
    pub type_id: &'a str,
    pub title: &'a str,
    pub reference: Option<(&'a str, &'a str)>,
    pub globals: Option<Value>,
}

pub(in crate::v4) fn enabled(app: &App) -> bool {
    app.stock_ce_assets
        .as_ref()
        .is_some_and(|assets| assets.repository_pages && assets.project_overview)
}

pub(in crate::v4) fn scripts(entries: &[&str]) -> String {
    crate::stock_ce_assets::scripts_excluding(entries, ASSET_TAGS)
}

pub(in crate::v4) async fn render(
    app: &App,
    project: &Project,
    actor: &str,
    page: Page<'_>,
) -> WebResult<Response> {
    render_with_actions(app, project, actor, page, "").await
}

pub(in crate::v4) async fn render_with_actions(
    app: &App,
    project: &Project,
    actor: &str,
    page: Page<'_>,
    actions: &str,
) -> WebResult<Response> {
    let project_path = format!("{}/{}", project.owner, project.name);
    let root = with_path(&app.origin, project_path.split('/'))?;
    let branch = with_path(&app.origin, project.default_branch.split('/'))?;
    let shell = self::project(
        app,
        project,
        actor,
        &root,
        branch.path().trim_start_matches('/'),
        &page,
        actions,
    )
    .await?;
    let (page_id, type_id) = (page.id, page.type_id);
    let response = document(app, Some(project), actor, page, shell, ASSET_TAGS)?;
    crate::v4::dashboard::recent::record_page(app, actor, project.api_id, page_id, type_id).await;
    Ok(response)
}

fn document(
    app: &App,
    project: Option<&Project>,
    actor: &str,
    page: Page<'_>,
    shell: Shell,
    base_assets: &str,
) -> WebResult<Response> {
    let Page {
        lang,
        body,
        assets,
        id,
        type_id,
        title,
        globals,
        ..
    } = page;
    let mut bootstrap = json!({
        "revision": "1d622aeef06",
        "api_version": "v4",
        "relative_url_root": "",
        "asset_host": null,
        "webpack_public_path": "/assets/webpack/",
        "features": {},
        "locale": lang,
        "gitlab_url": app.origin.origin().ascii_serialization(),
        "secure": app.origin.scheme() == "https",
        "sprite_icons": SPRITE_ICONS,
        "sprite_file_icons": "/assets/file_icons/file_icons-90de312d3dbe794a19dee8aee171f184ff69ca9c9cf9fe37e8b254e84c3a1543.svg",
    });
    if app
        .stock_ce_assets
        .as_ref()
        .is_some_and(|assets| assets.contains(ILLUSTRATIONS))
    {
        bootstrap["illustrations_path"] = json!(ILLUSTRATIONS);
    }
    if id.starts_with("projects:work_items:") || id.starts_with("groups:work_items:") {
        bootstrap["features"] = json!({
            "workItemRestApiFrontendUsers": true,
            "workItemFeaturesField": true,
            "useWorkItemUrl": true,
        });
    }
    if id == "users:show" {
        bootstrap["first_day_of_week"] = json!(0);
    }
    if id == "projects:merge_requests:show" {
        bootstrap["features"]["mrPipelinesGraphql"] = json!(true);
    }
    if matches!(
        id,
        "projects:environments:new"
            | "projects:environments:edit"
            | "projects:wikis:show"
            | "projects:merge_requests:show"
            | "projects:work_items:show"
            | "snippets:new"
            | "snippets:edit"
            | "projects:snippets:new"
            | "projects:snippets:edit"
            | "projects:releases:new"
            | "projects:releases:edit"
    ) {
        bootstrap["text_editor"] = json!("rich_text_editor");
    }
    let viewer = &shell.viewer;
    let appearance = crate::profile_settings::Appearance::from_viewer(&viewer["appearance"]);
    appearance.bootstrap(&mut bootstrap);
    let appearance_classes = appearance.classes();
    let base_assets = appearance.styles(base_assets);
    if !viewer.is_null() {
        if let Some(editor @ ("rich_text_editor" | "plain_text_editor" | "not_set")) =
            viewer["text_editor"].as_str()
        {
            bootstrap["text_editor"] = json!(editor);
        }
        bootstrap["current_user_id"] = viewer["id"].clone();
        bootstrap["current_username"] = viewer["username"].clone();
        bootstrap["current_user_fullname"] = viewer["name"].clone();
        bootstrap["current_user_avatar_url"] = viewer["avatar_url"].clone();
    }
    let mut globals = globals.unwrap_or_else(|| json!({}));
    if id == "projects:settings:repository:show"
        && let Some(fields) = globals.as_object_mut()
    {
        bootstrap
            .as_object_mut()
            .expect("gon object")
            .append(fields);
    }
    let bootstrap = bootstrap.to_string().replace('<', "\\u003c");
    globals["onlySendDuoEvents"] = json!(true);
    globals["duoEvents"] = json!([]);
    let globals = globals.to_string().replace('<', "\\u003c");
    let nonce = uuid::Uuid::new_v4().simple();
    // Monaco loads additional inline styles from the CE editor chunks.
    let pipeline_styles;
    let editor_styles = match id {
        "projects:commit:show" => concat!(
            "'sha256-0HgRyXgd8PYkC6Vxi+vy0FUyCnC5Cg7ZvjtLN88hGUo=' ",
            "'sha256-k7eGffyf7vvCxuWbL3XSoKzUQprJJSDctcqIaePGmds=' ",
            "'sha256-aaeS/fLI9FUTimBKSDWZMT+ZnP1WDoQri9umZCJktNc=' ",
            "'sha256-yK0aznD1nWNlzQlm2wdaNrym20s5X41194Kr3+t4DRc=' ",
            "'sha256-h+7J3E8Vu6UYfIY9uzYUUvaTT13C159Foa2/LW04/4I=' ",
            "'sha256-Mb4erXI6SOk0Qhbs/rVbXbRalwW/qFDddWA/L7dVe3Q=' ",
            "'sha256-XfrtgtOOuZqTtIcyey6aJYayDCZSwCsv55Cp/U1u9ZY=' ",
        ),
        "projects:compare:index" | "projects:compare:show" => concat!(
            "'sha256-0HgRyXgd8PYkC6Vxi+vy0FUyCnC5Cg7ZvjtLN88hGUo=' ",
            "'sha256-k7eGffyf7vvCxuWbL3XSoKzUQprJJSDctcqIaePGmds=' ",
            "'sha256-aaeS/fLI9FUTimBKSDWZMT+ZnP1WDoQri9umZCJktNc='",
        ),
        "projects:merge_requests:creations:new" | "projects:merge_requests:show" => concat!(
            "'sha256-0HgRyXgd8PYkC6Vxi+vy0FUyCnC5Cg7ZvjtLN88hGUo=' ",
            "'sha256-k7eGffyf7vvCxuWbL3XSoKzUQprJJSDctcqIaePGmds=' ",
            "'sha256-aaeS/fLI9FUTimBKSDWZMT+ZnP1WDoQri9umZCJktNc=' ",
            "'sha256-vX9m4ziKbnqMyhb7Md6qPBJjqrd6Zzltti1VxiC4Jp4=' ",
            "'sha256-93aahvV4gbNP9MSh0ls/Vt+jvGgjDYHEdaniqEe6uNs='",
        ),
        "projects:wikis:show" | "projects:wikis:pages" | "projects:wikis:history" => {
            "'sha256-C6nMWer6eWIvbdDw8hlOIVPu9Uy6g5IMPQldDqFOIkw='"
        }
        "projects:wikis:diff" => concat!(
            "'sha256-C6nMWer6eWIvbdDw8hlOIVPu9Uy6g5IMPQldDqFOIkw=' ",
            "'sha256-vX9m4ziKbnqMyhb7Md6qPBJjqrd6Zzltti1VxiC4Jp4='",
        ),
        "projects:ci:pipeline_editor:show" => {
            pipeline_styles = format!(
                "{} 'sha256-6kf9nV5ZAifynJzdlb2kkdyFprEgF96sqE2d+4Bejg0='",
                include_str!("stock_shell/editor_styles.txt").trim()
            );
            &pipeline_styles
        }
        "snippets:new"
        | "snippets:edit"
        | "projects:snippets:new"
        | "projects:snippets:edit"
        | "projects:blob:new"
        | "projects:blob:edit" => include_str!("stock_shell/editor_styles.txt").trim(),
        _ => "",
    };
    let policy = HeaderValue::from_str(&format!(
        "default-src 'none'; script-src 'self' 'nonce-{nonce}'; style-src 'self' {STOCK_STYLE_HASHES} {editor_styles}; style-src-attr 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; font-src 'self'; worker-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ))
    .map_err(internal)?;
    let locale_tag = app
        .stock_ce_assets
        .as_ref()
        .and_then(|assets| assets.locale(lang))
        .map_or_else(String::new, |source| {
            format!(r#"<script defer src="{}"></script>"#, escape(source))
        });
    // CE initializes Jed once from window.translations before the page bundle runs.
    let translations = if lang == "en"
        && matches!(
            id,
            "dashboard:home"
                | "admin:hooks:index"
                | "admin:hooks:edit"
                | "projects:pipelines:index"
                | "projects:ci:pipeline_editor:show"
                | "projects:packages:packages:index"
                | "projects:registry:repositories:index"
        ) {
        let brand = crate::web::brand::current().name_html();
        let mut data = json!({"domain":"messages","locale_data":{"messages":{
            "":{"domain":"messages","lang":"en","plural_forms":"nplurals=2; plural=(n != 1);"},
            "Get up and running with GitLab CI/CD":[format!("Get up and running with {brand} CI/CD")],
            "Homepage|Use GitLab locally":[format!("Use {brand} locally")],
            "Homepage|Remove Use GitLab locally widget":[format!("Remove Use {brand} locally widget")],
            "Homepage|Use GitLab locally widget was removed.":[format!("Use {brand} locally widget was removed.")],
            "Webhooks|Used to validate requests from GitLab. Sent in the %{codeStart}X-Gitlab-Token%{codeEnd} HTTP header.":
                [format!("Used to validate requests from {brand}. Sent in the %{{codeStart}}X-Gitlab-Token%{{codeEnd}} HTTP header.")],
            "Webhooks|Used to validate requests from GitLab. Sent in the %{codeStart}webhook-signature%{codeEnd} HTTP header. %{linkStart}How to use a signing token?%{linkEnd}":
                [format!("Used to validate requests from {brand}. Sent in the %{{codeStart}}webhook-signature%{{codeEnd}} HTTP header. %{{linkStart}}How to use a signing token?%{{linkEnd}}")]
        }}});
        for key in [
            "Pipelines|Get started with GitLab CI/CD",
            "Pipelines|\"Hello world\" with GitLab CI",
            "Pipelines|Use a template based on your project's language or framework to get started with GitLab CI/CD.",
            "Pipelines|Learn how to set up and use GitLab CI/CD with guided tutorials, videos, and best practices.",
            "PackageRegistry|Learn how to %{noPackagesLinkStart}publish and share your packages%{noPackagesLinkEnd} with GitLab.",
            "PackageRegistry|For more information on Composer packages in GitLab, %{linkStart}see the documentation.%{linkEnd}",
            "ContainerRegistry|If you are not already logged in, you need to authenticate to the container registry by using your GitLab username and password. If you have %{twofaDocLinkStart}Two-Factor Authentication%{twofaDocLinkEnd} enabled, use a %{personalAccessTokensDocLinkStart}personal access token%{personalAccessTokensDocLinkEnd} instead of a password.",
            "ContainerRegistry|GitLab is unable to validate this signature automatically. Validate the signature manually before trusting it.",
        ] {
            if let Some((_, message)) = key.split_once('|') {
                data["locale_data"]["messages"][key] = json!([message.replace("GitLab", brand)]);
            }
        }
        format!("window.translations={data};")
    } else {
        String::new()
    };
    let uploads = if let Some(project) = project
        && id.starts_with("projects:merge_requests:")
        && !actor.is_empty()
    {
        let path = format!("/{}/{}/-/uploads", project.owner, project.name);
        format!(
            "window.uploads_path={};",
            json!(path).to_string().replace('<', r"\u003c")
        )
    } else {
        String::new()
    };
    // GitLab's doorkeeper/_pointer_events_guard runs before the consent buttons.
    let consent_guard = if id == "oauth:authorizations:new" {
        format!(
            r#"<script nonce="{nonce}">{}</script>"#,
            include_str!("../../../web/settings/oauth_guard.js")
        )
    } else {
        String::new()
    };
    let shell_start = shell.before_content;
    let shell_end = shell.after_content;
    let login = if actor.is_empty() {
        "user-logged-out"
    } else {
        "user-logged-in"
    };
    let mut context = String::new();
    if let Some(project) = project {
        if project.namespace_kind == "group" {
            context = format!(
                r#" data-group="{}" data-group-full-path="{}""#,
                escape(&project.namespace_path),
                escape(&project.owner)
            );
        }
        context.push_str(&format!(r#" data-namespace-id="{}" data-project="{}" data-project-full-path="{}/{}" data-project-id="{}""#,
            project.namespace_id, escape(&project.name), escape(&project.owner), escape(&project.name), project.api_id));
    } else if let Some(full_path) = shell.group_path {
        let short = full_path.rsplit('/').next().unwrap_or(&full_path);
        context = format!(
            r#" data-group="{}" data-group-full-path="{}""#,
            escape(short),
            escape(&full_path),
        );
    }
    // shared/boards/show supplies a full-width content wrapper and a sidebar target.
    let (page_classes, container, portal) = if id == "projects:commit:show" {
        ("", "", "")
    } else if id == "projects:wikis:show" {
        ("", "project-highlight-puc", "")
    } else if matches!(
        id,
        "projects:wikis:pages" | "projects:wikis:history" | "projects:wikis:diff"
    ) {
        ("", "container-fluid container-limited", "")
    } else if boards_page(id) {
        (
            " issue-boards-page gl-overflow-auto",
            "issue-boards-content js-focus-mode-board",
            r#"<div id="js-right-sidebar-portal"></div>"#,
        )
    } else if id == "groups:work_items:index" {
        ("", "container-fluid not-container-limited", "")
    } else if matches!(
        id,
        "groups:merge_requests"
            | "projects:merge_requests:index"
            | "projects:pipelines:show"
            | "projects:ci:pipeline_editor:show"
    ) {
        // These CE views set @force_fluid_layout for both user layouts.
        ("", "container-fluid", "")
    } else {
        ("", "container-fluid repository-max-width", "")
    };
    let container = match (container, appearance.fluid()) {
        ("container-fluid container-limited", true) => "container-fluid",
        ("container-fluid repository-max-width", false) => {
            "container-fluid container-limited repository-max-width"
        }
        _ => container,
    };
    let html = format!(
        r#"<!doctype html>
<html lang="{lang}" class="{appearance_classes} with-top-bar{page_classes} with-header page-with-panels {login}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · GitCrab</title>
<script nonce="{nonce}">{color_mode_script}window.gon={bootstrap};window.gl={globals};{uploads}{translations}</script>
{locale_tag}
{base_assets}
{assets}
</head><body data-page="{id}" data-page-type-id="{type_id}"{context}>
{shell_start}
<div class="{container}">
<main id="content-body" class="content gl-@container/panel" tabindex="-1">
<div id="js-drawer-container"></div>
{consent_guard}{body}
</main></div>
{portal}
{shell_end}
</body></html>"#,
        title = escape(title),
        id = escape(id),
        color_mode_script = appearance.color_mode_script(),
        type_id = escape(type_id),
    );
    Ok((
        [
            (header::CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (header::CONTENT_SECURITY_POLICY, policy),
            (
                header::X_CONTENT_TYPE_OPTIONS,
                HeaderValue::from_static("nosniff"),
            ),
        ],
        Html(crate::web::brand::current().page(html, true)),
    )
        .into_response())
}

pub(crate) fn with_path<'a>(
    origin: &Url,
    parts: impl IntoIterator<Item = &'a str>,
) -> WebResult<Url> {
    let mut url = origin.clone();
    url.set_query(None);
    url.set_fragment(None);
    url.path_segments_mut()
        .map_err(|_| internal("Invalid project URL"))?
        .clear()
        .extend(parts);
    Ok(url)
}

pub(in crate::v4) fn download_links(
    root: &Url,
    project_id: i64,
    name: &str,
    kind: Option<&str>,
) -> String {
    let mut links = Vec::new();
    for ext in ["zip", "tar.gz", "tar.bz2", "tar"] {
        let mut path = root.clone();
        path.set_path(&format!(
            "/api/v4/projects/{project_id}/repository/archive.{ext}"
        ));
        path.query_pairs_mut().append_pair("sha", name);
        if let Some(kind) = kind {
            path.query_pairs_mut().append_pair("ref_type", kind);
        }
        links.push(json!({"text":ext,"path":&path[url::Position::BeforePath..]}));
    }
    escape(&json!(links).to_string())
}

struct Shell {
    before_content: String,
    after_content: &'static str,
    viewer: Value,
    group_path: Option<String>,
}

#[derive(sqlx::FromRow)]
struct SidebarViewer {
    id: i64,
    text_editor: Option<String>,
    appearance: Option<Value>,
    name: String,
    has_avatar: bool,
    can_create_project: bool,
    can_create_group: bool,
    project_writable: bool,
    snippets_enabled: bool,
}

async fn project(
    app: &App,
    project: &Project,
    actor: &str,
    root: &Url,
    branch: &str,
    page: &Page<'_>,
    actions: &str,
) -> WebResult<Shell> {
    let Page {
        lang,
        reference,
        active,
        ..
    } = *page;
    let path = root.path();
    let (reference, kind) = reference.unwrap_or((branch, "heads"));
    let query = match kind {
        "heads" => "?ref_type=heads",
        "tags" => "?ref_type=tags",
        _ => "",
    };
    // CE links directly to the default branch from the project overview.
    // A selected branch or tag still needs its namespace on repository pages.
    let tree_query = if active == "project_overview" && kind == "heads" {
        ""
    } else {
        query
    };
    let file_root = format!("{path}/-/tree/{reference}{tree_query}");
    let history = format!("{path}/-/commits/{reference}{query}");
    let work_items = format!("{path}/-/work_items");
    let full_path = format!("{}/{}", project.owner, project.name);
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let repository = text("Repository", "Репозиторий");
    let repository_visible = project.code_visible()
        && (matches!(page.reference, Some((_, "heads")))
            || has_branches(app, project, actor).await?);
    let mut code = if repository_visible {
        vec![
            item("files", repository, &file_root, active),
            item(
                "branches",
                text("Branches", "Ветки"),
                &format!("{path}/-/branches"),
                active,
            ),
            item("commits", text("Commits", "Коммиты"), &history, active),
            item(
                "tags",
                text("Tags", "Теги"),
                &format!("{path}/-/tags"),
                active,
            ),
            item(
                "graphs",
                text("Repository graph", "Граф репозитория"),
                &format!("{path}/-/network/{reference}{query}"),
                active,
            ),
            item(
                "compare",
                text("Compare revisions", "Сравнение ревизий"),
                &format!("{path}/-/compare"),
                active,
            ),
        ]
    } else {
        Vec::new()
    };
    let (merge_requests, editor): (bool, bool) = sqlx::query_as(
        "SELECT forge_merge_requests_available($1,$2),
            coalesce(builds_access_level,'enabled') <> 'disabled' AND NOT archived
            AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id)
            AND NOT forge_group_archived(namespace_id)
         FROM forge_projects WHERE id=$1",
    )
    .bind(project.id)
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    if merge_requests && project.code_visible() {
        let mut link = item(
            "project_merge_request_list",
            text("Merge requests", "Запросы на слияние"),
            &format!("{path}/-/merge_requests"),
            active,
        );
        link["pill_count_field"] = json!("openMergeRequestsCount");
        code.insert(0, link);
    }
    let mut issues = item("project_issue_list", "Work items", &work_items, active);
    issues["pill_count_field"] = json!("openWorkItemsCount");
    let mut builds = vec![
        item(
            "pipelines",
            text("Pipelines", "Конвейеры"),
            &format!("{path}/-/pipelines"),
            active,
        ),
        item(
            "build/jobs",
            text("Jobs", "Задания"),
            &format!("{path}/-/jobs"),
            active,
        ),
        item(
            "pipeline_schedules",
            text("Pipeline schedules", "Расписания конвейеров"),
            &format!("{path}/-/pipeline_schedules"),
            active,
        ),
    ];
    let level = project
        .direct_level
        .max(project.group_level)
        .unwrap_or_default();
    if editor && level >= 30 && project.code_visible() {
        builds.insert(
            2,
            item(
                "pipeline_editor",
                text("Pipeline editor", "Редактор конвейера"),
                &format!("{path}/-/ci/editor"),
                active,
            ),
        );
    }
    if super::stock_artifacts::enabled(app) && level >= 20 {
        builds.push(item(
            "project_artifacts",
            text("Artifacts", "Артефакты"),
            &format!("{path}/-/artifacts"),
            active,
        ));
    }
    let wiki = crate::v4::integrations::wiki::links(app, project, actor).await?;
    let mut plan = vec![
        issues,
        item(
            "boards",
            text("Issue boards", "Доски задач"),
            &format!("{path}/-/boards"),
            active,
        ),
    ];
    if !wiki.issues {
        plan.clear();
    }
    if let Some(tracker) = &wiki.tracker {
        let mut link = item(
            "external_issue_tracker",
            &tracker.title,
            &tracker.link,
            active,
        );
        link["link_classes"] = json!("shortcuts-external_tracker");
        link["description"] = json!(text(
            "View issues in your external issue tracker",
            "Просмотр задач во внешнем трекере"
        ));
        link["library_icon"] = json!("external-link");
        plan.insert(1.min(plan.len()), link);
    }
    if wiki.confluence.is_some() {
        let mut link = item(
            "confluence",
            "Confluence",
            &format!("{path}/-/wikis/-/confluence"),
            active,
        );
        link["link_classes"] = json!("shortcuts-confluence");
        plan.push(link);
    } else if wiki.builtin {
        plan.push(item(
            "project_wiki",
            text("Wiki", "Вики"),
            &format!("{path}/-/wikis"),
            active,
        ));
    }
    if let Some(url) = &wiki.external {
        let mut link = item(
            "external_wiki",
            text("External wiki", "Внешняя вики"),
            url,
            active,
        );
        link["link_classes"] = json!("shortcuts-external_wiki");
        plan.push(link);
    }
    if project.code_visible() {
        plan.push(item(
            "milestones",
            text("Milestones", "Этапы"),
            &format!("{path}/-/milestones"),
            active,
        ));
        plan.push(item(
            "labels",
            text("Labels", "Метки"),
            &format!("{path}/-/labels"),
            active,
        ));
        code.push(item(
            "snippets",
            text("Snippets", "Сниппеты"),
            &format!("{path}/-/snippets"),
            active,
        ));
    }
    let mut deploy = Vec::new();
    if project.code_visible() {
        if crate::v4::releases::check_read(app, project).await? {
            deploy.push(item(
                "releases",
                text("Releases", "Релизы"),
                &format!("{path}/-/releases"),
                active,
            ));
        }
        deploy.push(item(
            "packages_registry",
            text("Package registry", "Реестр пакетов"),
            &format!("{path}/-/packages"),
            active,
        ));
    }
    if crate::v4::registry_repositories::web::visible(app, actor, project.api_id).await? {
        deploy.push(item(
            "container_registry",
            text("Container registry", "Реестр контейнеров"),
            &format!("{path}/container_registry"),
            active,
        ));
    }
    if wiki.pages {
        deploy.push(item("pages", "Pages", &format!("{path}/pages"), active));
    }
    let mut overview = item("project_overview", &project.display_name, path, active);
    overview["entity_id"] = json!(project.api_id);
    overview["avatar"] = json!(project.avatar_path());
    let mut menu = vec![
        overview,
        group("plan_menu", text("Plan", "План"), "planning", plan),
        group("build_menu", text("Build", "Сборка"), "rocket", builds),
    ];
    if !deploy.is_empty() {
        menu.push(group(
            "deploy_menu",
            text("Deploy", "Развёртывание"),
            "deployments",
            deploy,
        ));
    }
    if super::stock_environment::show_link(app, project).await? {
        let mut environments = item(
            "environments",
            text("Environments", "Окружения"),
            &format!("{path}/-/environments"),
            active,
        );
        environments["icon"] = json!("environment");
        menu.push(group(
            "operations_menu",
            text("Operate", "Эксплуатация"),
            "cloud-pod",
            vec![environments],
        ));
    }
    if wiki.issues && super::stock_lists::incidents_available(app) {
        let mut incidents = item(
            "incidents",
            text("Incidents", "Инциденты"),
            &format!("{path}/-/incidents"),
            active,
        );
        incidents["description"] = json!("Manage incident response and resolution");
        incidents["library_icon"] = json!("work-item-incident");
        menu.push(group(
            "monitor_menu",
            text("Monitor", "Мониторинг"),
            "monitor",
            vec![incidents],
        ));
    }
    if repository_visible {
        menu.push(group(
            "analyze_menu",
            text("Analyze", "Анализ"),
            "chart",
            vec![item(
                "contributors",
                text("Contributor analytics", "Аналитика участников"),
                &format!("{path}/-/graphs/{reference}{query}"),
                active,
            )],
        ));
    }
    if project.code_visible() {
        menu.insert(
            1,
            group(
                "manage_menu",
                text("Manage", "Управление"),
                "users",
                vec![item(
                    "members",
                    text("Members", "Участники"),
                    &format!("{path}/-/project_members"),
                    active,
                )],
            ),
        );
        if !code.is_empty() {
            menu.insert(3, group("code_menu", text("Code", "Код"), "code", code));
        }
    }
    if crate::access::Permission::from_role(&project.role)
        .is_ok_and(|permission| permission >= crate::access::Permission::Maintain)
    {
        menu.push(group(
            "settings_menu",
            text("Settings", "Настройки"),
            "settings",
            vec![
                item(
                    "general",
                    text("General", "Общие"),
                    &format!("{path}/edit"),
                    active,
                ),
                item(
                    "ci_cd",
                    "CI/CD",
                    &format!("{path}/-/settings/ci_cd"),
                    active,
                ),
                item(
                    "merge_request_settings",
                    text("Merge requests", "Запросы на слияние"),
                    &format!("{path}/-/settings/merge_requests"),
                    active,
                ),
                item(
                    "repository",
                    repository,
                    &format!("{path}/-/settings/repository"),
                    active,
                ),
                item(
                    "integrations",
                    text("Integrations", "Интеграции"),
                    &format!("{path}/-/settings/integrations"),
                    active,
                ),
                item(
                    "webhooks",
                    text("Webhooks", "Вебхуки"),
                    &format!("{path}/-/hooks"),
                    active,
                ),
            ],
        ));
    }
    let mut breadcrumbs = Vec::new();
    let mut names = project.namespace_full_name.split(" / ");
    let mut namespace = String::new();
    for slug in project.owner.split('/') {
        namespace.push_str(slug);
        let href = crate::v4::groups::web_url(app, &project.namespace_kind, &namespace);
        breadcrumbs
            .push(json!({"text":names.next().unwrap_or(slug),"href":href,"avatarPath":null}));
        namespace.push('/');
    }
    breadcrumbs
        .push(json!({"text":project.display_name,"href":path,"avatarPath":project.avatar_path()}));
    if active == "files" {
        breadcrumbs.push(json!({"text":repository,"href":file_root,"avatarPath":null}));
    } else if active == "boards" {
        breadcrumbs.push(json!({"text":text("Issue Boards","Доски задач"),"href":format!("{path}/-/boards"),"avatarPath":null}));
    } else if page.id == "projects:edit" {
        breadcrumbs.push(json!({"text":text("General Settings","Общие настройки"),"href":format!("{path}/edit"),"avatarPath":null}));
    } else if page.id == "projects:forks:new" {
        breadcrumbs.push(json!({"text":text("Fork project", "Создать форк проекта"),"href":format!("{path}/-/forks/new"),"avatarPath":null}));
    } else if active != "project_overview"
        && let Some(link) = menu
            .iter()
            .filter_map(|group| group.get("items")?.as_array())
            .flatten()
            .find(|link| link["id"] == active)
    {
        breadcrumbs.push(json!({"text":link["title"],"href":link["link"],"avatarPath":null}));
    }
    if matches!(
        page.id,
        "projects:wikis:show" | "projects:wikis:history" | "projects:wikis:diff"
    ) && !page.type_id.is_empty()
    {
        breadcrumbs.push(json!({"text":page.title,"href":null,"avatarPath":null}));
    }
    if page.id == "projects:merge_requests:show" {
        let iid = page.type_id;
        breadcrumbs.push(json!({"text":format!("!{iid}"),"href":format!("{path}/-/merge_requests/{iid}"),"avatarPath":null}));
    }
    let mut sidebar = json!({
        "logo_url": crate::web::brand::current().logo_url(),
        "panel_type": "project",
        "current_context_header": text("Project", "Проект"),
        "current_menu_items": menu,
        "is_logged_in": !actor.is_empty(),
        "create_new_menu_groups": [],
        "search": {"search_context": {"project": {"id":project.api_id,"name":project.display_name}}},
        "work_items": {"full_path": full_path},
        "pinned_items": read_current_pins(app, actor, "project").await?,
    });
    let mut viewer = Value::Null;
    if !actor.is_empty() {
        let account: SidebarViewer = sqlx::query_as(
            "SELECT a.api_id AS id,coalesce(a.display_name,a.username) AS name,
                a.profile_details->>'text_editor' AS text_editor,
                a.profile_details->'appearance' AS appearance,
                EXISTS(SELECT FROM account_avatars WHERE username=$1) AS has_avatar,
                forge_personal_project_allowed(a.username) AS can_create_project,
                a.instance_admin OR (a.can_create_group AND s.top_level_group_creation_enabled) AS can_create_group,
                NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
                    AND NOT forge_group_archived(p.namespace_id) AS project_writable,
                p.snippets_access_level<>'disabled' AS snippets_enabled
             FROM accounts a CROSS JOIN instance_settings s CROSS JOIN forge_projects p WHERE a.username=$1 AND p.id=$2",
        )
        .bind(actor)
        .bind(project.id)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
        sidebar["create_new_menu_groups"] = create_menu(
            &account,
            path,
            lang,
            level,
            &wiki,
            merge_requests && repository_visible,
            project.code_visible(),
        );
        let SidebarViewer {
            id,
            name,
            has_avatar,
            ..
        } = account;
        let avatar_path = has_avatar.then(|| format!("/api/v4/users/{id}/avatar"));
        viewer = json!({"id":id,"username":actor,"name":name,"avatar_url":avatar_path,
            "text_editor": account.text_editor,"appearance":account.appearance});
        sidebar["name"] = json!(name);
        sidebar["username"] = json!(actor);
        sidebar["avatar_url"] = json!(avatar_path);
        sidebar["admin_mode"] = json!({"user_is_admin": false});
        sidebar["status"] = crate::v4::user_status::sidebar(app, actor).await?;
        sidebar["user_counts"] = personal::navigation_counts(app, actor).await?;
        sidebar["current_context"] = json!({
            "namespace": "projects",
            "item": {"id":project.api_id,"name":project.display_name,
                "namespace":project.namespace_full_name,"fullPath":full_path,"webUrl":path,"avatarUrl":project.avatar_path()},
        });
    }
    let command_palette = if repository_visible {
        // The finder appends the file path to the blob URL, so a ref_type query
        // cannot disambiguate a tag. Pin both the index and its links together.
        let commit;
        let reference = if kind == "tags" {
            let tag = percent_encoding::percent_decode_str(reference)
                .decode_utf8()
                .map_err(|_| crate::access::missing())?;
            let (_, repo) = crate::v4::open_repository(app, actor.to_owned(), project.clone())?;
            commit = repo
                .commit(Some(&format!("refs/tags/{tag}")))
                .await?
                .ok_or_else(crate::access::missing)?;
            commit.as_str()
        } else {
            reference
        };
        json!({"project_files_url":format!("{path}/-/files/{reference}.json"),
            "project_blob_url":format!("{path}/-/blob/{reference}")})
    } else {
        json!({})
    };
    Ok(navigation(
        page.id,
        sidebar,
        command_palette,
        breadcrumbs,
        actions,
        viewer,
    ))
}

fn boards_page(id: &str) -> bool {
    id.starts_with("projects:boards:") || id.starts_with("groups:boards:")
}

fn navigation(
    id: &str,
    sidebar: Value,
    command_palette: Value,
    breadcrumbs: Vec<Value>,
    actions: &str,
    viewer: Value,
) -> Shell {
    let group_path = sidebar["current_context"]["item"]["fullPath"]
        .as_str()
        .filter(|_| sidebar["panel_type"] == "group")
        .map(str::to_owned);
    let sidebar = escape(&sidebar.to_string());
    let command_palette = escape(&command_palette.to_string());
    let breadcrumbs = escape(&json!(breadcrumbs).to_string());
    let layout = if id.starts_with("projects:wikis:") {
        " page-gutter has-wiki-sidebar"
    } else if id.ends_with(":milestones:show") {
        " right-sidebar-expanded"
    } else if id == "groups:work_items:index" {
        " issuable-bulk-update-sidebar"
    } else {
        ""
    };
    let panel = if boards_page(id) {
        " gl-relative gl-pb-0"
    } else {
        ""
    };
    let before_content = format!(
        r#"
<header class="super-topbar js-super-topbar"></header>
<div class="layout-page js-page-layout page-with-super-sidebar{layout}">
<aside class="js-super-sidebar super-sidebar super-sidebar-loading" data-sidebar="{sidebar}"
 data-command-palette="{command_palette}" data-is-saas="false"></aside>
<div class="broadcast-wrapper gl-rounded-lg gl-overflow-hidden"></div>
<div class="panels-container gl-flex gl-gap-3">
<div class="content-panels gl-flex-1 gl-w-full gl-flex gl-gap-0 gl-relative js-content-panels gl-@container/content-panels">
<div class="paneled-view static-panel js-static-panel js-paneled-view content-wrapper{panel}">
<div class="panel-header gl-@container/panel"><div class="panel-header-inner js-panel-header-inner">
<div id="js-vue-page-breadcrumbs-wrapper" data-testid="breadcrumb-links">
<div id="js-vue-page-breadcrumbs" data-breadcrumbs-json="{breadcrumbs}"></div>
<div id="js-injected-page-breadcrumbs"></div></div>
<div class="panel-header-inner-actions" id="shell-breadcrumb-actions">{actions}<div class="panel-header-inner-actions-portal-target js-panel-actions-portal-target"></div></div>
</div></div>
<div class="panel-content"><div class="panel-content-inner js-static-panel-inner">
<div class="flash-container flash-container-page sticky" data-testid="flash-container">
<div id="js-global-alerts"></div></div>"#
    );
    Shell {
        before_content,
        after_content: "</div></div></div><div id=\"contextual-panel-portal\" class=\"paneled-view-portal\"></div></div></div></div>",
        viewer,
        group_path,
    }
}

async fn has_branches(app: &App, project: &Project, actor: &str) -> WebResult<bool> {
    let (_, repo) = crate::v4::open_repository(app, actor.to_owned(), project.clone())?;
    let refs = repo
        .read(
            &[
                "for-each-ref",
                "--count=1",
                "--format=%(objectname)",
                "refs/heads",
            ],
            128,
        )
        .await?;
    Ok(!refs.is_empty())
}

fn item(id: &str, title: &str, link: &str, active: &str) -> Value {
    json!({"id":id,"title":title,"link":link,"is_active":id == active})
}

fn group(id: &str, title: &str, icon: &str, items: Vec<Value>) -> Value {
    let active = items.iter().any(|item| item["is_active"] == true);
    json!({"id":id,"title":title,"icon":icon,"is_active":active,"items":items})
}

// The CE dropdown accepts links as well as modal components. Use the existing
// creation forms for actions whose CE dialogs aren't shipped with the shell.
fn create_link(id: &str, text: &str, href: &str) -> Value {
    let mut attrs = json!({
        "data-track-label": id,
        "data-track-action": "click_link",
        "data-track-property": "nav_create_menu",
        "data-testid": "create_menu_item",
        "data-qa-create-menu-item": id,
    });
    if id == "new_wiki_page" {
        attrs["data-event-tracking"] = json!("click_new_wiki_page_in_create_menu");
        attrs["data-event-label"] = json!("project");
    }
    json!({"text":text,"href":href,"component":null,"extraAttrs":attrs})
}

fn create_menu(
    account: &SidebarViewer,
    path: &str,
    lang: &str,
    level: i32,
    wiki: &crate::v4::integrations::wiki::Links,
    merge_requests: bool,
    code_visible: bool,
) -> Value {
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let snippet = text("New snippet", "Новый сниппет");
    let mut project = Vec::new();
    if account.project_writable {
        if wiki.issues {
            project.push(create_link(
                "new_work_item",
                text("New work item", "Новый рабочий элемент"),
                &format!("{path}/-/work_items/new"),
            ));
        }
        if level >= 30 && merge_requests {
            project.push(create_link(
                "new_mr",
                text("New merge request", "Новый запрос на слияние"),
                &format!("{path}/-/merge_requests/new"),
            ));
        }
        if level >= 30 && wiki.builtin && wiki.confluence.is_none() {
            project.push(create_link(
                "new_wiki_page",
                "New wiki page",
                &format!("{path}/-/wikis?new_wiki_page=1"),
            ));
        }
        if level >= 20 && account.snippets_enabled {
            project.push(create_link(
                "new_snippet",
                snippet,
                &format!("{path}/-/snippets/new"),
            ));
        }
        if level >= 40 && code_visible {
            project.push(create_link(
                "invite",
                text("Invite members", "Пригласить участников"),
                &format!("{path}/-/project_members"),
            ));
        }
    }
    create_groups(
        account.can_create_project,
        account.can_create_group,
        lang,
        project,
    )
}

#[derive(Default, sqlx::FromRow)]
pub(crate) struct Account {
    pub id: i64,
    pub name: String,
    pub avatar: bool,
    pub appearance: Option<Value>,
    pub instance_admin: bool,
    pub can_create_project: bool,
    pub can_create_group: bool,
}

impl Account {
    pub(crate) async fn load(app: &App, actor: &str) -> WebResult<Self> {
        sqlx::query_as("SELECT a.api_id AS id,coalesce(a.display_name,a.username) AS name,a.instance_admin,
            a.profile_details->'appearance' AS appearance,
            EXISTS(SELECT FROM account_avatars WHERE username=$1) AS avatar,
            forge_personal_project_allowed(a.username) AS can_create_project,
            a.instance_admin OR (a.can_create_group AND s.top_level_group_creation_enabled) AS can_create_group
            FROM accounts a CROSS JOIN instance_settings s WHERE a.username=$1")
        .bind(actor)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(crate::access::missing)
    }
}

pub(crate) fn create_groups(
    can_create_project: bool,
    can_create_group: bool,
    lang: &str,
    project: Vec<Value>,
) -> Value {
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let snippet = text("New snippet", "Новый сниппет");
    let mut general = Vec::new();
    if can_create_project {
        general.push(create_link(
            "general_new_project",
            text("New project/repository", "Новый проект или репозиторий"),
            "/projects/new",
        ));
    }
    if can_create_group {
        general.push(create_link(
            "general_new_group",
            text("New group", "Новая группа"),
            "/groups/new",
        ));
    }
    general.push(create_link(
        "general_new_snippet",
        snippet,
        "/-/snippets/new",
    ));
    if project.is_empty() {
        return json!([{"name":"","items":general}]);
    }
    json!([
        {"name":text("In this project", "В этом проекте"),"items":project},
        {"name":text("In GitCrab", "В GitCrab"),"items":general},
    ])
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::v4::integrations::wiki::Links;

    #[test]
    fn planning_pages_use_their_own_static_panel_classes() {
        let panel =
            |id| navigation(id, json!({}), json!({}), vec![], "", Value::Null).before_content;
        for id in ["projects:boards:index", "groups:boards:show"] {
            let html = panel(id);
            assert!(html.contains("content-wrapper gl-relative gl-pb-0"));
            assert!(!html.contains("right-sidebar-expanded"));
        }
        for id in ["projects:milestones:show", "groups:milestones:show"] {
            let html = panel(id);
            assert!(html.contains("page-with-super-sidebar right-sidebar-expanded"));
            assert!(!html.contains("content-wrapper gl-relative gl-pb-0"));
        }
        assert!(!panel("projects:milestones:index").contains("right-sidebar-expanded"));
    }

    #[test]
    fn create_menu_respects_roles_features_and_creation_limits() {
        let mut viewer = SidebarViewer {
            id: 1,
            text_editor: None,
            appearance: None,
            name: "Reader".into(),
            has_avatar: false,
            can_create_project: false,
            can_create_group: false,
            project_writable: true,
            snippets_enabled: true,
        };
        let mut features = Links {
            issues: true,
            builtin: true,
            ..Links::default()
        };
        let menu = |viewer: &SidebarViewer, features: &Links, level| {
            create_menu(viewer, "/g/p", "en", level, features, true, true)
        };
        for (level, count) in [(0, 1), (10, 1), (20, 2), (30, 4), (40, 5)] {
            let groups = menu(&viewer, &features, level);
            assert_eq!(groups[0]["items"].as_array().unwrap().len(), count);
            assert_eq!(groups[1]["items"].as_array().unwrap().len(), 1);
            assert_eq!(groups[1]["items"][0]["href"], "/-/snippets/new");
        }
        let ru = create_menu(&viewer, "/g/p", "ru", 30, &features, true, true);
        assert_eq!(ru[0]["name"], "В этом проекте");
        assert_eq!(ru[0]["items"][1]["text"], "Новый запрос на слияние");
        // The CE 19.6.2 Russian catalog leaves this message untranslated.
        assert_eq!(ru[0]["items"][2]["text"], "New wiki page");
        viewer.snippets_enabled = false;
        features.issues = false;
        features.confluence = Some("https://wiki.example.test".into());
        let groups = menu(&viewer, &features, 30);
        assert_eq!(groups[0]["items"].as_array().unwrap().len(), 1);
        assert_eq!(groups[0]["items"][0]["href"], "/g/p/-/merge_requests/new");
        viewer.project_writable = false;
        let groups = menu(&viewer, &features, 50);
        assert_eq!(groups.as_array().unwrap().len(), 1);
        assert_eq!(groups[0]["name"], "");
        assert_eq!(groups[0]["items"][0]["href"], "/-/snippets/new");
    }
}
