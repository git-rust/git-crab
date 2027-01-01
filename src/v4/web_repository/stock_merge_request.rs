//! Server-rendered mount points and read contracts of the pinned CE merge request page.

use super::{markdown, stock_shell};
use crate::{
    App,
    access::{Permission, WebError, WebResult, authenticated_v4, internal, missing},
    repository::Repo,
    reviews::{self, Status},
    sessions::page_locale,
    squash::Policy,
    v4::{
        Pagination, Project, READABLE_PROJECTS, bad_request, ci_visibility, discussions,
        environments, find_from, integrations::tracker, issues, merge_request_access,
        merge_requests::Row, profiles, readable_repository, review_changes,
    },
    web::escape,
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode, Uri},
    response::Response,
    routing::get,
};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::fmt::Write as _;

pub(in crate::v4::web_repository) mod changes;
pub(in crate::v4) use changes::{hunk_start, sha1};
mod drafts;
pub(in crate::v4) use drafts::rest_routes as draft_routes;
pub(crate) mod form;
mod notes;
mod pipelines;

const ENTRY: &str = "/assets/webpack/pages.projects.merge_requests.show.19f70f99.chunk.js";
const REPORTS_ENTRY: &str =
    "/assets/webpack/pages.projects.merge_requests.reports.bedcb7f2.chunk.js";
const ASSETS: &str = include_str!("stock_merge_request_assets.html");

#[derive(Clone, Copy)]
pub(crate) enum Read {
    Overview,
    Commits,
    CommitData,
    Pipelines,
    Reports,
    Data,
    Widget,
    CachedWidget,
    Discussions,
    DiffMetadata,
    Changes,
    ChangesFiles,
    ChangesStats,
    ChangesStream,
    ChangesFile,
    Environments,
}

impl Read {
    pub(crate) fn available(self, app: &App, uri: &Uri) -> bool {
        if matches!(self, Self::Pipelines) {
            return pipelines::enabled(app);
        }
        !matches!(
            self,
            Self::Changes
                | Self::ChangesFiles
                | Self::ChangesStats
                | Self::ChangesStream
                | Self::ChangesFile
        ) || changes::enabled(app) && changes::supports_query(uri)
    }
}

pub(crate) fn enabled(app: &App) -> bool {
    stock_shell::enabled(app)
        && app
            .stock_ce_assets
            .as_ref()
            .is_some_and(|assets| assets.contains(ENTRY))
}

pub(crate) fn read_action(reference: &str) -> Option<(i64, Read)> {
    let (number, action) = if let Some((number, action)) = reference.split_once('/') {
        let action = match action {
            "commits" => Read::Commits,
            "commits.json" => Read::CommitData,
            "pipelines" => Read::Pipelines,
            "reports" => Read::Reports,
            "widget.json" => Read::Widget,
            "cached_widget.json" => Read::CachedWidget,
            "discussions.json" => Read::Discussions,
            "diffs_metadata.json" => Read::DiffMetadata,
            "diffs" => Read::Changes,
            "diff_files_metadata" => Read::ChangesFiles,
            "diffs_stats" => Read::ChangesStats,
            "diffs_stream" => Read::ChangesStream,
            "diff_file" => Read::ChangesFile,
            "ci_environments_status" => Read::Environments,
            _ => return None,
        };
        (number, action)
    } else if let Some(number) = reference.strip_suffix(".json") {
        (number, Read::Data)
    } else {
        (reference, Read::Overview)
    };
    number
        .parse::<i64>()
        .ok()
        .filter(|iid| *iid > 0)
        .map(|iid| (iid, action))
}

struct View {
    project: Project,
    tracker: Option<tracker::Tracker>,
    repo: Repo,
    row: Row,
    state: Status,
    project_path: String,
    path: String,
}

fn description_html(source: &str, body: &str, editable: bool) -> String {
    if source.trim().is_empty() {
        return String::new();
    }
    let tasks = if editable {
        " js-task-list-container"
    } else {
        ""
    };
    let value = escape(source);
    format!(
        r#"<div class="description !gl-mt-4{tasks}" data-testid="description-content">
          <div class="md">{body}</div>
          <textarea class="hidden js-task-list-field" data-value="{value}"></textarea>
        </div>"#
    )
}

impl View {
    async fn load(app: &App, headers: &HeaderMap, path: &str, iid: i64) -> WebResult<Self> {
        let (project, repo) = readable_repository(app, headers, path).await?;
        let mut connection = app.db.acquire().await.map_err(internal)?;
        if !merge_request_access::existing_access(&mut connection, project.id, &repo.actor).await?
            || repo.actor.is_empty()
                && !merge_request_access::anonymous_public_access(&mut connection, project.id)
                    .await?
        {
            return Err(missing());
        }
        drop(connection);
        let row = crate::v4::merge_requests::find_row(app, project.id, iid).await?;
        let state = row.status(app, &repo).await?;
        let project_path = format!("{}/{}", project.owner, project.name);
        let path = stock_shell::with_path(
            &app.origin,
            project_path
                .split('/')
                .chain(["-", "merge_requests", &iid.to_string()]),
        )?
        .path()
        .to_owned();
        Ok(Self {
            tracker: tracker::load(app, &project).await?,
            project,
            repo,
            row,
            state,
            project_path,
            path,
        })
    }

    async fn load_api(
        app: &App,
        headers: &HeaderMap,
        owner: &str,
        project: &str,
        api_id: i64,
    ) -> WebResult<Self> {
        let iid = sqlx::query_scalar(
            "SELECT iid FROM reviews WHERE project_id=forge_project_for_route($1,$2) AND api_id=$3",
        )
        .bind(owner)
        .bind(project)
        .bind(api_id)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        Self::load(app, headers, &format!("{owner}/{project}"), iid).await
    }

    fn render_markdown(&self, source: &str) -> String {
        markdown::render_tracked(source, None, self.tracker.as_ref())
    }

    fn state(&self) -> &'static str {
        if self.state.state == "open" {
            "opened"
        } else {
            self.state.state
        }
    }

    async fn source(&self, app: &App) -> WebResult<Option<String>> {
        let Some(id) = self.row.source_api_id else {
            return Ok(Some(self.project_path.clone()));
        };
        match find_from(app, &self.repo.actor, &id.to_string(), READABLE_PROJECTS).await {
            Ok(project) if project.code_visible() => {
                Ok(Some(format!("{}/{}", project.owner, project.name)))
            }
            Ok(_) | Err(crate::access::WebError(axum::http::StatusCode::NOT_FOUND, _)) => Ok(None),
            Err(error) => Err(error),
        }
    }

    fn branch_url(&self, app: &App, path: &str, kind: &str, reference: &str) -> WebResult<String> {
        stock_shell::with_path(
            &app.origin,
            path.split('/')
                .chain(["-", kind])
                .chain(reference.split('/')),
        )
        .map(|url| url.path().to_owned())
    }

    async fn widget_seed(&self, app: &App) -> WebResult<Value> {
        let path = &self.path;
        let approvals = format!(
            "/api/v4/projects/{}/merge_requests/{}",
            self.project.api_id, self.row.iid
        );
        let source = self.source(app).await?;
        let clone = source
            .as_ref()
            .map(|source| {
                stock_shell::with_path(&app.origin, format!("{source}.git").split('/'))
                    .map(|url| url.to_string())
            })
            .transpose()?;
        let can_create_pipeline = if self.repo.permission >= crate::access::Permission::Write {
            let mut connection = app.db.acquire().await.map_err(internal)?;
            crate::v4::merge_request_pipeline::can_create_in_target(
                &mut connection,
                &self.repo,
                self.repo.permission,
                &self.row.source_branch,
                self.row
                    .source_api_id
                    .is_some_and(|source| source != self.project.api_id),
            )
            .await?
        } else {
            false
        };
        Ok(json!({
            "id": self.row.api_id, "iid": self.row.iid, "source_project_full_path": source,
            "target_project_full_path": self.project_path, "source_project_default_url": clone,
            "can_create_pipeline_in_target_project":can_create_pipeline,
            "merge_request_path":path, "merge_request_basic_path":format!("{path}.json?serializer=basic"),
            "merge_request_widget_path":format!("{path}/widget.json"),
            "merge_request_cached_widget_path":format!("{path}/cached_widget.json"),
            "ci_environments_status_path":format!("{path}/ci_environments_status"),
            "email_patches_path":format!("{path}.patch"), "plain_diff_path":format!("{path}.diff"),
            "api_approvals_path":format!("{approvals}/approvals"),
            "api_approve_path":format!("{approvals}/approve"), "api_unapprove_path":format!("{approvals}/unapprove"),
        }))
    }

    async fn cached_widget(&self, app: &App) -> WebResult<Value> {
        let path = &self.path;
        let data = self
            .row
            .detail_at(app, &self.project, &self.repo, &self.state)
            .await?
            .0;
        let source = self.source(app).await?;
        let source_tree = source
            .as_ref()
            .map(|source| self.branch_url(app, source, "tree", &self.row.source_branch))
            .transpose()?;
        let target_tree =
            self.branch_url(app, &self.project_path, "tree", &self.row.target_branch)?;
        let target_commits =
            self.branch_url(app, &self.project_path, "commits", &self.row.target_branch)?;
        let resolutions = &data["diff_refs"];
        let blob = |key| -> WebResult<Option<String>> {
            resolutions[key]
                .as_str()
                .map(|sha| self.branch_url(app, &self.project_path, "blob", sha))
                .transpose()
        };
        let approvals = format!(
            "/api/v4/projects/{}/merge_requests/{}",
            self.project.api_id, self.row.iid
        );
        let target_sha = self
            .repo
            .commit(Some(&format!("refs/heads/{}", self.row.target_branch)))
            .await?;
        let pipeline = data
            .get("head_pipeline")
            .filter(|head| head.is_object())
            .map(|head| {
                let active = matches!(
                    head["status"].as_str(),
                    Some(
                        "waiting_for_resource"
                            | "preparing"
                            | "waiting_for_callback"
                            | "pending"
                            | "running"
                    )
                );
                let path = &head["detailed_status"]["details_path"];
                let project_path = path
                    .as_str()
                    .and_then(|path| path.rsplit_once("/-/pipelines/"))
                    .map(|(project, _)| project);
                json!({
                    "id":head["id"], "iid":head["iid"], "active":active,
                    "path":path, "project_path":project_path,
                    "details":{"status":head["detailed_status"]},
                })
            });
        Ok(json!({
            "id":self.row.api_id,"iid":self.row.iid,"title":self.row.title,"description":self.row.description,"state":self.state(),
            "pipeline":pipeline,
            "source_branch":self.row.source_branch,"target_branch":self.row.target_branch,"target_branch_sha":target_sha,
            "source_project_id":data["source_project_id"],"target_project_id":self.project.api_id,
            "source_branch_exists":source_tree.is_some() && self.state.revisions.is_some() && self.state.source_removed != Some(true),
            "source_branch_path":source_tree,
            "source_branch_with_namespace_link":source_tree.as_ref().map(|source| format!("<a href=\"{}\">{}</a>", escape(source), escape(&self.row.source_branch))),
            "target_branch_tree_path":target_sha.as_ref().map(|_| target_tree),
            "target_branch_commits_path":target_sha.as_ref().map(|_| target_commits),
            "merge_status":data["merge_status"],"diff_head_sha":data["sha"],"merged_commit_sha":data["merge_commit_sha"],
            "short_merged_commit_sha":data["merge_commit_sha"].as_str().map(|sha| sha.get(..8).unwrap_or(sha)),
            "merged_commit_path":data["merge_commit_sha"].as_str().map(|sha| self.branch_url(app, &self.project_path, "commit", sha)).transpose()?,
            "squash":data["squash"],"squash_on_merge":data["squash_on_merge"],
            "squash_enabled_by_default":self.project.squash_option.initial(None),
            "squash_readonly":matches!(self.project.squash_option,Policy::Never|Policy::Always),
            "default_squash_commit_message":self.row.title,
            "remove_source_branch":data["force_remove_source_branch"],
            "merge_request_widget_path":format!("{path}/widget.json"),"diffs_path":format!("{path}/diffs"),
            "api_approvals_path":format!("{approvals}/approvals"),"api_approve_path":format!("{approvals}/approve"),"api_unapprove_path":format!("{approvals}/unapprove"),
            "blob_path":{"head_path":blob("head_sha")?,"base_path":blob("base_sha")?},
        }))
    }

    fn cherry_pick_sha(&self) -> Option<&str> {
        if self.state() != "merged"
            || self.row.historical
            || self.repo.actor.is_empty()
            || self.repo.permission < Permission::Write
        {
            return None;
        }
        // A live branch may have moved or been deleted after merging.
        self.state.merge_sha.as_deref()
    }

    async fn widget(&self, app: &App) -> WebResult<Value> {
        let data = self.row.json(app, &self.project, self.state());
        let merge_allowed = !self.repo.actor.is_empty()
            && reviews::can_merge(&self.repo, &self.row.target_branch, self.repo.permission)?;
        let can_pick = self.cherry_pick_sha().is_some()
            && crate::v4::lifecycle::is_writable(
                &mut *app.db.acquire().await.map_err(internal)?,
                self.repo.id,
            )
            .await?;
        let can_remove = merge_allowed
            && self.row.source_api_id.is_none()
            && crate::protection::may_remove_source(&self.repo.path, &self.row.source_branch)
                .map_err(internal)?;
        Ok(json!({
            "merge_path":merge_allowed.then(|| format!("{}/merge",self.path)),
            "approvals_widget_type":"base",
            "ff_only_enabled":self.project.merge_method == Some(crate::merge_method::Method::Ff),
            "default_merge_commit_message":self.row.default_merge_commit_message(&self.project_path,false),
            "default_merge_commit_message_with_description":self.row.default_merge_commit_message(&self.project_path,true),
            "available_auto_merge_strategies":[],
            "current_user":{"can_remove_source_branch":can_remove,"can_cherry_pick_on_current_merge_request":can_pick},
            "squash_enabled_by_default":self.project.squash_option.initial(None),
            "squash_readonly":matches!(self.project.squash_option,Policy::Never|Policy::Always),
            "squash_on_merge":data["squash_on_merge"],
        }))
    }

    async fn data(&self, app: &App, uri: &Uri) -> WebResult<Value> {
        let serializer = url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
            .find_map(|(name, value)| (name == "serializer").then_some(value));
        if matches!(serializer.as_deref(), Some("sidebar" | "sidebar_extras")) {
            let row = self.row.json(app, &self.project, self.state());
            return Ok(json!({"assignees":row["assignees"],"reviewers":row["reviewers"]}));
        }
        if serializer.as_deref() == Some("basic") {
            let row = self.row.json(app, &self.project, self.state());
            let cached = self.cached_widget(app).await?;
            return Ok(json!({
                "title":self.row.title,"title_html":escape(&self.row.title),"state":self.state(),
                "assignees":row["assignees"],"reviewers":row["reviewers"],"milestone":row["milestone"],
                "merge_status":cached["merge_status"],"source_branch_exists":cached["source_branch_exists"],
            }));
        }
        self.widget_seed(app).await
    }

    async fn discussions(&self, app: &App, uri: &Uri) -> WebResult<Response> {
        let query = axum::extract::Query::<DiscussionQuery>::try_from_uri(uri)
            .map_err(|_| bad_request("Invalid discussion pagination"))?
            .0;
        let page_size = query.per_page.unwrap_or(50);
        if !(1..=200).contains(&page_size) {
            return Err(bad_request("per_page must be between 1 and 200"));
        }
        let cursor = query
            .cursor
            .as_deref()
            .map(decode_discussion_cursor)
            .transpose()?;
        let mut db = issues::snapshot(&app.db).await?;
        let (items, next) = discussions::review_page_after(
            &mut db,
            self.row.id,
            self.project.api_id,
            self.row.iid,
            page_size,
            cursor,
        )
        .await?;
        db.commit().await.map_err(internal)?;
        let items = items
            .into_iter()
            .map(|item| self.discussion(app, item))
            .collect::<Vec<_>>();
        let mut response = crate::v4::json::response(&items)?;
        if let Some(next) = next {
            let cursor = URL_SAFE_NO_PAD.encode(serde_json::to_vec(&next).map_err(internal)?);
            response
                .headers_mut()
                .insert("x-next-page-cursor", cursor.parse().map_err(internal)?);
        }
        Ok(response)
    }

    fn discussion(&self, app: &App, item: discussions::Discussion) -> Value {
        let discussion = format!("{}/discussions/{}", self.path, item.id);
        let notes = item
            .notes
            .into_iter()
            .map(|note| self.note(app, note, &item.id))
            .collect::<Vec<_>>();
        let first = &notes[0];
        json!({
            "id":item.id,"reply_id":item.id,"project_id":self.project.api_id,
            "individual_note":item.individual_note,"diff_discussion":first["position"].is_object(),"expanded":true,
            "for_commit":false,"resolvable":first["resolvable"],"resolved":first["resolved"],
            "resolved_by":first["resolved_by"],"resolved_at":first["resolved_at"],
            "discussion_path":discussion,"resolve_path":format!("{discussion}/resolve"),"notes":notes,
        })
    }

    async fn diff_metadata(&self, app: &App) -> WebResult<Value> {
        let patch = review_changes::review_diff(app, &self.repo, self.row.id, &self.state).await?;
        let (files, count) = review_changes::diff_page(
            &patch,
            &crate::v4::Page {
                number: 1,
                size: 100,
            },
            false,
        )?;
        let mut added = 0;
        let mut removed = 0;
        let mut changed_files = Vec::with_capacity(files.len());
        for file in files {
            let additions = file
                .diff
                .lines()
                .filter(|line| line.starts_with('+'))
                .count();
            let deletions = file
                .diff
                .lines()
                .filter(|line| line.starts_with('-'))
                .count();
            added += additions;
            removed += deletions;
            changed_files.push(changes::file_metadata(&file));
        }
        let can_merge = !self.repo.actor.is_empty()
            && reviews::can_merge(&self.repo, &self.row.target_branch, self.repo.permission)?;
        let detailed = reviews::mergeability_for(app, &self.repo, self.row.id)
            .await?
            .0
            .detailed_status();
        let path = &self.path;
        let refs = self.state.revisions.as_ref();
        let definition_path_prefix = refs
            .map(|refs| self.branch_url(app, &self.project_path, "blob", &refs.head))
            .transpose()?;
        Ok(json!({
            "real_size":count.to_string(),"size":changed_files.len(),"diff_files":changed_files,"branch_name":self.row.source_branch,
            "target_branch_name":self.row.target_branch,"project_path":self.project_path,"project_name":self.project.display_name,
            "latest_diff": true,"latest_version_path":format!("{path}/diffs"),"plain_diff_path":format!("{path}.diff"),
            "email_patch_path":format!("{path}.patch"),"definition_path_prefix":definition_path_prefix,
            "added_lines": added,"removed_lines":removed,"render_overflow_warning": count > 100,
            "can_merge":can_merge,"has_conflicts":detailed=="conflict",
        }))
    }

    async fn environment_status(&self, app: &App) -> WebResult<Vec<Value>> {
        let Some(revisions) = self.state.revisions.as_ref() else {
            return Ok(Vec::new());
        };
        let mut projects = crate::v4::merge_requests::pipeline_projects(
            app,
            &self.repo.actor,
            &self.project,
            &self.row,
        )
        .await?;
        projects.retain(|project| {
            project.code_visible() && environments::permission(project, Permission::Read).is_ok()
        });
        let Some((project_id, pipeline_id, _)) = crate::v4::merge_requests::find_head_pipeline(
            app,
            &projects,
            &self.row,
            &revisions.head,
        )
        .await?
        else {
            return Ok(Vec::new());
        };
        let Some(project) = projects.iter().find(|project| project.id == project_id) else {
            return Ok(Vec::new());
        };
        let project_path = format!("{}/{}", project.owner, project.name);
        let path = stock_shell::with_path(&app.origin, project_path.split('/'))?;
        sqlx::query_scalar(
            "WITH RECURSIVE descendants(id) AS (
                SELECT $2::bigint
                UNION
                SELECT j.downstream_pipeline_id FROM ci_jobs j JOIN descendants p ON p.id=j.pipeline_id
                JOIN ci_pipelines c ON c.id=j.downstream_pipeline_id AND c.project_id=$1
             ), selected AS (
                SELECT DISTINCT j.environment_id FROM ci_jobs j JOIN descendants p ON p.id=j.pipeline_id
                 WHERE j.environment_id IS NOT NULL AND NOT j.retried
             )
             SELECT jsonb_build_object('id',e.id,'name',e.name,'status',d.status,
                       'url',$4||'/-/environments/'||e.id,'external_url',e.external_url,
                       'external_url_formatted',e.external_url,'deployed_at',d.finished_at,
                       'environment_available',e.state='available')
             FROM selected JOIN ci_environments e ON e.id=selected.environment_id AND e.project_id=$1
             LEFT JOIN LATERAL (
                 SELECT status,finished_at FROM ci_deployment_details
                   WHERE environment_id=e.id AND sha=$3 ORDER BY iid DESC LIMIT 1
             ) d ON true ORDER BY e.id LIMIT 100",
        )
        .bind(project_id)
        .bind(pipeline_id)
        .bind(&revisions.head)
        .bind(path.path())
        .fetch_all(&app.db)
        .await
        .map_err(internal)
    }

    fn note(&self, app: &App, mut note: Value, discussion: &str) -> Value {
        let id = note["id"].as_i64().unwrap_or_default();
        let author_id = note["author"]["id"].as_i64();
        let username = note["author"]["username"]
            .as_str()
            .unwrap_or_default()
            .to_owned();
        if let Some(author_id) = author_id {
            note["author"] = profiles::basic(app, author_id, &username);
            note["author"]["path"] = note["author"]["web_url"].clone();
        }
        let body = note["body"].as_str().unwrap_or_default().to_owned();
        let resolvable = note["resolvable"].as_bool().unwrap_or_default();
        let can_edit = !self.repo.actor.is_empty()
            && (self.repo.actor == username || self.repo.permission >= Permission::Maintain);
        let can_resolve = resolvable
            && !self.repo.actor.is_empty()
            && (self.repo.permission >= Permission::Write || self.row.author == self.repo.actor);
        note["note_html"] = json!(self.render_markdown(&body));
        note["note"] = json!(body);
        note["id"] = json!(id.to_string());
        note["discussion_id"] = json!(discussion);
        note["is_noteable_author"] = json!(self.row.author == username);
        note["noteable_note_url"] = json!(format!("{}#note_{id}", self.path));
        note["path"] = json!(format!("/{}/notes/{id}", self.project_path));
        note["resolved"] = json!(note["resolved"].as_bool().unwrap_or_default());
        note["current_user"] = json!({"can_edit":can_edit,"can_award_emoji":false,"can_resolve":can_resolve,"can_resolve_discussion":can_resolve});
        if can_resolve {
            note["resolve_path"] = json!(format!("{}/discussions/{discussion}/resolve", self.path));
        }
        note
    }

    async fn commits(&self, app: &App, uri: &Uri) -> WebResult<Value> {
        let axum::extract::Query(pagination) =
            axum::extract::Query::<Pagination>::try_from_uri(uri)
                .map_err(|_| bad_request("Invalid commit pagination"))?;
        let page = pagination.validate()?;
        let (commits, total) =
            review_changes::commit_rows(app, &self.repo, self.row.id, &self.state, &page).await?;
        let next =
            (page.offset() + (commits.len() as u64) < total).then_some(u64::from(page.number) + 1);
        if commits.is_empty() {
            return Ok(
                json!({"count":total,"next_page":next,"html":"<h3>There are no commits yet</h3>"}),
            );
        }
        let source = self.source(app).await?;
        let mut html = String::from("<ol class=\"list-unstyled\" id=\"commits-list\">");
        let mut previous_day = String::new();
        for commit in commits {
            let sha = commit["id"]
                .as_str()
                .ok_or_else(|| internal("missing commit ID"))?;
            let short = escape(sha.get(..8).unwrap_or(sha));
            let title = escape(commit["title"].as_str().unwrap_or_default());
            let author = escape(commit["author_name"].as_str().unwrap_or_default());
            let timestamp = commit["authored_date"]
                .as_str()
                .and_then(|date| DateTime::parse_from_rfc3339(date).ok());
            let date = timestamp
                .as_ref()
                .map(|date| date.format("%Y-%m-%d").to_string())
                .unwrap_or_default();
            if date != previous_day {
                let display = timestamp
                    .as_ref()
                    .map(|date| date.format("%b %-d, %Y").to_string())
                    .unwrap_or_default();
                write!(html,"<li class=\"js-commit-header gl-mt-3 gl-py-2\" data-day=\"{date}\"><span class=\"day !gl-font-bold\">{display}</span></li>")
                    .expect("writing to String cannot fail");
                previous_day = date;
            }
            let link = source
                .as_ref()
                .map(|path| self.branch_url(app, path, "commit", sha))
                .transpose()?;
            let message = if let Some(link) = link {
                format!(
                    "<a class=\"commit-row-message item-title\" href=\"{}\">{title}</a>",
                    escape(&link)
                )
            } else {
                format!("<span class=\"commit-row-message item-title\">{title}</span>")
            };
            let time = timestamp
                .map(|date| {
                    format!(
                        "<time class=\"js-timeago\" datetime=\"{}\">{}</time>",
                        date.to_rfc3339(),
                        date.format("%b %-d, %Y")
                    )
                })
                .unwrap_or_default();
            write!(
                html,
                r#"<li class="gl-border-t"><ul class="content-list commit-list flex-list">
              <li class="commit !gl-flex-row" id="commit-{short}">
                <div class="commit-detail flex-list gl-flex gl-grow">
                  <div class="commit-content" data-testid="commit-content">
                    {message}<div class="committer gl-text-sm">{author} authored {time}</div>
                  </div><span class="gl-font-monospace">{short}</span>
                </div>
              </li>
            </ul></li>"#
            )
            .expect("writing to String cannot fail");
        }
        html.push_str("</ol>");
        if let Some(next) = next {
            write!(html, "<button class=\"gl-button btn btn-default js-load-more-commits\" type=\"button\" data-next-page=\"{next}\">Load more</button>")
                .expect("writing to String cannot fail");
        }
        Ok(json!({"count":total,"next_page":next,"html":html}))
    }

    async fn overview(
        &self,
        app: &App,
        headers: &HeaderMap,
        active_action: &str,
        uri: &Uri,
    ) -> WebResult<Response> {
        let source = self.source(app).await?;
        let path = &self.path;
        let project_path = escape(&self.project_path);
        let title = escape(&self.row.title);
        let project_id = self.project.api_id;
        let review_id = self.row.api_id;
        let iid = self.row.iid;
        let status = self.state();
        let (archived, writable, author_name): (bool, bool, String) = sqlx::query_as(
            "SELECT p.archived, NOT p.archived AND p.deletion_marked_at IS NULL
                AND NOT forge_group_pending_deletion(p.namespace_id),
                coalesce(a.display_name,a.username)
             FROM forge_projects p JOIN accounts a ON a.api_id=$2 WHERE p.id=$1",
        )
        .bind(self.project.id)
        .bind(self.row.author_id)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
        let editable = writable
            && !self.row.historical
            && !self.repo.actor.is_empty()
            && reviews::may_edit_as(
                &self.repo,
                &self.row.author,
                self.row.source_api_id.is_some(),
            );
        let can_award_emoji = writable && !self.repo.actor.is_empty();
        let rendered = markdown::render_gfm_with_uploads(
            app,
            &self.repo.actor,
            Some(&self.project),
            &self.row.description,
            self.tracker.as_ref(),
            Some(markdown::Uploads::Project(self.project.api_id)),
        )
        .await?;
        let description = description_html(&self.row.description, &rendered, editable);
        let author = escape(&self.row.author);
        let author_name = escape(&author_name);
        let source_branch = escape(&self.row.source_branch);
        let target_branch = escape(&self.row.target_branch);
        let target_url =
            escape(&self.branch_url(app, &self.project_path, "tree", &self.row.target_branch)?);
        let source_url = source
            .as_ref()
            .map(|name| self.branch_url(app, name, "tree", &self.row.source_branch))
            .transpose()?
            .map(|url| format!(r#" href="{}""#, escape(&url)))
            .unwrap_or_default();
        let created = self.row.created_at;
        let created_title = created.format("%b %-d, %Y %-I:%M%P");
        let created_date = created.format("%b %-d, %Y");
        let created_at = created.to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let note_count: i64 =
            sqlx::query_scalar("SELECT count(*) FROM review_comments WHERE review_id=$1")
                .bind(self.row.id)
                .fetch_one(&app.db)
                .await
                .map_err(internal)?;
        let show_pipelines = ci_visibility::stored(&app.db, &self.project)
            .await?
            .is_none_or(|settings| settings.builds_access_level != ci_visibility::Level::Disabled);
        let show_reports = show_pipelines
            && app
                .stock_ce_assets
                .as_ref()
                .is_some_and(|assets| assets.contains(REPORTS_ENTRY));
        if active_action == "reports" && !show_reports {
            return Err(missing());
        }
        let pipeline_count = if show_pipelines {
            let projects = crate::v4::merge_requests::pipeline_projects(
                app,
                &self.repo.actor,
                &self.project,
                &self.row,
            )
            .await?;
            let ids = projects
                .iter()
                .map(|project| project.id)
                .collect::<Vec<_>>();
            let head = self.state.revisions.as_ref().map(|refs| refs.head.as_str());
            self.row.pipeline_count(&app.db, &ids, head).await?
        } else {
            0
        };
        let candidate_tabs = [
            (
                "notes",
                "show",
                "Overview",
                path.clone(),
                "js-discussions-count",
                json!(note_count),
            ),
            (
                "commits",
                "commits",
                "Commits",
                format!("{path}/commits"),
                "js-commits-count",
                json!("-"),
            ),
            (
                "pipelines",
                "pipelines",
                "Pipelines",
                format!("{path}/pipelines"),
                "js-pipelines-mr-count",
                json!(pipeline_count),
            ),
            (
                "reports",
                "reports",
                "Reports",
                format!("{path}/reports"),
                "js-reports-tab-count",
                json!("-"),
            ),
            (
                "diffs",
                "diffs",
                "Changes",
                format!("{path}/diffs"),
                "js-changes-tab-count",
                json!("-"),
            ),
        ];
        let visible_tabs = candidate_tabs.iter().filter(|(tab, ..)| match *tab {
            "pipelines" => show_pipelines,
            "reports" => show_reports,
            _ => true,
        });
        let tabs_data = visible_tabs
            .clone()
            .map(|(_, action, label, href, _, count)| json!([action, label, href, count]))
            .collect::<Vec<_>>();
        let sticky_header = escape(&json!({
            "iid":iid,"projectPath":self.project_path,"sourceProjectPath":source,"title":title,"tabs":tabs_data,
            "defaultBranchName":self.project.default_branch,"isDraft":self.row.draft,"imported":self.row.historical,
            "blocksMerge":self.project.require_resolved_discussions,
        }).to_string());
        let native_changes = changes::enabled(app);
        let native_pipelines = show_pipelines && pipelines::enabled(app);
        let tabs = visible_tabs.map(|(tab, action, label, href, class, count)| {
            let active = if *action == active_action { " active" } else { "" };
            let current = if *action == active_action { r#" aria-current="page""# } else { "" };
            let toggle = if matches!(*action,"show"|"commits"|"reports") || native_changes && *action == "diffs" || native_pipelines && *action == "pipelines" {
                r#" data-toggle="tabvue""#
            } else {
                ""
            };
            let count = count.as_str().map_or_else(|| count.to_string(), str::to_owned);
            let link_extra = if *tab == "diffs" {
                format!(r#" data-gid="gid://gitlab/MergeRequest/{review_id}" data-preparing="false""#)
            } else { String::new() };
            let (class_extra, id) = if *tab == "diffs" {
                (" js-diffs-tab", r#" id="diffs-tab""#)
            } else {
                ("", "")
            };
            format!(r##"<li class="{tab}-tab{active}{class_extra}"{id} data-testid="{tab}-tab"><a href="{}" data-action="{action}" data-target="#{tab}"{toggle}{current}>{label} <span class="gl-badge badge badge-pill badge-neutral"><span class="gl-badge-content"><span class="{class}"{link_extra}>{}</span></span></span></a></li>"##,escape(href),escape(&count))
        }).collect::<String>();
        let note_poll_path = format!(
            "/{}/noteable/merge_request/{review_id}/notes",
            self.project_path
        );
        let notes_data = escape(&json!({
            "noteableType":"merge_request","noteableId":review_id,"projectId":project_id,
            "discussionsPath":format!("{path}/discussions.json"),"notesPath":note_poll_path,
            "lastFetchedAt":Utc::now().timestamp_micros(),"prerenderedNotesCount":note_count,"notesFilter":0,
            "registerPath":"/users/sign_up?redirect_to_referer=yes","newSessionPath":"/users/sign_in?redirect_to_referer=yes",
            "draftsPath":format!("{path}/drafts"),"draftsPublishPath":format!("{path}/drafts/publish"),
            "draftsDiscardPath":format!("{path}/drafts/discard"),
        }).to_string());
        let metadata_url = escape(&format!(
            "{path}/diffs_metadata.json?diff_head=true&view=inline&w=0"
        ));
        let noteable_data = escape(&json!({
            "id":review_id,"iid":iid,"description":self.row.description,"title":self.row.title,"state":status,
            "source_branch":self.row.source_branch,"target_branch":self.row.target_branch,
            "diff_head_sha":self.state.revisions.as_ref().map(|refs|&refs.head),"project_id":project_id,
            "create_note_path":format!("/{}/notes?target_id={review_id}&target_type=merge_request",self.project_path),
            "preview_note_path":format!("/{}/-/preview_markdown?target_id={iid}&target_type=MergeRequest",self.project_path),
            "is_project_archived":archived,
            "current_user":{"can_create_note":!archived && !self.repo.actor.is_empty(),"can_update":false,"can_create_confidential_note":false},
        }).to_string());
        let current_user = if self.repo.actor.is_empty() {
            Value::Null
        } else {
            let (id, name): (i64, String) = sqlx::query_as(
                "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1",
            )
            .bind(&self.repo.actor)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
            let mut profile = profiles::basic(app, id, &self.repo.actor);
            profile["name"] = json!(name);
            profile["path"] = profile["web_url"].clone();
            profile["user_preference"] = json!({"issue_notes_filter":0,"merge_request_notes_filter":0,
                "notes_filters":{"Show all activity":0,"Show comments only":1,"Show history only":2},"default_notes_filter":0});
            profile
        };
        let can_assign = editable && self.repo.permission >= crate::access::Permission::Write;
        let sidebar_options = json!({
            "endpoint":format!("{path}.json?serializer=sidebar_extras"),
            "editable":can_assign.to_string(),"currentUser":current_user,"rootPath":"/","fullPath":self.project_path,
            "iid":iid,"id":review_id,"issuableType":"merge_request",
            "canCreateTimelogs":can_assign,"timeTrackingLimitToHours":false,
        })
        .to_string()
        .replace('<', "\\u003c");
        let current_user = escape(&current_user.to_string());
        let filter = escape(
            &json!({"Show all activity":0,"Show comments only":1,"Show history only":2})
                .to_string(),
        );
        let pick_modal = self
            .cherry_pick_sha()
            .filter(|_| writable)
            .map(|sha| super::stock_commit::change::modals(&self.project, sha, true))
            .unwrap_or_default();
        let widget = self.widget_seed(app).await?;
        // The CE title component portals Code into the existing panel header.
        // Only offer checkout and downloads for a readable source project.
        let checkout = if let (Some(source), Some(clone)) = (
            widget["source_project_full_path"].as_str(),
            widget["source_project_default_url"].as_str(),
        ) {
            format!(
                r#"<div id="js-check-out-modal" data-is-fork="{}" data-source-branch="{}"
                    data-source-project-path="{}" data-source-project-default-url="{}"
                    data-reviewing-docs-path="/help/user/project/merge_requests/merge_request_troubleshooting.md#check-out-merge-requests-locally-through-the-head-ref"></div>"#,
                source != self.project_path,
                escape(&self.row.source_branch),
                escape(source.rsplit('/').next().unwrap_or(source)),
                escape(clone),
            )
        } else {
            String::new()
        };
        let dropdown = if checkout.is_empty() {
            String::new()
        } else {
            escape(
                &json!({
                    "patches_path": widget["email_patches_path"],
                    "plain_diff_path": widget["plain_diff_path"],
                })
                .to_string(),
            )
        };
        let signed_in = !self.repo.actor.is_empty();
        let can_edit = editable && status == "opened";
        let actions = escape(&json!({
            "mr":{"iid":iid,"target_project_id":project_id,"draft":self.row.draft},
            "url":path,"open":status=="opened","is_merged":status=="merged",
            "source_project_missing":widget["source_project_full_path"].is_null(),
            "can_update_merge_request":editable,"is_current_user":self.repo.actor==self.row.author,
            "clipboard_text":format!("{}!{iid}",self.project_path),"show_lock":false,
        }).to_string());
        let path = escape(path);
        // CE projects/merge_requests/{_mr_title,_mr_box,_page}.html.haml.
        let body = format!(
            r##"
<div class="merge-request" data-mr-action="{action}" data-project-path="{project_path}" data-url="{path}.json">
  <div class="detail-page-header gl-flex gl-pt-3 gl-gap-3 gl-flex-wrap gl-mb-3 @sm/panel:gl-flex-nowrap @sm/panel:gl-mb-0 is-merge-request">
    <h1 class="title gl-heading-1 gl-self-center gl-mb-0 gl-flex-1 gl-wrap-anywhere" data-testid="title-content">{title}</h1>
    <div class="gl-flex gl-flex-row gl-gap-3 gl-w-full js-issuable-actions @sm/panel:gl-w-auto">
      {checkout}
      <div class="js-mr-title-actions" data-project-path="{project_path}" data-iid="{iid}" data-id="{review_id}"
        data-can-update="{can_edit}" data-edit-path="{path}/edit" data-is-signed-in="{signed_in}"
        data-code-dropdown="{dropdown}" data-more-dropdown="{actions}"></div>
      <button class="gl-button btn btn-md btn-default btn-icon gl-h-fit gutter-toggle js-sidebar-toggle @lg/panel:!gl-hidden" type="button">
        <svg class="s16 gl-icon gl-button-icon" data-testid="chevron-double-lg-left-icon"><use href="{icons}#chevron-double-lg-left"></use></svg>
        <span class="gl-button-text"><span class="gl-sr-only">Expand sidebar</span></span>
      </button>
    </div>
  </div>
  <div id="js-review-drawer" data-new-comment-template-paths="[]" data-diffs-path="{path}/diffs"></div>
  <script class="js-sidebar-options" type="application/json">{sidebar_options}</script>
  <div id="js-merge-sticky-header" data-data="{sticky_header}"></div>
  <div class="merge-request-details issuable-details" data-id="{project_id}">
    <div class="merge-request-sticky-header-wrapper js-merge-request-sticky-header-wrapper">
      <div class="merge-request-sticky-header gl-border-b">
        <div class="detail-page-description gl-pt-2 gl-pb-4 gl-flex gl-items-baseline gl-text-subtle gl-relative gl-whitespace-nowrap gl-flex-wrap is-merge-request @md/panel:gl-flex-nowrap">
          <div class="js-mr-header" data-hidden="false" data-project-path="{project_path}" data-iid="{iid}" data-state="{status}" data-is-draft="{draft}" data-imported="{imported}"></div>
          <a class="gl-my-0 gl-ml-1 gl-mr-2 gl-hidden gl-overflow-hidden gl-text-ellipsis gl-whitespace-nowrap gl-font-bold gl-text-default merge-request-sticky-title gl-flex-shrink-0" aria-hidden="true" href="#top">{title}</a>
          <div class="merge-request-author-container"><a class="author-link gl-text-link gl-font-bold gl-mr-2 js-user-link" data-user-id="{author_id}" data-username="{author}" data-name="{author_name}" data-testid="author-link" href="/{author}"><span class="author">{author_name}</span></a>requested to merge </div>
          <a title="{source_branch}" class="ref-container gl-inline-block gl-truncate gl-ml-2 gl-flex-[0_999_auto] !gl-min-w-[6ch]"{source_url}>{source_branch}</a>
          <button class="gl-button btn btn-icon btn-sm btn-default btn-default-tertiary gl-inline-block gl-mx-1 js-source-branch-copy" title="Copy branch name &lt;kbd class='flat gl-ml-2' aria-hidden=true&gt;b&lt;/kbd&gt;" aria-keyshortcuts="b" aria-label="Copy branch name" aria-live="polite" data-toggle="tooltip" data-placement="bottom" data-container="body" data-html="true" data-clipboard-text="{source_branch}" type="button"><svg class="s16 gl-icon gl-button-icon" data-testid="copy-to-clipboard-icon"><use href="{icons}#copy-to-clipboard"></use></svg></button>
          into <a title="{target_branch}" class="ref-container gl-inline-block gl-truncate gl-flex-initial gl-mx-2" href="{target_url}">{target_branch}</a>
          <time class="js-timeago gl-inline-block" title="{created_title}" datetime="{created_at}" tabindex="0" aria-label="{created_title}" data-toggle="tooltip" data-placement="top" data-container="body">{created_date}</time>
        </div>
        <div class="merge-request-tabs-container gl-flex gl-justify-between gl-relative gl-gap-2 is-merge-request js-tabs-affix">
          <ul class="merge-request-tabs nav-tabs nav nav-links gl-flex gl-flex-nowrap gl-m-0 gl-p-0 gl-border-0 gl-w-full">{tabs}</ul>
          <div class="merge-request-tabs-actions gl-flex gl-flex-wrap gl-items-center gl-gap-3">
            <div id="js-vue-discussion-counter" data-blocks-merge="{blocks_merge}"></div>
            <div id="js-submit-review-button"></div>
          </div>
        </div>
      </div>
    </div>
    <div class="tab-content" id="diff-notes-app">
      <div id="js-diff-file-finder"></div>
      <div id="notes" class="tab-pane notes voting_notes{notes_active}">
        <div class="merge-request-overview">
          <section class="issuable-discussion js-vue-notes-event">
            <div class="detail-page-description gl-pb-0">{description}</div>
            <div class="emoji-block emoji-list-container js-noteable-awards">
              <div class="gl-flex gl-flex-wrap gl-justify-between gl-pt-3">
                <div id="js-vue-awards-block" data-path="/api/v4/projects/{project_id}/merge_requests/{iid}/award_emoji"
                     data-can-award-emoji="{can_award_emoji}" data-show-default-award-emojis="true"></div>
              </div>
            </div>
            <h2 id="merge-request-widgets-heading" class="gl-sr-only">Merge request reports</h2>
            <div id="js-vue-mr-widget" class="mr-widget" role="region" aria-labelledby="merge-request-widgets-heading"></div>
            <div id="js-vue-mr-discussions" data-archived="{archived}" data-notes-data="{notes_data}" data-noteable-data="{noteable_data}" data-endpoint-metadata="{metadata_url}"
                 data-noteable-type="MergeRequest" data-target-type="merge_request" data-current-user-data="{current_user}"
                 data-notes-filter-value="0" data-notes-filters="{filter}" data-new-comment-template-paths="[]"></div>
          </section>
          <aside class="right-sidebar js-right-sidebar right-sidebar-merge-requests right-sidebar-expanded right-sidebar-collapsed" aria-live="polite" aria-label="merge_request"
                 data-testid="issuable-sidebar" data-auto-collapse="true" data-always-show-toggle="true" data-signed-in="{signed_in}" data-issuable-type="merge_request">
            <div class="issuable-sidebar is-merge-request">
              <div class="issuable-sidebar-header @md/panel:gl-flex @lg/panel:!gl-hidden gl-justify-end">
                <button class="gutter-toggle gl-float-right js-sidebar-toggle gl-button btn btn-default" type="button" aria-label="Toggle sidebar" title="Expand sidebar">
                  <span class="js-sidebar-toggle-container gl-button-text" data-is-expanded="false">
                    <svg class="gl-icon s16 js-sidebar-expand" aria-hidden="true"><use href="{icons}#chevron-double-lg-left"></use></svg>
                    <svg class="gl-icon s16 js-sidebar-collapse hidden" aria-hidden="true"><use href="{icons}#chevron-double-lg-right"></use></svg>
                  </span>
                </button>
              </div>
              <div class="issuable-context-form inline-update js-issuable-update !gl-pr-2">
                <div class="block assignee" data-testid="assignee-block-container"><div class="js-sidebar-assignees-root" data-field="merge_request" data-max-assignees="1"></div></div>
                <div class="block reviewer" data-testid="reviewers-block-container"><div class="js-sidebar-reviewers-root" data-field="merge_request" data-signed-in="{signed_in}"></div></div>
                <div class="js-sidebar-labels-widget-root" data-allow-label-create="false" data-allow-scoped-labels="false" data-can-edit="{can_assign}" data-iid="{iid}"
                     data-issuable-type="merge_request" data-labels-manage-path="/{project_path}/-/labels" data-project-issues-path="/{project_path}/-/merge_requests" data-project-path="{project_path}"></div>
                <div class="block milestone" data-testid="sidebar-milestones"><div class="js-sidebar-milestone-widget-root" data-can-edit="{can_assign}" data-project-path="{project_path}" data-iid="{iid}"></div></div>
                <div class="block related-work-items" data-testid="related-work-items-container"><div class="js-sidebar-related-work-items-root"></div></div>
                <div class="js-sidebar-time-tracking-root block"></div>
                <div class="js-sidebar-participants-widget-root"></div>
              </div>
            </div>
          </aside>
        </div>
      </div>
      <div id="commits" class="tab-pane commits{commits_active}"></div>
      <div id="pipelines" class="tab-pane pipelines{pipelines_active}">{pipelines}</div>
      {reports}
      <div id="diffs" class="tab-pane diffs{changes_active}">{changes}</div>
    </div>
    <div class="mr-loading-status"><div class="loading hide" role="status" aria-label="Loading"></div></div>
  </div>
</div>
<div id="js-reviewer-drawer-portal"></div>
{pick_modal}
"##,
            author_id = self.row.author_id,
            draft = self.row.draft,
            imported = self.row.historical,
            blocks_merge = self.project.require_resolved_discussions,
            icons = stock_shell::SPRITE_ICONS,
            action = active_action,
            notes_active = if active_action == "show" {
                " active"
            } else {
                ""
            },
            commits_active = if active_action == "commits" {
                " active"
            } else {
                ""
            },
            pipelines_active = if active_action == "pipelines" {
                " active"
            } else {
                ""
            },
            pipelines = if native_pipelines {
                pipelines::mount(self)
            } else {
                String::new()
            },
            reports = if show_reports {
                let active = if active_action == "reports" {
                    " active"
                } else {
                    ""
                };
                format!(
                    r#"<div id="reports" class="tab-pane reports{active}"><div id="js-reports-tab" data-base-path="{}/reports" data-project-path="{}" data-iid="{iid}"></div></div>"#,
                    escape(&path),
                    escape(&self.project_path)
                )
            } else {
                String::new()
            },
            changes_active = if active_action == "diffs" {
                " active"
            } else {
                ""
            },
            changes = if native_changes {
                changes::mount(self, writable, changes::DiffOptions::from_uri(uri))
            } else {
                String::new()
            },
        );
        let lang = page_locale(headers);
        let section = if lang == "ru" {
            "Запросы на слияние"
        } else {
            "Merge requests"
        };
        // CE marks the initial tab as loaded before the first click. A deep link
        // must therefore mount Reports through its own entry point.
        let report_assets;
        let (assets, page_id) = if active_action == "reports" {
            report_assets = ASSETS.replace(ENTRY, REPORTS_ENTRY);
            (report_assets.as_str(), "projects:merge_requests:reports")
        } else {
            (ASSETS, "projects:merge_requests:show")
        };
        stock_shell::render(
            app,
            &self.project,
            &self.repo.actor,
            stock_shell::Page {
                lang,
                active: "project_merge_request_list",
                body: &body,
                assets,
                id: page_id,
                type_id: &iid.to_string(),
                title: &format!(
                    "{} (!{iid}) · {section} · {} / {}",
                    self.row.title, self.project.namespace_full_name, self.project.display_name
                ),
                reference: None,
                globals: Some(json!({"mrWidgetData":widget})),
            },
        )
        .await
    }
}

#[derive(Deserialize)]
struct DiscussionQuery {
    per_page: Option<i64>,
    cursor: Option<String>,
}

fn decode_discussion_cursor(cursor: &str) -> WebResult<(Option<DateTime<Utc>>, i64)> {
    let invalid = || bad_request("Invalid discussion cursor");
    if cursor.len() > 128 {
        return Err(invalid());
    }
    let bytes = URL_SAFE_NO_PAD.decode(cursor).map_err(|_| invalid())?;
    let key: (Option<DateTime<Utc>>, i64) =
        serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    if key.1 <= 0 {
        return Err(invalid());
    }
    Ok(key)
}

pub(crate) async fn route(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    iid: i64,
    action: Read,
    uri: &Uri,
) -> WebResult<Response> {
    let view = View::load(app, headers, path, iid).await?;
    match action {
        Read::Overview => view.overview(app, headers, "show", uri).await,
        Read::Commits => view.overview(app, headers, "commits", uri).await,
        Read::Pipelines => view.overview(app, headers, "pipelines", uri).await,
        Read::Reports => view.overview(app, headers, "reports", uri).await,
        Read::CommitData => crate::v4::json::response(&view.commits(app, uri).await?),
        Read::Discussions => view.discussions(app, uri).await,
        Read::Data => crate::v4::json::response(&view.data(app, uri).await?),
        Read::Widget => crate::v4::json::response(&view.widget(app).await?),
        Read::CachedWidget => crate::v4::json::response(&view.cached_widget(app).await?),
        Read::DiffMetadata => crate::v4::json::response(&view.diff_metadata(app).await?),
        Read::Changes => view.overview(app, headers, "diffs", uri).await,
        Read::ChangesFiles => crate::v4::json::response(&view.changes_files(app).await?),
        Read::ChangesStats => crate::v4::json::response(&view.changes_stats(app).await?),
        Read::ChangesStream => view.changes_html(app, uri, false).await,
        Read::ChangesFile => view.changes_html(app, uri, true).await,
        Read::Environments => crate::v4::json::response(&view.environment_status(app).await?),
    }
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/-/autocomplete/users.json", get(form::users))
        .route("/{owner}/{project}/-/labels.json", get(form::bulk::labels))
        .route(
            "/{owner}/{project}/noteable/merge_request/{id}/notes",
            get(note_updates),
        )
        .route(
            "/{owner}/{project}/notes",
            axum::routing::post(notes::create),
        )
        .route(
            "/{owner}/{project}/notes/{id}",
            axum::routing::put(notes::update).delete(notes::destroy),
        )
        .route(
            "/{owner}/{project}/-/preview_markdown",
            axum::routing::post(notes::preview),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/discussions/{id}/resolve",
            axum::routing::post(notes::resolve).delete(notes::unresolve),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/drafts",
            get(drafts::list).post(drafts::create),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/drafts/{id}",
            axum::routing::put(drafts::update).delete(drafts::destroy),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/drafts/discard",
            axum::routing::delete(drafts::discard),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/drafts/publish",
            axum::routing::post(drafts::publish),
        )
        .route(
            "/{owner}/{project}/-/merge_requests/{iid}/merge",
            axum::routing::post(merge),
        )
}

#[derive(Deserialize)]
struct Merge {
    sha: String,
    commit_message: Option<String>,
    squash: Option<bool>,
    squash_commit_message: Option<String>,
    should_remove_source_branch: Option<bool>,
    auto_merge_strategy: Option<String>,
}

async fn merge(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, iid)): Path<(String, String, i64)>,
    Json(input): Json<Merge>,
) -> WebResult<Response> {
    if !enabled(&app) || iid < 1 {
        return Err(missing());
    }
    if input.auto_merge_strategy.is_some() {
        return Err(bad_request("Automatic merge is unavailable"));
    }
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let view = View::load(&app, &headers, &format!("{owner}/{project}"), iid).await?;
    if view.repo.actor != actor {
        return Err(missing());
    }
    let revisions = view
        .state
        .revisions
        .ok_or(WebError(StatusCode::CONFLICT, "A merge branch is missing"))?;
    if revisions.head != input.sha {
        return Err(WebError(
            StatusCode::CONFLICT,
            "The merge request head changed",
        ));
    }
    let expected = reviews::MergeRequest {
        observed_target: Some(view.row.target_branch),
        reviewed: revisions,
        strategy: None,
        squash: input.squash,
        squash_commit_message: input.squash_commit_message,
        merge_commit_message: input.commit_message,
        should_remove_source_branch: input.should_remove_source_branch,
    };
    match reviews::merge_for(&app, &view.repo, view.row.id, expected, &digest).await {
        Ok(_) => crate::v4::json::response(&json!({"status":"success"})),
        Err(WebError(StatusCode::CONFLICT, message)) => {
            crate::v4::json::response(&json!({"status":"failed","merge_error":message}))
        }
        Err(error) => Err(error),
    }
}

async fn note_updates(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, api_id)): Path<(String, String, i64)>,
) -> WebResult<Response> {
    if !enabled(&app) {
        return Err(missing());
    }
    let from = headers
        .get("x-last-fetched-at")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<i64>().ok())
        .and_then(|micros| DateTime::<Utc>::from_timestamp_micros(micros.saturating_sub(5_000_000)))
        .ok_or_else(|| bad_request("Valid X-Last-Fetched-At header is required"))?;
    let view = View::load_api(&app, &headers, &owner, &project, api_id).await?;
    let now = Utc::now();
    let notes = discussions::review_updates(
        &app,
        view.row.id,
        view.project.api_id,
        view.row.iid,
        from,
        now,
    )
    .await?
    .into_iter()
    .map(|(discussion, note)| view.note(&app, note, &discussion))
    .collect::<Vec<_>>();
    crate::v4::json::response(&json!({"notes":notes,"last_fetched_at":now.timestamp_micros()}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn description_preserves_markdown_and_escapes_the_task_source() {
        assert!(description_html("  \n", "", true).is_empty());
        let source = r#"**notes** "><i> & </textarea>"#;
        for editable in [false, true] {
            let html = description_html(source, &markdown::render(source), editable);
            assert_eq!(
                html.matches(r#"data-testid="description-content""#).count(),
                1
            );
            assert!(html.contains("<strong>notes</strong>"));
            assert!(
                html.contains(
                    r#"data-value="**notes** &quot;&gt;&lt;i&gt; &amp; &lt;/textarea&gt;""#
                )
            );
            assert_eq!(html.matches("</textarea>").count(), 1);
            assert_eq!(html.contains("js-task-list-container"), editable);
        }
    }
}
