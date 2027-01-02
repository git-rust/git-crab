mod approvals;
pub(crate) mod archive;
pub(crate) mod archived_reviews;
mod artifact_settings;
mod badges;
pub(crate) mod boards;
mod changelog;
pub(crate) mod ci_catalog;
mod ci_job_token_scope;
mod ci_jobs;
mod ci_lint;
pub(crate) mod ci_variables;
pub(crate) mod ci_visibility;
mod commit_comments;
mod commit_preview;
mod commit_signature;
mod commit_statuses;
mod compare;
mod context_commits;
mod contributors;
mod coordinator;
pub(crate) mod dashboard;
pub(crate) use coordinator::validate_gzip_report;
pub(crate) use coordinator::worker as ci_worker;
pub(crate) mod admin_accounts;
pub(crate) use admin_accounts::browser_token_routes;
mod deploy_keys;
mod deployments;
mod description_templates;
mod discussions;
mod environment_access;
mod environments;
mod resource_credentials;
pub(crate) mod resource_events;
pub(crate) use environments::stop_for_deleted_branch;
mod events;
mod feature_flags;
pub(crate) mod files;
pub(crate) mod forks;
mod freeze_periods;
pub(crate) mod graphql;
mod group_planning;
pub(crate) mod groups;
mod history;
pub(crate) mod housekeeping;
pub(crate) mod input;
mod instance_metadata;
pub(crate) mod integrations;
pub(crate) mod invitations;
mod issue_awards;
mod issue_discussions;
mod issue_index;
mod issue_links;
pub(crate) mod issues;
mod job_play;
mod job_variables;
mod repository_health;
pub(crate) use job_play::{
    play_stage_web, play_web as play_job_web, unschedule_web as unschedule_job_web,
};
mod json;
pub(crate) mod labels;
mod languages;
pub(crate) mod lifecycle;
pub(crate) mod members;
pub(crate) mod merge_request_access;
mod merge_requests;
pub(crate) use merge_requests::draft_event;
pub(crate) mod metadata;
pub(crate) mod milestones;
mod notes;
pub(crate) mod planning_pages;
mod project_shares;
pub(crate) use notes::webhook::review_created as enqueue_review_note;
pub(crate) mod notification_settings;
pub(crate) mod notifications;
mod packages;
pub(crate) mod pages;
pub(crate) mod portable;
pub(crate) use packages::LIMIT as GENERIC_PACKAGE_MAX_BYTES;
pub(crate) use packages::cleanup_worker as package_cleanup_worker;
pub(crate) use packages::import as import_packages;
pub(crate) use packages::web::page as package_web_page;
pub(crate) mod merge_request_pipeline;
pub(crate) mod personal;
mod pipeline_cancel;
pub(crate) mod pipeline_create;
pub(crate) mod pipeline_index;
mod pipeline_retry;
pub(crate) mod pipeline_schedules;
mod pipeline_triggers;
pub(crate) mod pipeline_variables;
pub(crate) mod pipelines;
pub(crate) mod profile_emails;
mod profiles;
pub(crate) use profile_emails::{
    CONFIRM as PROFILE_EMAIL_CONFIRMATION, browser_routes as browser_email_routes,
};
mod project_creation;
pub(crate) mod project_settings;
mod project_summary;
mod protected_branches;
mod protected_tags;
pub(crate) mod protection_settings;
mod query_token;
mod refs;
pub(crate) use refs::commits as commit_details;
pub(crate) use refs::pages::routes as reference_pages;
pub(crate) mod rebase;
pub(crate) mod registry_repositories;
pub(crate) use registry_repositories::cleanup::worker as registry_cleanup_worker;
mod releases;
mod runners;
pub(crate) mod snippets;
mod visible_issue;
pub(crate) use releases::{
    import as import_releases, recover as recover_releases, remove_for_deleted_tag,
    retire_pending as retire_release_pin, web_asset_routes as release_asset_pages,
};
pub(crate) mod review_changes;
pub(crate) mod review_versions;
mod reviewers;
pub(crate) mod secure_files;
pub(crate) use review_changes::{anonymous_web_download, web_download};
mod templates;
mod topics;
mod transfer;
pub(crate) use transfer::redirect_browser_alias;
mod tree;
pub(crate) mod uploads;
mod user_keys;
mod user_preferences;
mod user_projects;
pub(crate) mod user_status;
mod web_history;
pub(crate) mod web_repository;
pub(crate) mod webhooks;
pub(crate) mod wiki;
mod work_items;

use crate::{
    App,
    access::{Permission, WebError, WebResult, identify_v4, internal, missing},
    repository::Repo,
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, Uri, header},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use url::Url;
use uuid::Uuid;

// CE's diff view sends this counter whenever a signed-in user changes
// preferences. Acknowledge it without storing or forwarding telemetry.
async fn ignore_usage_event(State(app): State<App>, headers: HeaderMap) -> WebResult<StatusCode> {
    identify_v4(&app.db, &headers).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub fn routes(app: App) -> Router<App> {
    Router::new()
        .route(
            "/usage_data/increment_unique_users",
            axum::routing::post(ignore_usage_event),
        )
        .route("/projects/{id}/events", get(events::list))
        .merge(templates::routes())
        .merge(topics::routes())
        .merge(profile_emails::api_routes())
        .merge(notification_settings::routes())
        .merge(notifications::routes())
        .merge(groups::routes())
        .merge(group_planning::routes())
        .merge(labels::subscriptions::routes())
        .merge(graphql::time_tracking::rest::routes())
        .merge(invitations::routes())
        .merge(project_shares::routes())
        .merge(packages::routes())
        .merge(portable::routes())
        .merge(ci_job_token_scope::routes())
        .merge(runners::routes())
        .merge(coordinator::routes())
        .merge(environments::routes())
        .merge(freeze_periods::routes())
        .merge(feature_flags::routes())
        .merge(deploy_keys::routes())
        .merge(resource_credentials::routes())
        .merge(crate::oauth::applications::routes())
        .merge(deployments::routes())
        .merge(pipeline_schedules::routes())
        .merge(pipeline_triggers::routes())
        .merge(webhooks::routes())
        .route("/projects/{id}/jobs/{job}", get(ci_jobs::detail))
        .route(
            "/projects/{id}/jobs/{job}/play",
            axum::routing::post(job_play::play),
        )
        .route(
            "/projects/{id}/pipeline",
            axum::routing::post(pipeline_create::create),
        )
        .route(
            "/projects/{id}/pipelines/{number}/cancel",
            axum::routing::post(pipeline_cancel::pipeline),
        )
        .route(
            "/projects/{id}/jobs/{job}/cancel",
            axum::routing::post(pipeline_cancel::job),
        )
        .route(
            "/projects/{id}/jobs/{job}/retry",
            axum::routing::post(pipeline_retry::job),
        )
        .route(
            "/projects/{id}/pipelines/{number}/retry",
            axum::routing::post(pipeline_retry::pipeline),
        )
        .merge(ci_lint::routes())
        .merge(ci_variables::routes())
        .merge(secure_files::routes())
        .merge(pipelines::routes())
        .merge(project_summary::routes())
        .merge(wiki::routes())
        .merge(pages::routes())
        .merge(snippets::routes())
        .merge(housekeeping::routes())
        .merge(lifecycle::routes())
        .merge(personal::routes())
        .merge(issue_awards::routes())
        .merge(resource_events::routes())
        .merge(issue_index::routes())
        .merge(work_items::routes())
        .merge(issue_links::routes())
        .merge(uploads::routes())
        .merge(description_templates::routes())
        .merge(archive::routes())
        .merge(releases::routes())
        .merge(registry_repositories::routes())
        .merge(user_keys::routes())
        .merge(user_projects::routes())
        .merge(user_status::routes())
        .route(
            "/notification_settings",
            get(notification_settings::get).put(notification_settings::update),
        )
        .merge(approvals::routes())
        .merge(badges::routes())
        .merge(boards::routes())
        .route("/merge_requests", get(merge_requests::global_list))
        .route(
            "/groups/{id}/merge_requests",
            get(merge_requests::group_list),
        )
        .route(
            "/projects/{id}/repository/contributors",
            get(contributors::list),
        )
        .route(
            "/projects/{id}/protected_branches",
            get(protected_branches::list).post(protected_branches::create),
        )
        .route(
            "/projects/{id}/protected_branches/{name}",
            get(protected_branches::get)
                .patch(protected_branches::edit)
                .delete(protected_branches::delete),
        )
        .route(
            "/projects/{id}/protected_tags",
            get(protected_tags::list).post(protected_tags::create),
        )
        .route(
            "/projects/{id}/protected_tags/{name}",
            get(protected_tags::get).delete(protected_tags::delete),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/signature",
            get(commit_signature::get),
        )
        .route(
            "/projects/{id}/repository/changelog",
            get(changelog::preview).post(changelog::create),
        )
        .route("/projects/{id}/repository/compare", get(compare::get))
        .route(
            "/projects/{id}/repository/merge_base",
            get(compare::merge_base),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/comments",
            get(commit_comments::list).post(commit_comments::create),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/discussions",
            get(commit_comments::threads::list).post(commit_comments::threads::create),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/discussions/{thread}",
            get(commit_comments::threads::get),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/discussions/{thread}/notes",
            get(commit_comments::threads::notes).post(commit_comments::threads::reply),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/discussions/{thread}/notes/{note}",
            get(commit_comments::threads::note)
                .put(commit_comments::threads::edit)
                .delete(commit_comments::threads::remove),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/diff",
            get(review_changes::commit_diff),
        )
        .route(
            "/projects/{id}/fork",
            axum::routing::post(forks::create).delete(forks::unlink),
        )
        .route(
            "/projects/{id}/fork/{parent}",
            axum::routing::post(forks::link),
        )
        .route("/projects/{id}/languages", get(languages::list))
        .route("/projects/{id}/forks", get(forks::list))
        .route("/user", get(profiles::current))
        .route(
            "/user/preferences",
            get(user_preferences::current).put(user_preferences::update),
        )
        .route("/version", get(instance_metadata::get))
        .route("/metadata", get(instance_metadata::get))
        .merge(admin_accounts::instance_routes())
        .merge(commit_statuses::routes())
        .merge(integrations::routes())
        .route(
            "/users",
            get(profiles::list).post(admin_accounts::create_user),
        )
        .route(
            "/users/{id}/personal_access_tokens",
            axum::routing::post(admin_accounts::create_token),
        )
        .route("/personal_access_tokens", get(admin_accounts::tokens))
        .route(
            "/personal_access_tokens/self/rotate",
            axum::routing::post(admin_accounts::rotate_self),
        )
        .route(
            "/personal_access_tokens/{id}",
            get(admin_accounts::token).delete(admin_accounts::revoke_token),
        )
        .route(
            "/users/{id}",
            get(profiles::get).put(admin_accounts::update_user),
        )
        .route("/users/{id}/avatar", get(profiles::avatar))
        .route("/projects/{id}/avatar", get(project_settings::avatar))
        .route("/projects", get(projects).post(project_creation::create))
        .route("/projects.json", get(projects))
        .route(
            "/projects/{id}/labels",
            get(labels::list)
                .post(labels::create)
                .put(labels::edit_collection)
                .delete(labels::delete_collection),
        )
        .route(
            "/projects/{id}/labels/{label}",
            get(labels::get).put(labels::edit).delete(labels::delete),
        )
        .route("/projects/{id}/users", get(profiles::project_users))
        .route(
            "/projects/{id}/import_project_members/{source}",
            axum::routing::post(members::import),
        )
        .route(
            "/projects/{id}/members",
            get(members::list)
                .post(members::add)
                .layer(axum::Extension(members::Inherited(false))),
        )
        .route(
            "/projects/{id}/members/all",
            get(members::list).layer(axum::Extension(members::Inherited(true))),
        )
        .route(
            "/projects/{id}/members/{user}",
            get(members::get)
                .put(members::edit)
                .delete(members::remove)
                .layer(axum::Extension(members::Inherited(false))),
        )
        .route(
            "/projects/{id}/members/all/{user}",
            get(members::get).layer(axum::Extension(members::Inherited(true))),
        )
        .route(
            "/projects/{id}/milestones",
            get(milestones::list).post(milestones::create),
        )
        .route(
            "/projects/{id}/milestones/{num}",
            get(milestones::get)
                .put(milestones::edit)
                .delete(milestones::delete),
        )
        .route(
            "/projects/{id}/milestones/{num}/promote",
            axum::routing::post(milestones::promote),
        )
        .route(
            "/projects/{id}/milestones/{num}/issues",
            get(issues::in_milestone),
        )
        .route(
            "/projects/{id}/milestones/{num}/merge_requests",
            get(merge_requests::in_milestone),
        )
        .route(
            "/projects/{id}/issues",
            get(issues::list).post(issues::create),
        )
        .route(
            "/projects/{id}/issues/{iid}",
            get(issues::detail).put(issues::edit).delete(issues::delete),
        )
        .route(
            "/projects/{id}/issues/{iid}/user_agent_detail",
            get(admin_accounts::issue_user_agent_detail),
        )
        .nest(
            "/projects/{id}/issues/{iid}/notes",
            notes::routes(notes::ISSUE),
        )
        .nest(
            "/projects/{id}/issues/{iid}/discussions",
            issue_discussions::routes(),
        )
        .route(
            "/projects/{id}/issues/{iid}/activity",
            notes::issue_activity(),
        )
        .route(
            "/projects/{id}/issues/{iid}/participants",
            get(issues::participants),
        )
        .route(
            "/projects/{id}/issues/{iid}/resource_state_events",
            get(issues::state_events::list),
        )
        .route(
            "/projects/{id}/issues/{iid}/resource_state_events/{event_id}",
            get(issues::state_events::detail),
        )
        .nest(
            "/projects/{id}/merge_requests/{iid}/draft_notes",
            web_repository::stock_merge_request::draft_routes(),
        )
        .nest(
            "/projects/{id}/merge_requests/{iid}/notes",
            notes::routes(notes::REVIEW),
        )
        .nest(
            "/projects/{id}/merge_requests/{iid}/discussions",
            discussions::routes(),
        )
        .route(
            "/projects/{id}/issues/{iid}/closed_by",
            get(merge_requests::closed_by),
        )
        .route(
            "/projects/{id}/issues/{iid}/related_merge_requests",
            get(merge_requests::related),
        )
        .route(
            "/projects/{id}/merge_requests",
            get(merge_requests::list).post(merge_requests::create),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}",
            get(merge_requests::detail)
                .put(merge_requests::edit)
                .delete(merge_requests::delete),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/merge_ref",
            get(merge_requests::merge_ref),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/rebase",
            axum::routing::put(rebase::enqueue),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/merge",
            axum::routing::put(merge_requests::merge),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/reviewers",
            get(reviewers::list),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/participants",
            get(reviewers::participants),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/context_commits",
            get(context_commits::list)
                .post(context_commits::write)
                .delete(context_commits::write),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/commits",
            get(review_changes::commits),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/pipelines",
            get(merge_requests::pipelines).post(merge_request_pipeline::create),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/changes",
            get(merge_requests::changes),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/diffs",
            get(review_changes::diffs),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/raw_diffs",
            get(review_changes::raw),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/versions",
            get(review_versions::list),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/versions/{version}",
            get(review_versions::detail),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/related_issues",
            get(merge_requests::related_issues),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/closes_issues",
            get(merge_requests::closes),
        )
        .route(
            "/projects/{id}",
            get(project)
                .put(project_creation::change)
                .delete(lifecycle::delete),
        )
        .route(
            "/projects/{id}/transfer_locations",
            get(transfer::locations),
        )
        .route(
            "/projects/{id}/transfer",
            axum::routing::put(transfer::transfer),
        )
        .route(
            "/projects/{id}/repository/merged_branches",
            axum::routing::delete(refs::write::delete_merged),
        )
        .route(
            "/projects/{id}/repository/branches",
            get(refs::branches).post(refs::write::create_branch),
        )
        .route(
            "/projects/{id}/repository/branches/{name}",
            get(refs::branch)
                .head(refs::branch_exists)
                .delete(refs::write::delete_branch),
        )
        .route(
            "/projects/{id}/repository/branches/{name}/protect",
            axum::routing::put(refs::protect),
        )
        .route(
            "/projects/{id}/repository/branches/{name}/unprotect",
            axum::routing::put(refs::unprotect),
        )
        .route(
            "/projects/{id}/repository/tags",
            get(refs::tags).post(refs::write::create_tag),
        )
        .route(
            "/projects/{id}/repository/tags/{name}",
            get(refs::tag).delete(refs::write::delete_tag),
        )
        .route(
            "/projects/{id}/repository/tags/{name}/signature",
            get(refs::tag_signature),
        )
        .route("/projects/{id}/repository/blobs/{sha}", get(files::blob))
        .route(
            "/projects/{id}/repository/blobs/{sha}/raw",
            get(files::raw_blob),
        )
        .route("/projects/{id}/repository/tree", get(tree::tree))
        .route(
            "/projects/{id}/repository/health",
            get(repository_health::get),
        )
        .route(
            "/projects/{id}/repository/submodules/{path}",
            axum::routing::put(files::edit::submodule),
        )
        .route(
            "/projects/{id}/repository/files/{file}",
            get(files::file)
                .post(files::edit::change)
                .put(files::edit::change)
                .delete(files::edit::change),
        )
        .route(
            "/projects/{id}/repository/files/{file}/blame",
            get(files::blame::get),
        )
        .route(
            "/projects/{id}/repository/files/{file}/raw",
            get(files::raw),
        )
        .route(
            "/projects/{id}/repository/commits",
            get(history::list).post(files::edit::batch),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/sequence",
            get(history::sequence),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/refs",
            get(history::containing),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/merge_requests",
            get(merge_requests::for_commit),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/cherry_pick",
            axum::routing::post(commit_preview::cherry_pick),
        )
        .route(
            "/projects/{id}/repository/commits/{sha}/revert",
            axum::routing::post(commit_preview::revert),
        )
        .route("/projects/{id}/repository/commits/{sha}", get(history::one))
        .fallback(|| async { missing().into_response() })
        .layer(axum::middleware::from_fn_with_state(
            app,
            merge_request_access::guard_http,
        ))
        .layer(axum::middleware::from_fn(query_token::extract))
        .layer(axum::middleware::map_response(json_errors))
}

/// Marks an endpoint's own error envelope when its wire type differs from application/json.
#[derive(Clone, Copy)]
struct FormattedError;

async fn json_errors(mut response: Response) -> Response {
    let status = response.status();
    let is_json = response
        .headers()
        .get(header::CONTENT_TYPE)
        .is_some_and(|value| value == "application/json");
    if (status.is_client_error() || status.is_server_error())
        && !is_json
        && response.extensions().get::<FormattedError>().is_none()
    {
        let headers = response.headers().clone();
        let message = axum::body::to_bytes(response.into_body(), 4096)
            .await
            .unwrap_or_default();
        response = (
            status,
            Json(json!({"message":String::from_utf8_lossy(&message)})),
        )
            .into_response();
        for name in [header::WWW_AUTHENTICATE, header::RANGE] {
            if let Some(value) = headers.get(&name) {
                response.headers_mut().insert(name, value.clone());
            }
        }
    }
    response
        .headers_mut()
        .entry(header::CACHE_CONTROL)
        .or_insert(header::HeaderValue::from_static("private, no-store"));
    response
}

pub fn public_origin(value: &str) -> Result<Url, String> {
    let url = Url::parse(value).map_err(|error| error.to_string())?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.path() != "/"
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(
            "expected an HTTP(S) origin without credentials, path, query or fragment".into(),
        );
    }
    Ok(url)
}

pub(crate) fn bad_request(reason: &'static str) -> WebError {
    WebError(StatusCode::BAD_REQUEST, reason)
}

fn require_unmodified_since(
    headers: &HeaderMap,
    updated: chrono::DateTime<chrono::Utc>,
) -> WebResult<()> {
    let condition = headers
        .get(header::IF_UNMODIFIED_SINCE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| {
            chrono::DateTime::parse_from_rfc2822(value)
                .or_else(|_| chrono::DateTime::parse_from_rfc3339(value))
                .ok()
        });
    if condition.is_some_and(|value| updated > value) {
        return Err(WebError(
            StatusCode::PRECONDITION_FAILED,
            "412 Precondition Failed",
        ));
    }
    Ok(())
}

fn present<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<Option<T>>, D::Error> {
    Ok(Some(Option::<T>::deserialize(d)?))
}

fn optional_boolean<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<bool>, D::Error> {
    boolean(d).map(Some)
}

pub(crate) fn nullable_boolean<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> Result<Option<bool>, D::Error> {
    #[derive(Deserialize)]
    struct Boolean(#[serde(deserialize_with = "boolean")] bool);
    Option::<Boolean>::deserialize(d).map(|value| value.map(|Boolean(value)| value))
}

fn boolean<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Input {
        Boolean(bool),
        Text(String),
    }
    let text = match Input::deserialize(deserializer)? {
        Input::Boolean(value) => return Ok(value),
        Input::Text(text) => text,
    };
    match text.to_ascii_lowercase().as_str() {
        "1" | "true" => Ok(true),
        "0" | "false" => Ok(false),
        _ => Err(serde::de::Error::custom("expected true or false")),
    }
}

fn parse_timestamp(value: &str) -> Result<chrono::DateTime<chrono::Utc>, chrono::ParseError> {
    use chrono::{DateTime, NaiveDate, NaiveTime};
    DateTime::parse_from_rfc3339(value)
        .map(|time| time.to_utc())
        .or_else(|_| {
            NaiveDate::parse_from_str(value, "%Y-%m-%d")
                .map(|date| date.and_time(NaiveTime::MIN).and_utc())
        })
}

#[derive(Deserialize, Default)]
pub(super) struct Pagination {
    page: Option<String>,
    per_page: Option<String>,
}

struct Page {
    number: u32,
    size: u32,
}

impl Pagination {
    const DEFAULT_PER_PAGE: &'static str = "20";

    fn validate(&self) -> WebResult<Page> {
        let number: u32 = self
            .page
            .as_deref()
            .unwrap_or("1")
            .parse()
            .map_err(|_| bad_request("Invalid page"))?;
        let size: u32 = self
            .per_page
            .as_deref()
            .unwrap_or(Self::DEFAULT_PER_PAGE)
            .parse()
            .map_err(|_| bad_request("Invalid per_page"))?;
        if number == 0 || !(1..=100).contains(&size) {
            return Err(bad_request(
                "page must be positive; per_page must be between 1 and 100",
            ));
        }
        Ok(Page { number, size })
    }
}

// CE builds repository links from the route parameters and filters with their defaults.
fn repository_page_uri(
    uri: &Uri,
    id: &str,
    sha: Option<&str>,
    defaults: &[(&str, &str)],
) -> WebResult<Uri> {
    let mut params = url::form_urlencoded::Serializer::new(String::new());
    params.append_pair("id", id);
    if let Some(sha) = sha {
        params.append_pair("sha", sha);
    }
    let mut per_page = std::borrow::Cow::Borrowed(Pagination::DEFAULT_PER_PAGE);
    let mut options: Vec<_> = defaults
        .iter()
        .map(|&(key, value)| (key, value.into()))
        .collect();
    for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()) {
        if matches!(key.as_ref(), "id" | "sha" | "page") {
            continue;
        }
        if key == "per_page" {
            per_page = value;
        } else if let Some((_, option)) = options.iter_mut().find(|(name, _)| *name == key.as_ref())
        {
            *option = value;
        } else {
            params.append_pair(&key, &value);
        }
    }
    // Pagination::validate guarantees a positive integer before links are emitted.
    params.append_pair("per_page", per_page.trim_start_matches(['+', '0']));
    let query = params.extend_pairs(options).finish();
    format!("{}?{query}", uri.path())
        .parse()
        .map_err(|_| bad_request("Invalid pagination URI"))
}

impl Page {
    fn pagination(&self, total: i64, query: &str) -> String {
        let pages = (total.max(0) as u64).div_ceil(u64::from(self.size));
        crate::web::pagination::render(
            self.number,
            pages.try_into().unwrap_or(u32::MAX),
            |number| {
                let mut url = format!("?page={number}&per_page={}", self.size);
                if !query.is_empty() {
                    url.push('&');
                    url.push_str(query);
                }
                url
            },
        )
    }

    fn offset(&self) -> u64 {
        u64::from(self.number - 1) * u64::from(self.size)
    }

    fn slice<T>(&self, items: Vec<T>) -> Vec<T> {
        items
            .into_iter()
            .skip(self.offset() as usize)
            .take(self.size as usize)
            .collect()
    }

    fn response<T: Serialize>(
        &self,
        origin: &Url,
        uri: &Uri,
        items: Vec<T>,
        total: u64,
    ) -> WebResult<Response> {
        self.response_with_navigation(
            origin,
            uri,
            items,
            total,
            total.div_ceil(u64::from(self.size)),
            (self.number > 1).then(|| u64::from(self.number - 1)),
        )
    }

    fn response_with_navigation<T: Serialize>(
        &self,
        origin: &Url,
        uri: &Uri,
        items: Vec<T>,
        total: u64,
        pages: u64,
        prev: Option<u64>,
    ) -> WebResult<Response> {
        self.add_navigation(
            origin,
            uri,
            json::response(&items)?,
            Some(total),
            pages,
            prev,
        )
    }

    fn response_body(
        &self,
        origin: &Url,
        uri: &Uri,
        body: &serde_json::Value,
        total: u64,
    ) -> WebResult<Response> {
        self.add_navigation(
            origin,
            uri,
            json::response(body)?,
            Some(total),
            total.div_ceil(u64::from(self.size)),
            (self.number > 1).then(|| u64::from(self.number - 1)),
        )
    }

    fn add_navigation(
        &self,
        origin: &Url,
        uri: &Uri,
        mut response: Response,
        total: Option<u64>,
        pages: u64,
        prev: Option<u64>,
    ) -> WebResult<Response> {
        let current = u64::from(self.number);
        let prev = prev.filter(|_| current <= pages);
        let next = (current < pages).then_some(current + 1);
        for (header, value) in [
            ("x-page", current.to_string()),
            ("x-per-page", self.size.to_string()),
            (
                "x-next-page",
                next.map(|p| p.to_string()).unwrap_or_default(),
            ),
            (
                "x-prev-page",
                prev.map(|p| p.to_string()).unwrap_or_default(),
            ),
        ] {
            response
                .headers_mut()
                .insert(header, value.parse().map_err(internal)?);
        }
        if let Some(total) = total {
            for (header, value) in [("x-total", total), ("x-total-pages", pages.max(1))] {
                response.headers_mut().insert(header, value.into());
            }
        }
        let mut base = origin.clone();
        base.set_path(uri.path());
        let params = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
            .filter(|(k, _)| {
                !matches!(
                    k.as_ref(),
                    "page" | "private_token" | "access_token" | "job_token"
                )
            })
            .collect::<Vec<_>>();
        let mut links = Vec::new();
        for (relation, page) in [
            ("first", Some(1)),
            ("prev", prev),
            ("next", next),
            ("last", total.map(|_| pages.max(1))),
        ] {
            if let Some(page) = page {
                let mut link = base.clone();
                link.query_pairs_mut()
                    .extend_pairs(params.iter().map(|(k, v)| (k.as_ref(), v.as_ref())))
                    .append_pair("page", &page.to_string());
                links.push(format!("<{link}>; rel=\"{relation}\""));
            }
        }
        response
            .headers_mut()
            .insert(header::LINK, links.join(", ").parse().map_err(internal)?);
        Ok(response)
    }
}

#[derive(Clone, sqlx::FromRow)]
struct Project {
    visibility: String,
    has_avatar: bool,
    code_visible: bool,
    id: Uuid,
    api_id: i64,
    owner: String,
    name: String,
    default_branch: String,
    require_resolved_discussions: bool,
    squash_option: crate::squash::Policy,
    merge_method: Option<crate::merge_method::Method>,
    display_name: String,
    description: String,
    role: String,
    namespace_id: i64,
    namespace_kind: String,
    namespace_name: String,
    namespace_path: String,
    namespace_parent_id: Option<i64>,
    namespace_full_name: String,
    direct_level: Option<i32>,
    group_level: Option<i32>,
}

const PROJECT_FIELDS: &str = "p.visibility,p.id,p.api_id,p.owner,p.name,p.default_branch,p.role,p.display_name,p.description,
    EXISTS(SELECT FROM project_avatars a WHERE a.project_id=p.id) AS has_avatar,
    forge_repository_code_readable(p.id,p.actor) AS code_visible,
    p.require_resolved_discussions,p.squash_option,p.merge_method,p.namespace_id,p.direct_level,p.group_level,n.kind AS namespace_kind,
    n.name AS namespace_name,n.path AS namespace_path,n.parent_id AS namespace_parent_id,
    (SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality)
     FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
     JOIN namespaces ancestor ON ancestor.id=k.id) AS namespace_full_name";
const PROJECT_FROM: &str = "FROM project_access p JOIN namespaces n ON n.id=p.namespace_id";
pub(super) const PROJECT_MEMBERSHIP: &str =
    "FROM project_membership p JOIN namespaces n ON n.id=p.namespace_id";

const READABLE_PROJECTS: &str =
    "FROM forge_readable_projects($1) p JOIN namespaces n ON n.id=p.namespace_id";
const VISIBLE_PROJECTS: &str =
    "FROM forge_visible_projects($1) p JOIN namespaces n ON n.id=p.namespace_id";

pub(crate) async fn viewer(app: &App, headers: &HeaderMap) -> WebResult<String> {
    if headers.contains_key("authorization") || headers.contains_key("private-token") {
        identify_v4(&app.db, headers).await
    } else {
        Ok(String::new())
    }
}

fn project_page_sql(filter: &str, sort: &str, limit: &str) -> String {
    // Fetch ancestry display names only for the returned page, including at large offsets.
    format!(
        "SELECT {PROJECT_FIELDS} FROM
        (SELECT p.* {filter} ORDER BY p.api_id {sort} {limit}) p
        JOIN namespaces n ON n.id=p.namespace_id ORDER BY p.api_id {sort}"
    )
}

impl Project {
    fn avatar_path(&self) -> Option<String> {
        self.has_avatar
            .then(|| format!("/api/v4/projects/{}/avatar", self.api_id))
    }

    fn code_visible(&self) -> bool {
        self.code_visible
    }

    fn json(&self, app: &App) -> Value {
        let path = format!("{}/{}", self.owner, self.name);
        let web = format!("{}{path}", app.origin.as_str());
        let ssh = app.ssh_info.as_ref().map(|s| {
            format!(
                "ssh://git@{}:{}/{path}.git",
                app.origin.host().unwrap(),
                s.port
            )
        });
        let mut result = json!({"id":self.api_id,"name":self.display_name,"path":self.name,"description":self.description,"name_with_namespace":format!("{} / {}",self.namespace_full_name,self.display_name),
               "merge_method":self.merge_method,"squash_option":self.squash_option,"only_allow_merge_if_all_discussions_are_resolved":self.require_resolved_discussions,"path_with_namespace":path,"visibility":self.visibility,"web_url":web,
               "http_url_to_repo":format!("{web}.git"),"ssh_url_to_repo":ssh,
               "namespace":{"id":self.namespace_id,"kind":self.namespace_kind,"full_path":self.owner,"path":self.namespace_path,
                 "parent_id":self.namespace_parent_id,"name":self.namespace_name,"avatar_url":Value::Null,
                 "web_url":groups::web_url(app,&self.namespace_kind,&self.owner)},"permissions":{"group_access":self.group_level.map(|level|json!({"access_level":level})),"project_access":self.direct_level.map(|level|json!({"access_level":level}))}});
        if self.code_visible() {
            result["default_branch"] = json!(self.default_branch);
        }
        result
    }
}

async fn find(app: &App, user: &str, id: &str) -> WebResult<Project> {
    find_from(app, user, id, PROJECT_FROM).await
}

async fn find_from(app: &App, user: &str, id: &str, scope: &str) -> WebResult<Project> {
    find_from_connection(&app.db, user, id, scope).await
}

pub(crate) async fn browser_project_access(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    require_merge_requests: bool,
) -> WebResult<(String, String, bool)> {
    let actor = viewer(app, headers).await?;
    let project = find_from(app, &actor, &format!("{owner}/{name}"), VISIBLE_PROJECTS).await?;
    if require_merge_requests {
        if !project.code_visible() {
            return Err(missing());
        }
        let allowed: bool = sqlx::query_scalar("SELECT forge_merge_requests_available($1,$2)")
            .bind(project.id)
            .bind(&actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
        if !allowed {
            return Err(missing());
        }
    }
    let member = project.group_level.is_some() || project.direct_level.is_some();
    Ok((project.owner, actor, member))
}

async fn find_from_connection<'c>(
    db: impl sqlx::PgExecutor<'c>,
    user: &str,
    id: &str,
    scope: &str,
) -> WebResult<Project> {
    project_row(db, user, id, scope, "").await
}

#[derive(sqlx::FromRow)]
struct ProjectWithCatalog {
    #[sqlx(flatten)]
    project: Project,
    cicd_catalog_enabled: bool,
}

async fn find_with_catalog(
    app: &App,
    user: &str,
    id: &str,
    scope: &str,
) -> WebResult<ProjectWithCatalog> {
    // Limit this projection to the full project endpoints that expose catalog state.
    const CATALOG: &str = ", ($1::text<>'' AND EXISTS(SELECT FROM ci_catalog_projects WHERE project_id=p.id)) AS cicd_catalog_enabled";
    project_row(&app.db, user, id, scope, CATALOG).await
}

async fn project_row<'c, T>(
    db: impl sqlx::PgExecutor<'c>,
    user: &str,
    id: &str,
    scope: &str,
    extra_fields: &'static str,
) -> WebResult<T>
where
    T: for<'r> sqlx::FromRow<'r, sqlx::postgres::PgRow> + Send + Unpin,
{
    let numeric = id.parse::<i64>().ok();
    let (owner, name) = id.rsplit_once('/').unwrap_or(("", ""));
    sqlx::query_as(&format!(
        "SELECT {PROJECT_FIELDS}{extra_fields} {scope} WHERE p.actor=$1 AND (p.api_id=$2 OR p.id=forge_project_for_route($3,$4))"
    ))
    .bind(user)
    .bind(numeric)
    .bind(owner)
    .bind(name)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

async fn repository(app: &App, headers: &HeaderMap, id: &str) -> WebResult<(Project, Repo)> {
    let actor = identify_v4(&app.db, headers).await?;
    repository_for(app, actor, id).await
}
async fn repository_for(app: &App, actor: String, id: &str) -> WebResult<(Project, Repo)> {
    let project = find(app, &actor, id).await?;
    open_repository(app, actor, project)
}

async fn readable_repository(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    readable_repository_for_route(app, headers, id, true).await
}

async fn readable_commit_repository(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    readable_repository(app, headers, id)
        .await
        .map_err(project_not_found)
}

async fn readable_repository_for_route(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    report_guest_denial: bool,
) -> WebResult<(Project, Repo)> {
    let actor = viewer(app, headers).await?;
    let project = readable_project(app, &actor, id, report_guest_denial).await?;
    open_repository(app, actor, project)
}

async fn readable_project(
    app: &App,
    actor: &str,
    id: &str,
    report_guest_denial: bool,
) -> WebResult<Project> {
    match find_from(app, actor, id, READABLE_PROJECTS).await {
        Err(error)
            if report_guest_denial && error.0 == StatusCode::NOT_FOUND && !actor.is_empty() =>
        {
            let member = find_from(app, actor, id, PROJECT_MEMBERSHIP).await?;
            let repository_enabled: bool =
                sqlx::query_scalar("SELECT forge_repository_code_enabled($1)")
                    .bind(member.id)
                    .fetch_one(&app.db)
                    .await
                    .map_err(internal)?;
            if !member.code_visible() && repository_enabled {
                return Err(issues::forbidden());
            }
            Err(error)
        }
        result => result,
    }
}

async fn readable_repository_for_content(
    app: &App,
    headers: &HeaderMap,
    id: &str,
) -> WebResult<(Project, Repo)> {
    let actor = viewer(app, headers).await?;
    let project = find_from(app, &actor, id, VISIBLE_PROJECTS).await?;
    if !project.code_visible() {
        return Err(issues::forbidden());
    }
    open_repository(app, actor, project)
}

pub(crate) async fn ci_template_repository(app: &App, actor: &str, path: &str) -> WebResult<Repo> {
    let project = find_from(app, actor, path, READABLE_PROJECTS).await?;
    Ok(open_repository(app, actor.to_owned(), project)?.1)
}

pub(crate) async fn ci_downstream_repository(
    app: &App,
    db: &mut sqlx::PgConnection,
    actor: &str,
    path: &str,
) -> WebResult<(Repo, String)> {
    let (namespace, name) = path.rsplit_once('/').ok_or_else(missing)?;
    if namespace.is_empty() || name.is_empty() {
        return Err(missing());
    }
    let project = find_from_connection(db, actor, path, READABLE_PROJECTS).await?;
    let (project, repo) = open_repository(app, actor.to_owned(), project)?;
    Ok((repo, project.default_branch))
}

pub(crate) async fn ci_exists_repository(
    app: &App,
    db: Option<&mut sqlx::PgConnection>,
    actor: &str,
    path: &str,
) -> WebResult<Repo> {
    let (namespace, project) = path.rsplit_once('/').ok_or_else(missing)?;
    if namespace.is_empty() || project.is_empty() {
        return Err(missing());
    }
    let project = match db {
        Some(conn) => find_from_connection(conn, actor, path, READABLE_PROJECTS).await?,
        None => find_from(app, actor, path, READABLE_PROJECTS).await?,
    };
    let level = project.direct_level.max(project.group_level);
    if project.visibility != "public" && level.unwrap_or_default() < 20 {
        return Err(missing());
    }
    Ok(open_repository(app, actor.to_owned(), project)?.1)
}

async fn contribution_project(app: &App, actor: &str, id: &str) -> WebResult<Project> {
    let project = find_from(app, actor, id, READABLE_PROJECTS).await?;
    if !crate::project_contribution::allowed(actor, project.code_visible()) {
        return Err(missing());
    }
    Ok(project)
}

pub(crate) async fn contribution_repository(app: &App, actor: &str, id: i64) -> WebResult<Repo> {
    let project = contribution_project(app, actor, &id.to_string()).await?;
    Ok(open_repository(app, actor.to_owned(), project)?.1)
}

fn open_repository(app: &App, actor: String, project: Project) -> WebResult<(Project, Repo)> {
    open_in_sequence(app, actor, project, None)
}

fn open_in_sequence(
    app: &App,
    actor: String,
    project: Project,
    previous: Option<&Repo>,
) -> WebResult<(Project, Repo)> {
    if !project.code_visible() {
        return Err(missing());
    }
    let mut repo = Repo::authorized_in_sequence(
        app,
        actor,
        project.id,
        Permission::from_role(&project.role)?.max(Permission::Read),
        previous,
    )?;
    repo.project_url = Some(
        app.origin
            .join(&format!("{}/{}", project.owner, project.name))
            .map_err(internal)?,
    );
    Ok((project, repo))
}

#[derive(Deserialize)]
struct ProjectDetailQuery {
    #[serde(default, deserialize_with = "boolean")]
    statistics: bool,
}

fn not_found_as(error: WebError, message: &'static str) -> WebError {
    if error.0 == StatusCode::NOT_FOUND {
        WebError(error.0, message)
    } else {
        error
    }
}

fn project_not_found(error: WebError) -> WebError {
    not_found_as(error, "404 Project Not Found")
}

fn project_error(error: WebError) -> WebError {
    match error.0 {
        StatusCode::UNAUTHORIZED => WebError(error.0, "401 Unauthorized"),
        _ => project_not_found(error),
    }
}

fn parameter_error(message: &'static str) -> (StatusCode, Json<Value>) {
    (StatusCode::BAD_REQUEST, Json(json!({"error":message})))
}

async fn project(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    method: axum::http::Method,
    Query(query): Query<ProjectDetailQuery>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await.map_err(project_error)?;
    let ProjectWithCatalog {
        project,
        cicd_catalog_enabled,
    } = find_with_catalog(&app, &actor, &id, VISIBLE_PROJECTS)
        .await
        .map_err(project_error)?;
    if let Some((owner, name)) = id.rsplit_once('/')
        && (owner != project.owner || name != project.name)
    {
        if method == axum::http::Method::HEAD {
            return Ok(StatusCode::METHOD_NOT_ALLOWED.into_response());
        }
        let mut location = format!("{}api/v4/projects/{}", app.origin, project.api_id);
        if let Some(query) = uri.query() {
            location.push('?');
            location.push_str(query);
        }
        let message = format!("This resource has been moved permanently to {location}");
        let mut response = transfer::moved(location);
        *response.body_mut() = axum::body::Body::from(message);
        return Ok(response);
    }
    let mut detail = forks::detail(&app, &actor, &project).await?;
    if !actor.is_empty() {
        detail["cicd_catalog_enabled"] = cicd_catalog_enabled.into();
    }
    if query.statistics
        && project.role != "guest"
        && (project.direct_level.is_some() || project.group_level.is_some())
    {
        detail["statistics"] = housekeeping::statistics(&app, project.id, &actor).await?;
    }
    Ok(Json(detail).into_response())
}

#[derive(Deserialize)]
struct ProjectQuery {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
    #[serde(default, deserialize_with = "boolean")]
    membership: bool,
    #[serde(default, deserialize_with = "boolean")]
    active: bool,
    #[serde(default, deserialize_with = "boolean")]
    owned: bool,
    #[serde(default, deserialize_with = "boolean")]
    simple: bool,
    #[serde(default, deserialize_with = "boolean")]
    starred: bool,
    topic: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
}

impl ProjectQuery {
    fn order(&self) -> WebResult<&'static str> {
        if self.order_by.as_deref().is_some_and(|v| v != "id") {
            return Err(bad_request("Supported project order_by is id"));
        }
        Ok(match self.sort.as_deref().unwrap_or("desc") {
            "asc" => "ASC",
            "desc" => "DESC",
            _ => return Err(bad_request("Invalid sort direction")),
        })
    }
}

async fn projects(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Query(q): Query<ProjectQuery>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let page = q.pagination.validate()?;
    let sort = q.order()?;
    let filter = "FROM forge_visible_projects($1) p WHERE (NOT $2 OR p.role='owner')
                AND (NOT $6 OR p.direct_level IS NOT NULL OR p.group_level IS NOT NULL)
                AND (NOT $7 OR EXISTS(SELECT FROM forge_projects active WHERE active.id=p.id
                    AND NOT active.archived AND active.deletion_marked_at IS NULL
                    AND NOT forge_group_pending_deletion(active.namespace_id)
                    AND NOT forge_group_archived(active.namespace_id)))
                AND (NOT $4 OR EXISTS(SELECT FROM project_stars s WHERE s.project_id=p.id AND s.username=$1))
                AND ($5::text IS NULL OR EXISTS(SELECT FROM forge_projects source WHERE source.id=p.id AND $5=ANY(source.topics)))
                AND ($3='' OR strpos(lower(p.name),lower($3))>0 OR strpos(lower(p.display_name),lower($3))>0)";
    // A single snapshot keeps the count and page rows consistent under concurrent creation.
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let search = q.search.as_deref().unwrap_or("");
    let owned = q.owned;
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(owned)
        .bind(search)
        .bind(q.starred)
        .bind(q.topic.as_deref())
        .bind(q.membership)
        .bind(q.active)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let query = project_page_sql(filter, sort, "LIMIT $8 OFFSET $9");
    let projects: Vec<Project> = sqlx::query_as(&query)
        .bind(&actor)
        .bind(owned)
        .bind(search)
        .bind(q.starred)
        .bind(q.topic.as_deref())
        .bind(q.membership)
        .bind(q.active)
        .bind(i64::from(page.size))
        .bind(page.offset() as i64)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        project_summary::page(&app, &actor, &projects, q.simple || actor.is_empty()).await?,
        total as u64,
    )
}
