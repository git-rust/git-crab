use super::{BranchQuery, Kind, branch_page};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    repository::Repo,
    v4::{
        bad_request, readable_repository,
        refs::{Branch, Tag, references, tag_values, write},
        web_repository::stock_shell,
    },
    web::escape,
};
use axum::{
    Extension, Form,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode, Uri, header},
    response::{IntoResponse, Redirect, Response},
};
use serde::Deserialize;
use serde_json::Value;
use url::Url;

const BRANCH_ASSETS: &str = concat!(
    r#"<link rel="stylesheet" href="/assets/page_bundles/branches-77cc7428c782b96bd6c170e84785fd61b8c028bd9487875a83123d070d708b1a.css">"#,
    r#"<script defer src="/assets/webpack/63819.357202a3.chunk.js"></script>"#,
    r#"<script defer src="/assets/webpack/pages.projects.branches.index.65fee61d.chunk.js"></script>"#,
);
const TAG_ASSETS: &str = concat!(
    r#"<script defer src="/assets/webpack/63819.357202a3.chunk.js"></script>"#,
    r#"<script defer src="/assets/webpack/pages.projects.tags.index.bffbcc58.chunk.js"></script>"#,
);
const TAG_SHOW_ASSETS: &str =
    r#"<script defer src="/assets/webpack/pages.projects.tags.show.d0575419.chunk.js"></script>"#;
const EMPTY_SEARCH: &str = include_str!("../../../../web/refs/empty_search.html");

mod new_ref;

pub(super) use new_ref::create;

pub(super) async fn page(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    kind: Kind,
    action: &str,
    uri: &Uri,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
    let root = repo
        .project_url
        .as_ref()
        .ok_or_else(|| internal("missing project URL"))?;
    if action == "new" {
        let Query(form) =
            Query::try_from_uri(uri).map_err(|_| bad_request("Invalid reference form"))?;
        return new_ref::page(app, headers, &project, &repo, kind, form, None).await;
    }
    if matches!(kind, Kind::Tags) && !action.is_empty() {
        let reference = super::super::one(&repo, "refs/tags/", action).await?;
        let tag = tag_values(app, &repo, vec![reference]).await?.remove(0);
        let body = tag_detail(root, &repo, project.api_id, &tag)?;
        let title = format!(
            "{} · Tags · {} / {}",
            tag.name, project.namespace_full_name, project.display_name
        );
        return stock_shell::render(
            app,
            &project,
            &repo.actor,
            stock_shell::Page {
                lang: crate::sessions::page_locale(headers),
                active: "tags",
                body: &body,
                assets: TAG_SHOW_ASSETS,
                id: "projects:tags:show",
                type_id: "",
                title: &title,
                reference: None,
                globals: None,
            },
        )
        .await;
    }
    let (tab, id, label, assets, body) = match kind {
        Kind::Branches => {
            let Query(mut query) = Query::<BranchQuery>::try_from_uri(uri)
                .map_err(|_| bad_request("Invalid branch page query"))?;
            if !action.is_empty() {
                query.state = Some(action.to_owned());
            }
            let default = &project.default_branch;
            let list = branch_page(&project, &repo, &query).await?;
            let body = branches(app, root, &repo, project.api_id, default, &query, list).await?;
            (
                "branches",
                "projects:branches:index",
                "Branches",
                BRANCH_ASSETS,
                body,
            )
        }
        Kind::Tags => {
            let Query(query) = Query::<TagQuery>::try_from_uri(uri)
                .map_err(|_| bad_request("Invalid tag page query"))?;
            let body = tags(app, root, &repo, project.api_id, query).await?;
            ("tags", "projects:tags:index", "Tags", TAG_ASSETS, body)
        }
    };
    let title = format!(
        "{label} · {} / {}",
        project.namespace_full_name, project.display_name
    );
    stock_shell::render(
        app,
        &project,
        &repo.actor,
        stock_shell::Page {
            lang: crate::sessions::page_locale(headers),
            active: tab,
            body: &body,
            assets,
            id,
            type_id: "",
            title: &title,
            reference: None,
            globals: None,
        },
    )
    .await
}

async fn branch_reviews(
    app: &App,
    repo: &Repo,
    list: &super::BranchPage<'_>,
) -> WebResult<std::collections::HashMap<String, (i64, String)>> {
    let names = list
        .groups
        .iter()
        .flat_map(|group| &group.branches)
        .filter(|branch| !branch.default)
        .map(|branch| branch.name.as_str())
        .collect::<Vec<_>>();
    if names.is_empty() {
        return Ok(Default::default());
    }
    let inactive = crate::v4::merge_requests::states(&app.db, repo)
        .await?
        .into_keys()
        .collect::<Vec<_>>();
    let rows: Vec<(String, i64, String)> = sqlx::query_as(
        "SELECT DISTINCT ON (r.source_branch) r.source_branch,r.iid,r.title FROM reviews r
            WHERE r.project_id=$1 AND forge_merge_requests_available($1,$2)
                AND r.source_branch=ANY($3) AND r.id<>ALL($4)
                AND NOT EXISTS(SELECT FROM review_sources s WHERE s.review_id=r.id AND s.source_project_id<>$1)
            ORDER BY r.source_branch, r.iid DESC"
    ).bind(repo.id).bind(&repo.actor).bind(&names).bind(&inactive)
        .fetch_all(&app.db).await.map_err(internal)?;
    Ok(rows
        .into_iter()
        .map(|(branch, iid, title)| (branch, (iid, title)))
        .collect())
}

async fn branches(
    app: &App,
    root: &Url,
    repo: &Repo,
    project_id: i64,
    default: &str,
    query: &BranchQuery,
    list: super::BranchPage<'_>,
) -> WebResult<String> {
    use std::fmt::Write as _;
    let can_delete_branches = repo.permission >= Permission::Write
        && !crate::protection::branches::pending_default(&repo.path).map_err(internal)?
        && crate::v4::lifecycle::is_writable(
            &mut *app.db.acquire().await.map_err(internal)?,
            repo.id,
        )
        .await?;
    let base = with_path(root, &["-", "branches"])?;
    let state = query.state.as_deref().unwrap_or("overview");
    let sorted_by = query.sort.as_deref().unwrap_or(if state == "stale" {
        "updated_asc"
    } else {
        "updated_desc"
    });
    let mut tabs = String::new();
    for (id, label, title) in [
        ("overview", "Overview", "overview of the branches"),
        ("active", "Active", "active branches"),
        ("stale", "Stale", "stale branches"),
        ("all", "All", "all branches"),
    ] {
        let href = if id == "overview" {
            base.path().to_owned()
        } else {
            format!("{}/{id}", base.path())
        };
        write!(
            tabs,
            include_str!("../../../../web/refs/branch_tab.html"),
            title = title,
            label = label,
            href = escape(&href),
            active = if state == id {
                " active gl-tab-nav-item-active"
            } else {
                ""
            },
        )
        .unwrap();
    }
    let path = escape(root.path());
    let actions = if can_delete_branches {
        let rules = if repo.permission >= Permission::Maintain {
            format!(
                r#"<a data-testid="view-branch-rules" class="gl-button btn btn-md btn-confirm btn-confirm-tertiary " href="{path}/-/settings/repository#branch-rules"><span class="gl-button-text">
View branch rules
</span></a>"#
            )
        } else {
            String::new()
        };
        format!(
            include_str!("../../../../web/refs/branch_actions.html"),
            rules = rules,
            default = escape(default),
            root = path
        )
    } else {
        String::new()
    };
    let mut body = format!(
        include_str!("../../../../web/refs/branches.html"),
        tabs = tabs,
        actions = actions,
        root = path,
        state = state,
        show_sort = state != "overview",
        sorted_by = escape(sorted_by),
        default = escape(default)
    );
    if list.groups.iter().all(|group| group.branches.is_empty()) {
        body.push_str(if query.search.as_deref().is_none_or(str::is_empty) {
            include_str!("../../../../web/refs/empty_branches.html")
        } else {
            EMPTY_SEARCH
        });
    }
    let reviews = branch_reviews(app, repo, &list).await?;
    for group in list.groups {
        if group.branches.is_empty() {
            continue;
        }
        let mut rows = String::new();
        for branch in group.branches {
            rows.push_str(&branch_row(
                root,
                repo,
                project_id,
                default,
                can_delete_branches,
                reviews.get(&branch.name),
                branch,
            )?);
        }
        if state == "overview" {
            let footer = if group.total > 5 {
                format!(
                    r#"<div class="gl-rounded-b-lg gl-px-3 gl-pt-3 gl-pb-2" data-testid="crud-footer"><a href="{path}/-/branches/{id}" id="state-{id}" data-state="{id}">Show more {id} branches</a></div>"#,
                    id = group.state
                )
            } else {
                String::new()
            };
            write!(
                body,
                include_str!("../../../../web/refs/branch_panel.html"),
                title = if group.state == "active" {
                    "Active branches"
                } else {
                    "Stale branches"
                },
                state = group.state,
                rows = rows,
                footer = footer
            )
            .unwrap();
        } else {
            write!(body, r#"<ul class="content-list all-branches">{rows}</ul>"#).unwrap();
        }
    }
    let sort = query.sort.as_deref().unwrap_or(sorted_by);
    let search = query.search.as_deref().unwrap_or_default();
    body.push_str(&pagination(
        &base,
        &[("state", state), ("sort", sort), ("search", search)],
        list.page,
        list.pages,
    ));
    if repo.permission >= Permission::Write {
        body.push_str(r#"<div class="js-delete-branch-modal"></div>"#);
    }
    Ok(body)
}

fn branch_row(
    root: &Url,
    repo: &Repo,
    project_id: i64,
    default: &str,
    can_delete_branches: bool,
    review: Option<&(i64, String)>,
    branch: Branch,
) -> WebResult<String> {
    let badge_link = review.map(|(iid, title)| format!(
        r#"<div class="issuable-reference gl-flex gl-justify-end gl-overflow-hidden">
<a class="gl-badge badge badge-pill badge-success gl-truncate" href="{}/-/merge_requests/{iid}" title="Open - {}"><svg class="s16 gl-icon gl-badge-icon" data-testid="merge-request-icon" aria-hidden="true"><use href="{}#merge-request"></use></svg><span class="gl-badge-content"><div class="gl-truncate">!{iid}</div></span></a></div>"#,
        escape(root.path()), escape(title), stock_shell::SPRITE_ICONS
    )).unwrap_or_default();
    let name = escape(&branch.name);
    let tree = Url::parse(&branch.web_url).map_err(internal)?;
    let link = query_path(&tree, &[("ref_type", "heads")]);
    let protected = badge(branch.protected, "protected");
    let default_badge = badge(branch.default, "default");
    let commit = commit_summary(
        root,
        &branch.commit,
        "Can’t find HEAD commit for this branch",
    );
    let download = download(root, project_id, &branch.name, "heads");
    let actions = if branch.default {
        String::new()
    } else {
        let delete = with_path(root, &["-", "branches", &branch.name])?;
        let comparison = query_path(
            &with_path(root, &["-", "compare"])?,
            &[("from", default), ("to", &branch.name)],
        );
        let can_delete =
            can_delete_branches && (!branch.protected || repo.permission >= Permission::Maintain);
        format!(
            r#"<div class="js-branch-more-actions"
 data-branch-name="{name}" data-default-branch-name="{default}" data-can-delete-branch="{can_delete}"
 data-is-protected-branch="{protected}" data-merged="{merged}"
 data-compare-path="{comparison}" data-delete-path="{delete}"></div>"#,
            default = escape(default),
            protected = branch.protected,
            merged = branch.merged,
            delete = escape(delete.path()),
        )
    };
    Ok(format!(
        r#"<li class="branch-item !gl-flex !gl-items-center js-branch-item !gl-pr-3"
 data-name="{name}" data-qa-name="{name}" data-testid="branch-container">
<div class="branch-info !gl-overflow-visible"><div class="gl-flex gl-items-center">
<a class="gl-link item-title str-truncated-100 ref-name" href="{link}" data-testid="branch-link">{name}</a>
{copy}{default_badge}{protected}</div><div class="gl-truncate -gl-my-2 -gl-ml-2">{commit}</div></div>
{graph}<div class="pipeline-status gl-hidden @md/panel:gl-block"></div>
<div class="right-block gl-flex gl-items-center @md/panel:gl-justify-end">
<div class="gl-mr-3">{badge_link}</div>{download}<div class="gl-w-7">{actions}</div></div></li>"#,
        graph = if branch.default {
            ""
        } else {
            r#"<div class="js-branch-divergence-graph"></div>"#
        },
        copy = clipboard(&name, "Copy branch name")
    ))
}

#[derive(Default, Deserialize)]
struct TagQuery {
    sort: Option<String>,
    search: Option<String>,
    page: Option<u32>,
}

async fn tags(
    app: &App,
    root: &Url,
    repo: &Repo,
    project_id: i64,
    query: TagQuery,
) -> WebResult<String> {
    use std::fmt::Write as _;
    let base = with_path(root, &["-", "tags"])?;
    let sort = query.sort.as_deref().unwrap_or("updated_desc");
    let (field, descending) = sort.rsplit_once('_').unwrap_or(("updated", "desc"));
    let field = match field {
        "name" => "refname",
        "version" => "version:refname",
        _ => "creatordate",
    };
    let field = if descending == "asc" {
        field.to_owned()
    } else {
        format!("-{field}")
    };
    let references = references(repo, "refs/tags/", &field, query.search.as_deref()).await?;
    let total = references.len();
    let page = query.page.unwrap_or(1).max(1);
    let search = query.search.as_deref().unwrap_or_default();
    let empty = total == 0 && search.is_empty();
    let mut action = String::new();
    if repo.permission >= Permission::Write {
        let style = if empty { " !gl-ml-0" } else { "" };
        write!(action, r#"<a class="gl-button btn btn-md btn-confirm{style}" href="{}/-/tags/new" data-testid="new-tag-button"><span class="gl-button-text">New tag</span></a>"#,
            escape(root.path())
        ).unwrap();
        if empty {
            action = format!(
                r#"<div class="gl-flex gl-flex-wrap gl-mt-5 gl-gap-3 gl-justify-center">{action}</div>"#
            );
        }
    }
    if empty {
        return Ok(format!(
            include_str!("../../../../web/refs/empty_tags.html"),
            action = action
        ));
    }
    let tags = tag_values(
        app,
        repo,
        references
            .into_iter()
            .skip((page as usize - 1).saturating_mul(20))
            .take(20)
            .collect(),
    )
    .await?;
    let filter = query_path(&base, &[("sort", sort), ("search", search)]);
    let mut body = String::new();
    if tags.is_empty() {
        body.push_str(EMPTY_SEARCH);
    } else {
        body.push_str(r#"<ul class="flex-list content-list">"#);
        for tag in tags {
            write!(&mut body, "{}", tag_row(root, repo, project_id, tag)?).unwrap();
        }
        body.push_str("</ul>");
    }
    body.push_str(&pagination(
        &base,
        &[("sort", sort), ("search", search)],
        page,
        total.div_ceil(20),
    ));
    if repo.permission >= Permission::Write {
        body.push_str(r#"<div class="js-delete-tag-modal"></div>"#);
    }
    Ok(format!(
        include_str!("../../../../web/refs/tags.html"),
        action = action,
        filter = filter,
        content = body
    ))
}

fn tag_row(root: &Url, repo: &Repo, project_id: i64, tag: Tag) -> WebResult<String> {
    let name = escape(&tag.name);
    let target = with_path(root, &["-", "tags", &tag.name])?;
    let target = escape(target.path());
    let commit = tag.commit.as_ref().map_or_else(
        || "<p>Can’t find HEAD commit for this tag</p>".to_owned(),
        |commit| commit_summary(root, commit, "Can’t find HEAD commit for this tag"),
    );
    let message = tag_message(&tag).map_or_else(String::new, |message| {
        format!(
            r#"<pre class="wrap gl-mt-3 gl-max-w-80">{}</pre>"#,
            escape(message)
        )
    });
    let release = tag
        .release
        .as_ref()
        .map(|_| with_path(root, &["-", "releases", &tag.name]))
        .transpose()?
        .map_or_else(String::new, |url| {
            format!(
                r#"<a class="gl-link" href="{}">Release</a>"#,
                escape(url.path())
            )
        });
    let delete = delete_tag_button(repo, &tag, &target);
    Ok(format!(
        r#"<li class="gl-justify-between @md/panel:!gl-flex !gl-items-start !gl-px-5" data-testid="tag-row">
<div class="gl-flex-auto"><h2 class="gl-inline gl-m-0 gl-font-bold gl-text-size-h2">
<svg class="gl-icon s16 gl-fill-icon-subtle" aria-hidden="true"><use href="{icons}#tag"></use></svg>
<a href="{target}">{name}</a>
{copy}</h2>{protected}<div class="gl-truncate">{commit}</div>{release}{message}</div>
<div class="gl-flex gl-items-center gl-mt-2 gl-gap-3">{download}{delete}</div></li>"#,
        icons = stock_shell::SPRITE_ICONS,
        copy = clipboard(&name, "Copy tag name"),
        protected = badge(tag.protected, "protected"),
        download = download(root, project_id, &tag.name, "tags"),
    ))
}

fn tag_message(tag: &Tag) -> Option<&str> {
    tag.message.as_deref().map(|message| {
        let (body, _) = message.split_once("\n-----BEGIN ").unwrap_or((message, ""));
        body
    })
}

fn delete_tag_button(repo: &Repo, tag: &Tag, target: &str) -> String {
    if repo.permission >= Permission::Write
        && (!tag.protected || repo.permission >= Permission::Maintain)
    {
        format!(
            r#"<button type="button" class="btn btn-default btn-md gl-button btn-icon js-delete-tag-button" aria-label="Delete tag"
 title="{title}" data-toggle="tooltip" data-container="body" data-path="{target}" data-tag-name="{}" data-is-protected="{}">
<svg class="gl-button-icon gl-icon s16" aria-hidden="true"><use href="{icons}#remove"></use></svg></button>"#,
            escape(&tag.name),
            tag.protected,
            title = if tag.protected {
                "Delete protected tag"
            } else {
                "Delete tag"
            },
            icons = stock_shell::SPRITE_ICONS,
        )
    } else {
        String::new()
    }
}

fn tag_detail(root: &Url, repo: &Repo, project_id: i64, tag: &Tag) -> WebResult<String> {
    let target = with_path(root, &["-", "tags", &tag.name])?;
    let tree = with_path(root, &["-", "tree", &tag.name])?;
    let commits = with_path(root, &["-", "commits", &tag.name])?;
    let delete = delete_tag_button(repo, tag, &escape(target.path()));
    let modal = if delete.is_empty() {
        ""
    } else {
        r#"<div class="js-delete-tag-modal"></div>"#
    };
    let commit = tag.commit.as_ref().map_or_else(
        || "Can’t find HEAD commit for this tag".to_owned(),
        |commit| commit_summary(root, commit, "Can’t find HEAD commit for this tag"),
    );
    let message = tag_message(tag).map_or_else(String::new, |message| {
        format!(
            r#"<pre class="wrap" data-testid="tag-message-content">{}</pre>"#,
            escape(message)
        )
    });
    let release = if tag.release.is_some() {
        let url = with_path(root, &["-", "releases", &tag.name])?;
        format!(
            r#"<span>Release: <a href="{}" data-testid="release-link">{}</a></span>"#,
            escape(url.path()),
            escape(&tag.name)
        )
    } else {
        String::new()
    };
    let release_action = if repo.permission >= Permission::Write {
        let (href, label) = if tag.release.is_some() {
            let href = with_path(root, &["-", "releases", &tag.name, "edit"])?;
            (escape(href.path()), "Edit release")
        } else {
            let href = with_path(root, &["-", "releases", "new"])?;
            (
                query_path(&href, &[("tag_name", &tag.name)]),
                "Create release",
            )
        };
        format!(r#"<a href="{href}" class="btn gl-button">{label}</a>"#)
    } else {
        String::new()
    };
    Ok(format!(
        r#"<div class="top-area multi-line gl-border-b-0"><div class="nav-text"><div class="title">
<span class="item-title ref-name" data-testid="tag-name-content"><svg class="gl-icon s16" aria-hidden="true"><use href="/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg#tag"></use></svg> {name}</span>{protected}</div>{commit}{release}</div>
<div class="nav-controls gl-flex-wrap gl-items-center !gl-flex">
{release_action}<a href="{tree}" class="btn gl-button btn-icon" title="Browse files" aria-label="Browse files"><svg class="gl-icon s16" aria-hidden="true"><use href="/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg#folder-open"></use></svg></a>
<a href="{commits}" class="btn gl-button btn-icon" title="Browse commits" aria-label="Browse commits"><svg class="gl-icon s16" aria-hidden="true"><use href="/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg#history"></use></svg></a>
{download}{delete}</div></div>{message}{modal}"#,
        name = escape(&tag.name),
        tree = query_path(&tree, &[("ref_type", "tags")]),
        commits = query_path(&commits, &[("ref_type", "tags")]),
        protected = badge(tag.protected, "protected"),
        download = download(root, project_id, &tag.name, "tags"),
    ))
}

fn with_path(root: &Url, parts: &[&str]) -> WebResult<Url> {
    let mut url = root.clone();
    url.path_segments_mut()
        .map_err(|_| internal("invalid project URL"))?
        .extend(parts.iter().copied());
    Ok(url)
}

fn query_path(base: &Url, pairs: &[(&str, &str)]) -> String {
    let mut url = base.clone();
    url.query_pairs_mut()
        .extend_pairs(pairs.iter().copied().filter(|(_, value)| !value.is_empty()));
    escape(&url[url::Position::BeforePath..])
}

fn pagination(base: &Url, pairs: &[(&str, &str)], page: u32, pages: usize) -> String {
    crate::web::pagination::render(page, pages as u32, |number| {
        let mut url = base.clone();
        url.query_pairs_mut()
            .extend_pairs(pairs.iter().copied().filter(|(_, value)| !value.is_empty()))
            .append_pair("page", &number.to_string());
        url[url::Position::BeforePath..].to_owned()
    })
}

fn commit_summary(root: &Url, commit: &Value, missing: &str) -> String {
    let Some(sha) = commit["id"].as_str() else {
        return escape(missing);
    };
    let href = escape(&format!("{}/-/commit/{sha}", root.path()));
    let title = escape(commit["title"].as_str().unwrap_or_default());
    let short = escape(commit["short_id"].as_str().unwrap_or_default());
    let date = escape(commit["committed_date"].as_str().unwrap_or_default());
    let project_path = escape(root.path().trim_start_matches('/'));
    format!(
        r#"<div class="branch-commit gl-text-sm gl-text-subtle gl-truncate gl-p-2">
<a class="commit-sha gl-font-monospace" href="{href}" data-reference-type="commit" data-commit="{sha}" data-project-path="{project_path}">{short}</a> ·
<a class="commit-row-message !gl-text-subtle" href="{href}">{title}</a> ·
<time class="js-timeago" tabindex="0" datetime="{date}" title="{date}" aria-label="{date}" data-toggle="tooltip" data-placement="top" data-container="body">{date}</time></div>"#
    )
}

fn badge(show: bool, label: &str) -> String {
    if show {
        let variant = if label == "default" {
            "info"
        } else {
            "neutral"
        };
        format!(
            r#"<span class="gl-badge badge badge-pill badge-{variant} gl-ml-2"><span class="gl-badge-content">{label}</span></span>"#
        )
    } else {
        String::new()
    }
}

fn clipboard(name: &str, label: &str) -> String {
    format!(
        r#"<button type="button" class="gl-button btn btn-icon btn-sm btn-default btn-default-tertiary" aria-live="polite" data-toggle="tooltip" data-placement="bottom" data-container="body" data-clipboard-text="{name}"
 aria-label="{label}" title="{label}"><svg class="gl-icon s16" data-testid="copy-to-clipboard-icon"
 aria-hidden="true"><use href="/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg#copy-to-clipboard"></use></svg></button>"#
    )
}

fn download(root: &Url, project_id: i64, name: &str, kind: &str) -> String {
    format!(
        r#"<div class="js-source-code-dropdown" data-download-links="{}" data-download-artifacts="[]" data-css-class=""></div>"#,
        stock_shell::download_links(root, project_id, name, Some(kind))
    )
}

#[derive(Deserialize)]
pub(super) struct DeleteRef {
    #[serde(rename = "_method")]
    method: String,
}

pub(super) async fn delete_merged(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    Form(form): Form<DeleteRef>,
) -> WebResult<Redirect> {
    if form.method != "delete" || !crate::sessions::same_origin(&app, &headers) {
        return Err(missing());
    }
    let id = format!("{owner}/{project}");
    let list = stock_shell::with_path(&app.origin, id.split('/').chain(["-", "branches"]))?;
    let _ = write::delete_merged(State(app), headers, Path(id)).await?;
    Ok(Redirect::to(list.path()))
}

pub(super) async fn delete(
    State(app): State<App>,
    headers: HeaderMap,
    Extension(kind): Extension<Kind>,
    Path((owner, project, name)): Path<(String, String, String)>,
    Form(form): Form<DeleteRef>,
) -> WebResult<Response> {
    if form.method != "delete" {
        return Err(missing());
    }
    let id = format!("{owner}/{project}");
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    let root = repo
        .project_url
        .as_ref()
        .ok_or_else(|| internal("missing project URL"))?;
    let tab = match kind {
        Kind::Branches => "branches",
        Kind::Tags => "tags",
    };
    let base = with_path(root, &["-", tab])?;
    let list = headers
        .get(header::REFERER)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| Url::parse(value).ok())
        .filter(|url| {
            url.origin() == base.origin()
                && (url.path() == base.path()
                    || (matches!(kind, Kind::Branches)
                        && url.path().strip_prefix(base.path()).is_some_and(|tail| {
                            matches!(tail, "/all" | "/active" | "/stale" | "/overview")
                        })))
        })
        .unwrap_or(base);
    drop(repo);
    match kind {
        Kind::Branches => write::delete_branch(State(app), headers, Path((id, name))).await,
        Kind::Tags => write::delete_tag(State(app), headers, Path((id, name))).await,
    }
    .map_err(|error| {
        if error.0 == StatusCode::FORBIDDEN {
            missing()
        } else {
            error
        }
    })?;
    Ok(Redirect::to(&list[url::Position::BeforePath..url::Position::AfterQuery]).into_response())
}

pub(super) async fn compare(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
) -> WebResult<Response> {
    let path = format!("{owner}/{project}");
    let (_, repo) = match readable_repository(&app, &headers, &path).await {
        Ok(repository) => repository,
        Err(error) => {
            return crate::web::repository_route_login(&app, &headers, &method, &uri, &path, error)
                .await;
        }
    };
    let mut target = repo
        .project_url
        .ok_or_else(|| internal("missing project URL"))?;
    let query = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        .filter(|(key, _)| matches!(key.as_ref(), "from" | "to" | "from_project_id" | "straight"));
    target
        .query_pairs_mut()
        .append_pair("view", "compare")
        .extend_pairs(query);
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Redirect::to(&target[url::Position::BeforePath..]),
    )
        .into_response())
}
