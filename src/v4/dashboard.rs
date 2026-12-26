pub(super) mod activity;
mod groups;
pub(super) use groups::legacy_group;
mod home_reviews;
pub(super) mod recent;
mod search;
use crate::{
    App,
    access::{WebError, WebResult, identify_v4, internal},
    web,
};
use axum::{
    Json, Router,
    extract::{Query, State},
    http::{HeaderMap, StatusCode, header},
    response::IntoResponse,
    routing::get,
};
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
pub(super) enum Visibility {
    #[serde(rename = "0")]
    Private,
    #[serde(rename = "10")]
    Internal,
    #[serde(rename = "20")]
    Public,
}

impl Visibility {
    pub(super) fn name(self) -> String {
        match self {
            Self::Private => "private",
            Self::Internal => "internal",
            Self::Public => "public",
        }
        .into()
    }
}

const PAGES: &[&str] = &[
    "/dashboard",
    "/dashboard/home",
    "/dashboard/projects",
    "/dashboard/projects/contributed",
    "/dashboard/projects/starred",
    "/dashboard/projects/personal",
    "/dashboard/projects/member",
    "/dashboard/projects/inactive",
    "/dashboard/merge_requests",
    "/dashboard/merge_requests/",
    "/dashboard/merge_requests/merged",
    "/dashboard/merge_requests/search",
    "/dashboard/work_items",
    "/dashboard/issues",
    "/dashboard/todos",
    "/dashboard/milestones",
    "/dashboard/groups",
    "/dashboard/groups/member",
    "/dashboard/groups/inactive",
    "/groups/new",
    "/explore/groups",
    "/explore/groups/active",
    "/explore/groups/inactive",
    "/dashboard/activity",
    "/projects/new",
    "/explore",
    "/explore/projects",
    "/explore/projects/active",
    "/explore/projects/inactive",
];

pub fn is_page(path: &str) -> bool {
    PAGES.contains(&path)
        || path.starts_with("/groups/")
        || path.starts_with("/explore/projects/topics/")
        || super::profiles::is_page(path)
}

pub fn routes() -> Router<App> {
    let mut app = Router::new()
        .route(
            "/projects",
            axum::routing::post(super::project_creation::create_from_form),
        )
        .route(
            "/groups",
            axum::routing::post(super::groups::create_from_form),
        )
        .route("/dashboard/labels.json", get(search::labels))
        .route("/dashboard/milestones.json", get(search::milestones))
        .route("/-/autocomplete/users", get(super::profiles::list))
        .route("/-/autocomplete/award_emojis", get(search::reactions))
        .route(
            "/-/autocomplete/merge_request_source_branches.json",
            get(search::source_branches),
        )
        .route(
            "/-/autocomplete/merge_request_target_branches.json",
            get(search::target_branches),
        )
        .route("/search", get(search::results))
        .route("/search/count", get(search::count))
        .route("/search/autocomplete", get(search::autocomplete))
        .route(
            "/{owner}/{project}/-/files/{*reference}",
            get(search::files),
        )
        .route(
            "/-/emojis/4/emojis.json",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "application/json")],
                    super::user_status::EMOJIS,
                )
            }),
        )
        .route("/api/dashboard/activity", get(activity::list))
        .route("/{owner}/{project}/-/activity", get(activity::project_feed))
        .merge(super::profiles::routes())
        .route("/dashboard/groups.json", get(groups::browser_list))
        .route(
            "/explore/projects/topics/{topic}",
            get(super::topics::web::page),
        )
        .route("/explore/groups.json", get(groups::browser_list))
        .route("/api/dashboard/groups", get(groups::list))
        .route("/{group}", get(groups::namespace))
        .route(
            "/groups/{*path}",
            get(groups::page)
                .post(super::planning_pages::group_write)
                .put(super::planning_pages::group_write)
                .delete(super::planning_pages::group_write),
        )
        .route(
            "/api/dashboard/home-merge-requests",
            get(home_reviews::list),
        )
        .route(
            "/api/dashboard/recent",
            get(recent::list).post(recent::record),
        )
        .route("/api/dashboard/projects", get(projects));
    for path in PAGES {
        app = if path.starts_with("/explore") {
            app.route(path, get(explore_page))
        } else {
            app.route(path, get(dashboard_page))
        };
    }
    app
}

async fn explore_page(
    axum::extract::OriginalUri(path): axum::extract::OriginalUri,
    State(app): State<App>,
    headers: HeaderMap,
) -> WebResult<axum::response::Response> {
    super::viewer(&app, &headers).await?;
    if path.path() == "/explore" {
        return Ok(axum::response::Redirect::temporary("/explore/projects").into_response());
    }
    Ok(web::dashboard(&headers))
}

async fn dashboard_page(
    State(app): State<App>,
    axum::extract::OriginalUri(uri): axum::extract::OriginalUri,
    headers: HeaderMap,
) -> WebResult<axum::response::Response> {
    if !headers.contains_key(header::AUTHORIZATION) && !headers.contains_key("private-token") {
        return Ok((
            StatusCode::FOUND,
            [
                (header::LOCATION, "/users/sign_in"),
                (header::CACHE_CONTROL, "no-store"),
            ],
        )
            .into_response());
    }
    if uri.path() == "/dashboard/activity"
        && headers
            .get("x-requested-with")
            .is_some_and(|v| v == "XMLHttpRequest")
    {
        return activity::feed(
            &app,
            &headers,
            axum::extract::Query::try_from_uri(&uri)
                .map_err(|_| super::bad_request("Invalid activity query"))?
                .0,
        )
        .await
        .map(IntoResponse::into_response);
    }
    if uri.path() == "/dashboard/issues" {
        let path = uri
            .query()
            .map(|q| format!("/dashboard/work_items?{q}"))
            .unwrap_or_else(|| "/dashboard/work_items".into());
        return Ok(axum::response::Redirect::temporary(&path).into_response());
    }
    web::home(State(app), headers).await
}

#[derive(Deserialize)]
struct List {
    tab: Option<String>,
    name: Option<String>,
    sort: Option<String>,
    page: Option<u32>,
    visibility_level: Option<String>,
    min_access_level: Option<i32>,
    namespace_path: Option<String>,
}

async fn projects(
    State(app): State<App>,
    headers: HeaderMap,
    Query(q): Query<List>,
) -> WebResult<Json<Value>> {
    let invalid = |msg| WebError(StatusCode::BAD_REQUEST, msg);
    let tab = q.tab.as_deref().unwrap_or("contributed");
    if !matches!(
        tab,
        "starred"
            | "personal"
            | "contributed"
            | "member"
            | "inactive"
            | "explore-active"
            | "explore-inactive"
    ) {
        return Err(invalid("Unknown projects tab"));
    }
    let explore = tab.starts_with("explore-");
    let actor = if explore {
        super::viewer(&app, &headers).await?
    } else {
        identify_v4(&app.db, &headers).await?
    };
    let (field, direction) = q
        .sort
        .as_deref()
        .unwrap_or("name_asc")
        .rsplit_once('_')
        .ok_or_else(|| invalid("Invalid sort"))?;
    let field = match field {
        "name" => "lower(name)",
        "created" => "created_at",
        "latest_activity" => "last_activity_at",
        "stars" => "star_count",
        _ => return Err(invalid("Unknown sort field")),
    };
    let direction = match direction {
        "asc" => "ASC",
        "desc" => "DESC",
        _ => return Err(invalid("Unknown sort direction")),
    };
    let page = q.page.unwrap_or(1);
    if page == 0 {
        return Err(invalid("Invalid page"));
    }
    let query = include_str!("dashboard/projects.sql")
        .replace(
            "/* CONTRIBUTIONS */",
            include_str!("dashboard/contributions.sql"),
        )
        .replace(
            "/* ORDER */",
            &format!("{field} {direction}, api_id {direction}"),
        );
    let mut response: Value = sqlx::query_scalar(&query)
        .bind(&actor)
        .bind(tab)
        .bind(q.name.unwrap_or_default())
        .bind(i64::from(page - 1) * 20)
        .bind(q.visibility_level)
        .bind(q.min_access_level)
        .bind(q.namespace_path)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    response["viewer"] = if actor.is_empty() {
        Value::Null
    } else {
        Value::String(actor.clone())
    };
    if explore {
        response["counts"] = serde_json::json!({});
        response
            .as_object_mut()
            .expect("dashboard result object")
            .remove("has_membership");
    }
    if let Some(entries) = response["items"].as_array_mut() {
        for entry in entries {
            let fields = entry
                .as_object_mut()
                .ok_or_else(|| internal("Invalid dashboard project"))?;
            let id = fields
                .remove("repo_id")
                .ok_or_else(|| internal("Missing project ID"))?;
            if fields["mr_count"].as_i64().unwrap_or_default() > 0 {
                let id = serde_json::from_value(id).map_err(internal)?;
                let repo = crate::repository::Repo::authorized(
                    &app,
                    actor.clone(),
                    id,
                    crate::access::Permission::Read,
                )?;
                let inactive: Vec<_> = super::merge_requests::states(&app.db, &repo)
                    .await?
                    .into_keys()
                    .collect();
                let open: i64 = sqlx::query_scalar(
                    "SELECT count(*) FROM reviews WHERE project_id=$1 AND id<>ALL($2)
                     AND forge_merge_requests_available($1,$3)",
                )
                .bind(id)
                .bind(inactive)
                .bind(&actor)
                .fetch_one(&app.db)
                .await
                .map_err(internal)?;
                fields.insert("mr_count".into(), open.into());
            }
        }
    }
    Ok(Json(response))
}
