use crate::{
    App,
    access::{Permission, WebResult, internal},
    repository::Repo,
    v4::Project,
    web::escape,
};
use axum::response::Response;

use super::{
    stock_overview,
    stock_shell::{Page, render, render_with_actions, with_path},
};

const BLOB_ENTRY: &str = "pages.projects.blob.show.07b79c54.chunk.js";
const TREE_ENTRY: &str = "pages.projects.tree.show.ba3dc02f.chunk.js";
const PROJECT_TAGS: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/project-151a9817a5025101a378cb819b101dbf41d71ef89fc7854f61a94839702fe9f5.css">
<script defer src="/assets/webpack/85753.9b87e2ed.chunk.js"></script>
<script defer src="/assets/webpack/pages.projects.show.731976fc.chunk.js"></script>"#;
#[derive(Clone, Copy)]
pub(super) enum View<'a> {
    Blob(&'static str, &'a str),
    Tree(&'static str),
    Project(&'static str),
}

pub(super) async fn auxiliary(
    app: &App,
    project: &Project,
    repo: &Repo,
    sha: &str,
    path: &str,
    lang: &str,
) -> WebResult<Option<String>> {
    if !crate::v4::project_summary::is_readme(path) {
        return Ok(None);
    }
    let Some(slug) = crate::v4::wiki::web::home_slug(app, repo).await? else {
        return Ok(None);
    };
    let blob = super::lookup_blob(repo, sha, path).await?;
    let prefix = repo.blob_prefix(&blob.id, 8_000).await?;
    if prefix.contains(&0) || crate::lfs::pointers::pointer(&prefix).is_some() {
        return Ok(None);
    }
    let href = crate::v4::wiki::web::article_path(app, &project.owner, &project.name, &slug)?;
    let (label, link) = if lang == "ru" {
        ("Подробнее о проекте читайте", "в вики")
    } else {
        ("To learn more about this project, read", "the wiki")
    };
    let icon = stock_overview::sprite("information-o", "!gl-align-middle gl-mr-2");
    Ok(Some(format!(
        r#"<div class="blob-viewer" data-type="auxiliary">{icon} {label} <a href="{}">{link}</a>.</div>"#,
        escape(&href)
    )))
}

pub(super) async fn overview(
    app: &App,
    project: &Project,
    actor: &str,
    locale: &'static str,
    view: stock_overview::View<'_>,
) -> WebResult<Response> {
    let overview = stock_overview::build(app, project, actor, locale, view).await?;
    render_with_actions(
        app,
        project,
        actor,
        Page {
            lang: locale,
            active: "project_overview",
            body: &overview.body,
            assets: PROJECT_TAGS,
            id: "projects:show",
            type_id: "",
            title: &project.display_name,
            reference: None,
            globals: None,
        },
        &overview.actions,
    )
    .await
}

pub(super) async fn project(
    app: &App,
    project: &Project,
    repo: &Repo,
    locale: &'static str,
) -> WebResult<Response> {
    if repo.commit(None).await?.is_none() {
        return overview(
            app,
            project,
            &repo.actor,
            locale,
            stock_overview::View::Empty(repo),
        )
        .await;
    }
    page(
        app,
        project,
        repo,
        &project.default_branch,
        "",
        Some("heads"),
        View::Project(locale),
    )
    .await
}

pub(super) async fn page(
    app: &App,
    project: &Project,
    repo: &Repo,
    reference: &str,
    path: &str,
    ref_type: Option<&str>,
    view: View<'_>,
) -> WebResult<Response> {
    let is_project = matches!(view, View::Project(_));
    let (lang, auxiliary) = match view {
        View::Project(locale) | View::Tree(locale) => (locale, String::new()),
        View::Blob(locale, sha) => {
            let viewer = auxiliary(app, project, repo, sha, path, locale).await?;
            (locale, viewer.map(|html| format!(
                r#"<div class="blob-auxiliary-viewer gl-px-4 gl-py-3 gl-border-t">{html}</div>"#
            )).unwrap_or_default())
        }
    };
    let ref_type = ref_type.or_else(|| super::reference_type(reference));
    let reference = reference
        .strip_prefix("refs/heads/")
        .or_else(|| reference.strip_prefix("refs/tags/"))
        .unwrap_or(reference);
    let project_path = format!("{}/{}", project.owner, project.name);
    let project_root = with_path(&app.origin, project_path.split('/'))?;
    let encoded_ref = with_path(&app.origin, reference.split('/'))?;
    let history = with_path(
        &app.origin,
        project_path
            .split('/')
            .chain(["-", "commits"])
            .chain(reference.split('/')),
    )?;
    let git_clone = with_path(&app.origin, format!("{project_path}.git").split('/'))?;
    let full_name = format!("{} / {}", project.namespace_full_name, project.display_name);
    let title_path = if path.is_empty() { "Files" } else { path };
    let title = if is_project {
        full_name.clone()
    } else {
        format!("{title_path} · {reference} · {full_name}")
    };
    let file_browser_style = if is_project {
        ""
    } else {
        r#" style="width:320px""#
    };
    let project_id = project.api_id;
    let downloads =
        super::stock_shell::download_links(&app.origin, project_id, reference, ref_type);
    let project_name = escape(&project.name);
    let project_path = escape(&project_path);
    let full_name = escape(&full_name);
    let type_id = format!("{reference}/{path}");
    let sidebar_ref = (
        encoded_ref.path().trim_start_matches('/'),
        ref_type.unwrap_or_default(),
    );
    let path = escape(path);
    let reference = escape(reference);
    let ref_type = escape(ref_type.unwrap_or_default());
    let encoded_ref = escape(encoded_ref.path().trim_start_matches('/'));
    let project_root = escape(project_root.path());
    let history = escape(history.path());
    let git_clone = escape(git_clone.as_str());
    let ssh_clone = project.json(app);
    let ssh_clone = escape(ssh_clone["ssh_url_to_repo"].as_str().unwrap_or_default());
    let ssh_settings = if app.ssh_info.is_some() {
        "/-/user_settings/ssh_keys"
    } else {
        ""
    };
    let can_download = repo.permission >= Permission::Read;
    let has_revs_file = if matches!(view, View::Blob(..)) {
        let ignore = format!(
            "refs/heads/{}:.git-blame-ignore-revs",
            project.default_branch
        );
        repo.output(&["cat-file", "-t", &ignore], 16)
            .await?
            .as_deref()
            == Some(b"blob\n")
    } else {
        false
    };
    let can_write = if repo.permission >= Permission::Write && ref_type == "heads" {
        let mut connection = app.db.acquire().await.map_err(internal)?;
        crate::v4::lifecycle::is_writable(&mut connection, project.id).await?
    } else {
        false
    };
    let new_blob_path = if can_write {
        format!("{project_root}/-/new/{encoded_ref}")
    } else {
        String::new()
    };
    let (page, entry, mount) = match view {
        View::Tree(_) | View::Project(_) => (
            if is_project {
                "projects:show"
            } else {
                "projects:tree:show"
            },
            TREE_ENTRY,
            format!(
                r#"<div id="js-tree-list" data-ref="{reference}" data-escaped-ref="{encoded_ref}"
 data-project-path="{project_path}" data-project-short-path="{project_name}" data-full-name="{full_name}"
 data-ref-type="{ref_type}" data-can-download-code="{can_download}"></div>"#,
            ),
        ),
        View::Blob(..) => (
            "projects:blob:show",
            BLOB_ENTRY,
            format!(
                r#"<div id="blob-content-holder" class="blob-content-holder">
<div id="js-view-blob-app" data-blob-path="{path}" data-can-download-code="{can_download}"
 data-escaped-ref="{encoded_ref}" data-full-name="{full_name}" data-original-branch="{reference}"
 data-project-path="{project_path}" data-ref-type="{ref_type}" data-resource-id="gid://gitlab/Project/{project_id}"
 data-has-revs-file="{has_revs_file}">
<div class="gl-spinner-container" role="status"><span aria-hidden="true" class="gl-spinner gl-spinner-md gl-spinner-dark"></span><span class="gl-sr-only">Loading</span></div>
</div></div>"#,
            ),
        ),
    };
    let mut tags = if is_project {
        PROJECT_TAGS.to_owned()
    } else {
        format!(
            r#"<script defer src="/assets/webpack/70156.209f8c3d.chunk.js"></script>
<script defer src="/assets/webpack/{entry}"></script>"#
        )
    };
    if matches!(view, View::Blob(..)) {
        tags.push_str(&format!(
            r#"<script defer src="/assets/shell/blob_history.js" data-project-root="{project_root}"></script>"#
        ));
    }
    let body = format!(
        r#"<div class="gl-flex navigation-root">
<div id="js-file-browser"{file_browser_style}></div>
<div id="tree-holder" class="tree-holder gl-w-full gl-min-w-0 gl-flex gl-flex-col gl-gap-5">
<div id="js-repository-blob-header-app" data-blob-path="{path}" data-ref="{reference}"
 data-escaped-ref="{encoded_ref}" data-ref-type="{ref_type}" data-root-ref="{root_ref}"
 data-project-id="{project_id}" data-project-path="{project_path}" data-full-name="{full_name}"
 data-project-root-path="{project_root}" data-project-short-path="{project_name}"
 data-breadcrumbs-can-edit-tree="{can_write}" data-breadcrumbs-can-push-code="{can_write}"
 data-breadcrumbs-new-blob-path="{new_blob_path}"
 data-download-links="{downloads}" data-history-link="{history}" data-http-url="{git_clone}" data-ssh-url="{ssh_clone}"
 data-user-settings-ssh-keys-path="{ssh_settings}"></div>
<div class="gl-bg-subtle gl-border gl-rounded-lg gl-overflow-clip">
<div id="js-last-commit" class="gl-flex gl-items-center gl-justify-center gl-m-auto" data-history-link="{history}" data-ref-type="{ref_type}">
<div class="gl-flex gl-grow gl-items-center gl-gap-3 gl-p-4" aria-hidden="true">
<div class="gl-animate-skeleton-loader gl-h-7 gl-w-7 gl-shrink-0 gl-rounded-full"></div>
<div class="gl-flex gl-grow gl-flex-col gl-gap-2">
<div class="gl-animate-skeleton-loader gl-h-4 gl-w-30 gl-max-w-full gl-rounded-default"></div>
<div class="gl-animate-skeleton-loader gl-h-3 gl-w-20 gl-max-w-full gl-rounded-default"></div>
</div></div></div><div id="js-blob-auxiliary-viewer">{auxiliary}</div></div>
{mount}
</div></div>"#,
        root_ref = escape(&project.default_branch),
    );
    let page = Page {
        lang,
        active: if is_project {
            "project_overview"
        } else {
            "files"
        },
        body: &body,
        assets: &tags,
        id: page,
        type_id: &type_id,
        title: &title,
        reference: Some(sidebar_ref),
        globals: None,
    };
    if is_project {
        let overview = stock_overview::build(
            app,
            project,
            &repo.actor,
            lang,
            stock_overview::View::Files(repo, &body),
        )
        .await?;
        render_with_actions(
            app,
            project,
            &repo.actor,
            Page {
                body: &overview.body,
                ..page
            },
            &overview.actions,
        )
        .await
    } else {
        render(app, project, &repo.actor, page).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use url::Url;

    #[test]
    fn stock_mount_escapes_ref_segments_without_losing_slashes() {
        let origin = Url::parse("https://forge.example/some/path?q=1#fragment").unwrap();
        let url = match with_path(&origin, ["feature", "docs#100%"]) {
            Ok(url) => url,
            Err(crate::access::WebError(status, message)) => panic!("{status}: {message}"),
        };
        assert_eq!(url.as_str(), "https://forge.example/feature/docs%23100%25");
    }
}
