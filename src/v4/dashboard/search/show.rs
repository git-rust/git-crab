//! GitLab FOSS search/show, search/_results and search/results/*.
use super::query::Matches;
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{profiles::projects::Project, viewer, web_repository::stock_shell::SPRITE_ICONS},
    web::{Content, escape},
};
use axum::{
    Json,
    extract::{Query, State},
    http::HeaderMap,
    response::{IntoResponse, Response},
};
use chrono::{DateTime, Utc};
use indexmap::IndexMap;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, Row, postgres::PgRow};
use std::fmt::Write as _;
use uuid::Uuid;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Scope {
    Projects,
    Groups,
    WorkItems,
    MergeRequests,
    Milestones,
    Users,
}

const SCOPES: &[(Scope, &str, &str)] = &[
    (Scope::Projects, "projects", "Projects"),
    (Scope::Groups, "groups", "Groups"),
    (Scope::WorkItems, "work_items", "Work items"),
    (Scope::MergeRequests, "merge_requests", "Merge requests"),
    (Scope::Milestones, "milestones", "Milestones"),
    (Scope::Users, "users", "Users"),
];

#[derive(Deserialize)]
pub(in crate::v4::dashboard) struct Params {
    search: Option<String>,
    scope: Option<String>,
    page: Option<u32>,
    pub(super) project_id: Option<i64>,
    pub(super) group_id: Option<i64>,
    pub(super) state: Option<String>,
    pub(super) source_branch: Option<String>,
    pub(super) target_branch: Option<String>,
    #[serde(rename = "not[source_branch]")]
    pub(super) not_source_branch: Option<String>,
    #[serde(rename = "not[target_branch]")]
    pub(super) not_target_branch: Option<String>,
    pub(super) confidential: Option<String>,
    pub(super) include_archived: Option<bool>,
}

impl Params {
    pub(super) fn term(&self) -> &str {
        self.search.as_deref().unwrap_or_default().trim()
    }
    pub(super) fn page(&self) -> u32 {
        self.page.unwrap_or(1).max(1)
    }

    fn scopes(&self, guest: bool) -> impl Iterator<Item = (Scope, &'static str, &'static str)> {
        SCOPES.iter().copied().filter(move |(scope, _, _)| {
            !(guest && *scope == Scope::Users
                || self.project_id.is_some() && matches!(scope, Scope::Projects | Scope::Groups))
        })
    }

    fn selected(&self, guest: bool) -> WebResult<(Scope, &'static str, &'static str)> {
        let key = match self.scope.as_deref() {
            Some("issues") => "work_items",
            Some(value) if !value.is_empty() => value,
            _ if self.project_id.is_some() => "work_items",
            _ => "projects",
        };
        self.scopes(guest)
            .find(|(_, id, _)| *id == key)
            .ok_or_else(missing)
    }

    fn link(&self, key: &str, count: bool, page: u32) -> String {
        let endpoint = if count { "/search/count" } else { "/search" };
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        query
            .append_pair("scope", key)
            .append_pair("search", self.term());
        if let Some(id) = self.project_id {
            query.append_pair("project_id", &id.to_string());
        }
        if let Some(id) = self.group_id {
            query.append_pair("group_id", &id.to_string());
        }
        if self.include_archived == Some(true) {
            query.append_pair("include_archived", "true");
        }
        if self.scope.as_deref() == Some(key) {
            if key == "merge_requests" {
                for (field, branch) in [
                    ("source_branch", &self.source_branch),
                    ("target_branch", &self.target_branch),
                    ("not[source_branch]", &self.not_source_branch),
                    ("not[target_branch]", &self.not_target_branch),
                ] {
                    if let Some(branch) = branch {
                        query.append_pair(field, branch);
                    }
                }
            }
            if let Some(state) = &self.state {
                query.append_pair("state", state);
            }
            if let Some(confidential) = &self.confidential {
                query.append_pair("confidential", confidential);
            }
        }
        if page > 1 {
            query.append_pair("page", &page.to_string());
        }
        format!("{endpoint}?{}", query.finish())
    }

    fn navigation(&self, scope: Scope, guest: bool, total: i64) -> String {
        // CE renders Object.values(navigation) in insertion order.
        let mut navigation = IndexMap::new();
        for (item, key, label) in self.scopes(guest) {
            let active = scope == item;
            let mut entry = json!({"label":label,"scope":key,"link":self.link(key,false,1),"active":active,
                "data":(key=="projects").then(||json!({"testid":"projects-tab"}))});
            if active {
                entry["count"] = json!(total.to_string());
            } else {
                entry["count_link"] = json!(self.link(key, true, 1));
            }
            navigation.insert(key, entry);
        }
        serde_json::to_string(&navigation).expect("search links are JSON values")
    }

    fn results(
        &self,
        scope: Scope,
        key: &str,
        label: &str,
        matches: &Matches,
    ) -> WebResult<(String, String)> {
        let term = escape(self.term());
        let label = label.to_lowercase();
        if matches.rows.is_empty() {
            return Ok((
                String::new(),
                format!(
                    include_str!("../../../../web/search/empty.html"),
                    scope = label,
                    term = term
                ),
            ));
        }
        let page = self.page();
        let start = (i64::from(page) - 1) * 20 + 1;
        let end = start + matches.rows.len() as i64 - 1;
        let total = matches.total;
        let status = format!(
            "<div><span>Showing <strong>{start}–{end}</strong> of <strong>{total}</strong> {label} for <code>{term}</code></span></div>"
        );
        let (prefix, suffix) = match scope {
            Scope::Projects => (
                r#"<div class="term"><div class="js-projects-list-holder" data-testid="projects-list"><ul class="projects-list gl-text-subtle gl-w-full gl-my-2">"#,
                "</ul></div></div>",
            ),
            Scope::Groups => (
                r#"<div class="term"><ul class="content-list">"#,
                "</ul></div>",
            ),
            Scope::Users => (
                r#"<table class="table b-table gl-table b-table-stacked-md" role="table"><thead><tr><th>User</th><th class="!gl-text-right">Activity</th></tr></thead><tbody>"#,
                "</tbody></table>",
            ),
            _ => ("", ""),
        };
        let mut html = format!(
            r#"<div class="section"><div class="search-results js-search-results">{prefix}"#
        );
        for row in &matches.rows {
            html.push_str(&matches.render(scope, row)?);
        }
        html.push_str(suffix);
        html.push_str("</div>");
        if page > 1 || end < total {
            html.push_str(r#"<nav class="gl-pagination"><ul class="pagination">"#);
            for (show, number, name) in [
                (page > 1, page - 1, "Prev"),
                (end < total, page.saturating_add(1), "Next"),
            ] {
                if show {
                    write!(
                        html,
                        r#"<li class="page-item"><a class="page-link" href="{}">{name}</a></li>"#,
                        escape(&self.link(key, false, number))
                    )
                    .unwrap();
                }
            }
            html.push_str("</ul></nav>");
        }
        html.push_str("</div>");
        Ok((status, html))
    }
}

impl Matches {
    fn render(&self, scope: Scope, row: &PgRow) -> WebResult<String> {
        let text = |field: &str| escape(row.get::<&str, _>(field));
        let number = |field: &str| row.get::<i64, _>(field);
        let date = |field: &str| row.get::<DateTime<Utc>, _>(field);
        let when = |field: &str| {
            let dt = date(field);
            format!(
                r#"<time class="js-timeago" datetime="{}">{}</time>"#,
                dt.to_rfc3339(),
                dt.format("%b %-d, %Y")
            )
        };
        Ok(match scope {
            Scope::Projects => Project::from_row(row)
                .map_err(internal)?
                .partial(false, true),
            Scope::Groups => format!(
                include_str!("../../../../web/search/group.html"),
                color = number("id").rem_euclid(7) + 1,
                initial = escape(
                    &row.get::<&str, _>("name")
                        .chars()
                        .take(1)
                        .collect::<String>()
                        .to_uppercase()
                ),
                name = text("name"),
                path = text("path"),
                description = text("description"),
                projects = number("projects"),
                members = number("members"),
                icons = SPRITE_ICONS
            ),
            Scope::Users => format!(
                include_str!("../../../../web/search/user.html"),
                id = number("id"),
                username = text("username"),
                name = text("name"),
                created = date("created_at").format("%B %-d, %Y")
            ),
            Scope::Milestones => format!(
                include_str!("../../../../web/search/milestone.html"),
                path = text("path"),
                iid = number("iid"),
                title = text("title"),
                owner = text("owner"),
                description = text("description")
            ),
            Scope::WorkItems | Scope::MergeRequests => {
                let path = text("path");
                let iid = number("iid");
                let (route, marker, state) = if scope == Scope::WorkItems {
                    (
                        "work_items",
                        "#",
                        if row.get::<bool, _>("is_closed") {
                            "closed"
                        } else {
                            "opened"
                        },
                    )
                } else {
                    (
                        "merge_requests",
                        "!",
                        self.states
                            .get(&row.get::<Uuid, _>("id"))
                            .copied()
                            .unwrap_or("opened"),
                    )
                };
                let (state, variant) = match state {
                    "merged" => ("Merged", "info"),
                    "closed" => ("Closed", "danger"),
                    _ => ("Open", "success"),
                };
                let private = if row.get::<bool, _>("confidential") {
                    format!(
                        r#"<svg class="s16 gl-fill-icon-subtle gl-ml-2" aria-label="Confidential"><use href="{SPRITE_ICONS}#eye-slash"></use></svg>"#
                    )
                } else {
                    String::new()
                };
                format!(
                    include_str!("../../../../web/search/issuable.html"),
                    href = format_args!("/{path}/-/{route}/{iid}"),
                    reference = format_args!("{path}{marker}{iid}"),
                    state = state,
                    variant = variant,
                    private = private,
                    title = text("title"),
                    description = text("description"),
                    author = text("author"),
                    created = when("created_at"),
                    updated = when("updated_at")
                )
            }
        })
    }
}

pub(in crate::v4::dashboard) async fn results(
    State(app): State<App>,
    headers: HeaderMap,
    Query(params): Query<Params>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let guest = actor.is_empty();
    let (scope, key, label) = params.selected(guest)?;
    let (group, project) = params.context(&app, &actor).await?;
    let level = if !project.is_null() {
        "project"
    } else if !group.is_null() {
        "group"
    } else {
        "global"
    };
    let matches = params.find(&app, &headers, &actor, scope, false).await?;
    let navigation = params.navigation(scope, guest, matches.total);
    let (status, results) = params.results(scope, key, label, &matches)?;
    let body = format!(
        include_str!("../../../../web/search/show.html"),
        group = escape(&group.to_string()),
        project = escape(&project.to_string()),
        level = level,
        navigation = escape(&navigation),
        status = status,
        results = results,
        hidden = if status.is_empty() {
            " @lg/panel:gl-hidden"
        } else {
            ""
        }
    );
    let mut assets = r#"<link rel="stylesheet" href="/assets/page_bundles/search-a2867fce95655ca0e03ab25ee54cd353a3c577bd9a8a811ac65cceb841742bde.css">"#.to_owned();
    if scope == Scope::Projects {
        assets.push_str(include_str!("../../../../web/profile/projects_styles.html"));
    }
    Ok(axum::Extension(Content {
        title: "Search".to_string(),
        body,
        guest,
        lang: crate::sessions::page_locale(&headers),
        assets,
    })
    .into_response())
}

pub(in crate::v4::dashboard) async fn count(
    State(app): State<App>,
    headers: HeaderMap,
    Query(params): Query<Params>,
) -> WebResult<Json<Value>> {
    let actor = viewer(&app, &headers).await?;
    let (scope, _, _) = params.selected(actor.is_empty())?;
    params.context(&app, &actor).await?;
    let total = params
        .find(&app, &headers, &actor, scope, true)
        .await?
        .total;
    Ok(Json(json!({"count":total.to_string()})))
}
