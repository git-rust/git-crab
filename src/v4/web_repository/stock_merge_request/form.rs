//! CE's GET branch chooser and shared issuable form, backed by the same
//! authorization, validation and transactions as the v4 merge request API.
use super::{View, stock_shell};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    sessions::{has_session_cookie, page_locale, same_origin},
    v4::{
        self, Project, bad_request, forks, input::NestedInput, merge_requests, profiles, refs,
        web_repository::stock_compare,
    },
    web::escape,
};
use axum::{
    Form, Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode, Uri},
    response::{Html, IntoResponse, Redirect, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::BTreeSet, fmt::Write as _};

pub(crate) mod bulk;

const FORM_STYLE: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/merge_request-60be75ba6329411b74e4ee35e780114ea7bf56a0ed04d8194322aa1628644d5f.css">"#;
const CREATE_STYLE: &str = include_str!("../../../../web/merge_requests/assets.html");

#[derive(Deserialize)]
struct Selection {
    #[serde(rename = "merge_request[source_branch]")]
    source: Option<String>,
    #[serde(rename = "merge_request[target_branch]")]
    target: Option<String>,
    #[serde(rename = "merge_request[target_project_id]")]
    target_id: Option<i64>,
    #[serde(rename = "merge_request[title]")]
    title: Option<String>,
    #[serde(rename = "merge_request[description]")]
    description: Option<String>,
    cherry_picked_merge_request_id: Option<i64>,
    change_branches: Option<String>,
    target_project_id: Option<i64>,
    #[serde(rename = "ref")]
    reference: Option<String>,
}

fn project_path(project: &Project) -> String {
    format!("{}/{}", project.owner, project.name)
}

fn project_data(project: &Project) -> String {
    let path = project_path(project);
    escape(&json!({"value":project.api_id.to_string(),"text":path,"refsUrl":format!("/{path}/-/refs")}).to_string())
}

fn branch_data(name: Option<&str>) -> String {
    escape(&json!({"value":name,"text":name}).to_string())
}

fn commit_row(path: &str, commit: &Value) -> String {
    let value = |key: &str| escape(commit[key].as_str().unwrap_or_default());
    let sha = value("id");
    let short = value("short_id");
    let title = value("title");
    let author = value("author_name");
    let date = value("authored_date");
    let display = chrono::DateTime::parse_from_rfc3339(&date)
        .map(|date| date.format("%b %-d, %Y").to_string())
        .unwrap_or_default();
    format!(
        include_str!("../../../../web/merge_requests/commit.html"),
        path = path,
        sha = sha,
        short = short,
        title = title,
        author = author,
        date = date,
        display = display
    )
}

async fn render(
    app: &App,
    headers: &HeaderMap,
    project: &Project,
    actor: &str,
    body: String,
    iid: Option<i64>,
) -> WebResult<Response> {
    let (page, entry, title) = if let Some(iid) = iid {
        (
            "projects:merge_requests:edit",
            "pages.projects.merge_requests.edit",
            format!("Edit merge request !{iid}"),
        )
    } else {
        (
            "projects:merge_requests:creations:new",
            "pages.projects.merge_requests.creations.new",
            "New merge request".to_owned(),
        )
    };
    let mut assets = FORM_STYLE.to_owned();
    if iid.is_none() {
        assets.push_str(CREATE_STYLE);
    }
    assets.push_str(&stock_shell::scripts(&[entry]));
    stock_shell::render(
        app,
        project,
        actor,
        stock_shell::Page {
            lang: page_locale(headers),
            active: "project_merge_request_list",
            body: &body,
            assets: &assets,
            id: page,
            type_id: &iid.map(|i| i.to_string()).unwrap_or_default(),
            title: &title,
            reference: None,
            globals: None,
        },
    )
    .await
}

pub(crate) async fn new_page(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    page: &str,
    uri: &Uri,
) -> WebResult<Response> {
    let (project, repo) = v4::repository(app, headers, path).await?;
    if repo.permission < Permission::Write || !project.code_visible() {
        return Err(missing());
    }
    let actor = repo.actor.clone();
    let Query(input) = Query::<Selection>::try_from_uri(uri)
        .map_err(|_| bad_request("Invalid branch selection"))?;
    let other = if let Some(id) = input
        .target_id
        .or(input.target_project_id)
        .filter(|id| *id != project.api_id)
    {
        forks::comparison_member(app, project.id, &actor, id).await?;
        let (target, _) = v4::readable_repository(app, headers, &id.to_string()).await?;
        Some(target)
    } else {
        None
    };
    let destination = other.as_ref().unwrap_or(&project);
    let allowed: bool = sqlx::query_scalar("SELECT forge_merge_requests_available($1,$2)")
        .bind(destination.id)
        .bind(&actor)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
    if !allowed {
        return Err(missing());
    }
    if matches!(page, "new/branch_from" | "new/branch_to") {
        let branch = input.reference.ok_or_else(missing)?;
        let (_, branch_repo) =
            v4::readable_repository(app, headers, &destination.api_id.to_string()).await?;
        let sha = branch_repo
            .commit(Some(&format!("refs/heads/{branch}")))
            .await?
            .ok_or_else(missing)?;
        let values = refs::commits(&branch_repo, std::slice::from_ref(&sha)).await?;
        let commit = values.get(&sha).ok_or_else(missing)?;
        let row = commit_row(&escape(&project_path(destination)), commit);
        return Ok(Html(format!(
            r#"<ul class="content-list commit-list">{row}</ul>"#
        ))
        .into_response());
    }
    let from = input.source.as_deref().filter(|v| !v.is_empty());
    let to = input
        .target
        .as_deref()
        .filter(|v| !v.is_empty())
        .unwrap_or(&destination.default_branch);
    let path = escape(path);
    let chooser = |notice: &str| {
        let notice = if notice.is_empty() {
            String::new()
        } else {
            format!(r#"<div class="gl-alert gl-alert-danger" role="alert">{notice}</div>"#)
        };
        format!(
            include_str!("../../../../web/merge_requests/compare.html"),
            path = path,
            notice = notice,
            target_path = escape(&project_path(destination)),
            source_project = project_data(&project),
            target_project = project_data(destination),
            source_branch = branch_data(from),
            target_branch = branch_data(Some(to))
        )
    };
    let Some(from) = from.filter(|_| input.change_branches.is_none()) else {
        return render(app, headers, &project, &actor, chooser(""), None).await;
    };
    if from == to && destination.id == project.id {
        return render(
            app,
            headers,
            &project,
            &actor,
            chooser("You can't use the same branch for source and target."),
            None,
        )
        .await;
    }
    let candidates: Vec<(uuid::Uuid, i64)> = sqlx::query_as(
        "SELECT r.id,r.iid FROM reviews r LEFT JOIN review_sources s ON s.review_id=r.id
         WHERE r.project_id=$1 AND coalesce(s.source_project_id,r.project_id)=$2
         AND r.source_branch=$3 AND r.target_branch=$4",
    )
    .bind(destination.id)
    .bind(project.id)
    .bind(from)
    .bind(to)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    if !candidates.is_empty() {
        let (_, target_repo) =
            v4::readable_repository(app, headers, &destination.api_id.to_string()).await?;
        let closed = merge_requests::states(&app.db, &target_repo).await?;
        if let Some((_, iid)) = candidates.iter().find(|(id, _)| !closed.contains_key(id)) {
            let notice = format!(
                r#"These branches already have an open merge request: <a href="/{}/-/merge_requests/{iid}">!{iid}</a>. Select a different source or target branch."#,
                escape(&project_path(destination))
            );
            return render(app, headers, &project, &actor, chooser(&notice), None).await;
        }
    }
    let (commits, file_count, head) =
        stock_compare::creation_preview(app, repo, other.as_ref(), to, from).await?;
    let title = input.title.as_deref().unwrap_or_else(|| {
        if let [commit] = commits.as_slice() {
            commit["title"].as_str().unwrap_or(from)
        } else {
            from
        }
    });
    let picked_description: Option<String> = if let Some(id) = input.cherry_picked_merge_request_id
    {
        sqlx::query_scalar(
            "SELECT description FROM reviews WHERE project_id=$1 AND api_id=$2
            AND forge_merge_requests_available(project_id,$3)",
        )
        .bind(destination.id)
        .bind(id)
        .bind(&actor)
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
    } else {
        None
    };
    let fields = Fields {
        project: destination,
        actor: &actor,
        source: from,
        target: to,
        title,
        description: input
            .description
            .as_deref()
            .or(picked_description.as_deref())
            .unwrap_or_default(),
        head: &head,
        existing: None,
        fork: other.is_some(),
    }
    .render(app)
    .await?;
    let query = {
        let mut params = url::form_urlencoded::Serializer::new(String::new());
        params
            .append_pair(
                "merge_request[source_project_id]",
                &project.api_id.to_string(),
            )
            .append_pair("merge_request[source_branch]", from)
            .append_pair(
                "merge_request[target_project_id]",
                &destination.api_id.to_string(),
            )
            .append_pair("merge_request[target_branch]", to);
        escape(&params.finish())
    };
    let source = escape(from);
    let target = escape(to);
    let mut body = format!(
        include_str!("../../../../web/merge_requests/new.html"),
        path = path,
        source = source,
        target = target,
        fields = fields,
        source_id = project.api_id,
        target_id = destination.api_id,
        change_url = format_args!("/{path}/-/merge_requests/new?change_branches=true&amp;{query}")
    );
    let commit_count = commits.len();
    let mut rows = String::new();
    let mut previous_day = String::new();
    for commit in commits.iter().rev() {
        if let Some(date) = commit["authored_date"]
            .as_str()
            .and_then(|date| chrono::DateTime::parse_from_rfc3339(date).ok())
        {
            let day = date.format("%Y-%m-%d").to_string();
            if day != previous_day {
                let display = date.format("%b %-d, %Y");
                write!(rows,r#"<li class="js-commit-header gl-mt-3 gl-py-2" data-day="{day}"><span class="day !gl-font-bold">{display}</span></li>"#).map_err(internal)?;
                previous_day = day;
            }
        }
        let row = commit_row(&path, commit);
        write!(rows,r#"<li class="gl-border-t"><ul class="content-list commit-list flex-list">{row}</ul></li>"#).map_err(internal)?;
    }
    let args = {
        let mut args = url::form_urlencoded::Serializer::new(String::new());
        args.append_pair("from", to).append_pair("to", from);
        if other.is_some() {
            args.append_pair("from_project_id", &destination.api_id.to_string());
        }
        args.finish()
    };
    let endpoint = |name: &str| format!("/{path}/-/compare/{name}?{args}");
    let rapid=escape(&json!({"diffs_stream_url":endpoint("diffs_stream"),"reload_stream_url":endpoint("diffs_stream"),
        "diffs_stats_endpoint":endpoint("diffs_stats"),"diff_files_endpoint":endpoint("diff_files_metadata"),
        "diff_file_endpoint":endpoint("diff_file"),"should_sort_metadata_files":false,"show_whitespace":true,
        "diff_view_type":"inline","lazy":true,"file_by_file_mode":false}).to_string());
    write!(
        body,
        include_str!("../../../../web/merge_requests/tabs.html"),
        path = path,
        query = query,
        action = if page == "new/diffs" { "diffs" } else { "new" },
        commits = rows,
        commit_count = commit_count,
        file_count = file_count,
        rapid = rapid
    )
    .map_err(internal)?;
    render(app, headers, &project, &actor, body, None).await
}

pub(crate) async fn edit_page(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    iid: i64,
) -> WebResult<Response> {
    let view = View::load(app, headers, path, iid).await?;
    let row = &view.row;
    let fields = Fields {
        project: &view.project,
        actor: &view.repo.actor,
        source: &row.source_branch,
        target: &row.target_branch,
        title: &row.title,
        description: &row.description,
        head: view
            .state
            .revisions
            .as_ref()
            .map_or("", |r| r.head.as_str()),
        existing: Some(row),
        fork: row.source_api_id.is_some(),
    }
    .render(app)
    .await?;
    let body = format!(
        include_str!("../../../../web/merge_requests/edit.html"),
        path = escape(path),
        iid = iid,
        project_id = view.project.api_id,
        source = escape(&row.source_branch),
        target = escape(&row.target_branch),
        fields = fields
    );
    render(
        app,
        headers,
        &view.project,
        &view.repo.actor,
        body,
        Some(iid),
    )
    .await
}

struct Fields<'a> {
    project: &'a Project,
    actor: &'a str,
    source: &'a str,
    target: &'a str,
    title: &'a str,
    description: &'a str,
    head: &'a str,
    fork: bool,
    existing: Option<&'a merge_requests::Row>,
}

impl Fields<'_> {
    async fn render(&self, app: &App) -> WebResult<String> {
        let (id, name): (i64, String) = sqlx::query_as(
            "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1",
        )
        .bind(self.actor)
        .fetch_one(&app.db)
        .await
        .map_err(internal)?;
        let mut user = profiles::basic(app, id, self.actor);
        user["name"] = json!(name);
        let checked = |flag| if flag { r#" checked="checked""# } else { "" };
        let row = self.existing;
        let assignee = row.and_then(|r| {
            r.assignee_display_name
                .as_deref()
                .or(r.assignee_name.as_deref())
        });
        let reviewer = row.and_then(|r| r.reviewer_name.as_deref());
        let milestone = row
            .and_then(|r| r.milestone.as_ref())
            .map(|m| {
                format!(
                    r#" data-milestone-id="{}" data-milestone-title="{}""#,
                    m["id"].as_i64().unwrap_or_default(),
                    escape(m["title"].as_str().unwrap_or_default())
                )
            })
            .unwrap_or_default();
        let labels: Value = if let Some(row) = row {
            sqlx::query_scalar("SELECT coalesce(jsonb_agg(jsonb_build_object('id',l.id,'title',l.name,'color',l.color)),'[]'::jsonb)
                FROM review_labels x JOIN project_labels l ON l.id=x.label_id
                WHERE x.project_id=$1 AND x.review_iid=$2 AND forge_planning_scope(x.project_id,l.project_id,l.group_id)")
                .bind(self.project.id).bind(row.iid).fetch_one(&app.db).await.map_err(internal)?
        } else {
            json!([])
        };
        Ok(format!(
            include_str!("../../../../web/merge_requests/fields.html"),
            actor = escape(self.actor),
            user = escape(&user.to_string()),
            title = escape(self.title),
            description = escape(self.description),
            source = escape(self.source),
            target = escape(self.target),
            project = escape(&project_path(self.project)),
            project_id = self.project.api_id,
            head = escape(self.head),
            draft = checked(row.is_some_and(|r| r.draft)),
            remove = if self.fork {
                r#" disabled="disabled""#
            } else if let Some(row) = row {
                checked(row.remove_source_branch)
            } else {
                checked(
                    crate::v4::project_settings::remove_source_by_default(app, self.project)
                        .await?,
                )
            },
            squash_disabled = if matches!(
                self.project.squash_option,
                crate::squash::Policy::Never | crate::squash::Policy::Always
            ) {
                r#" disabled="disabled""#
            } else {
                ""
            },
            squash = checked(self.project.squash_option.initial(row.map(|r| r.squash))),
            milestone = milestone,
            initial_label_ids = labels
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|label| label["id"].as_i64())
                .map(|id| id.to_string())
                .collect::<Vec<_>>()
                .join(","),
            labels = escape(&labels.to_string()),
            assignee_id = row.and_then(|r| r.assignee_id).unwrap_or_default(),
            assignee = escape(assignee.unwrap_or_default()),
            assignee_label = escape(assignee.unwrap_or("Unassigned")),
            reviewer_id = row.and_then(|r| r.reviewer_id).unwrap_or_default(),
            reviewer = escape(reviewer.unwrap_or_default()),
            reviewer_label = escape(reviewer.unwrap_or("Unassigned"))
        ))
    }
}

type Params = Vec<(String, String)>;

fn value<'a>(fields: &'a Params, name: &str) -> Option<&'a str> {
    fields
        .iter()
        .rev()
        .find(|(key, _)| key == name)
        .map(|(_, value)| value.as_str())
}

fn number(text: &str) -> WebResult<i64> {
    text.parse()
        .ok()
        .filter(|n| *n >= 0)
        .ok_or_else(|| bad_request("Invalid merge request reference"))
}

pub(in crate::v4::web_repository) fn check_origin(app: &App, headers: &HeaderMap) -> WebResult<()> {
    if has_session_cookie(headers) && !same_origin(app, headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    Ok(())
}

async fn label_names(app: &App, project: uuid::Uuid, ids: &[i64]) -> WebResult<Vec<String>> {
    if ids.len() > 100 {
        return Err(bad_request("At most 100 labels are allowed"));
    }
    let names: Vec<String> = sqlx::query_scalar(
        "SELECT name FROM project_labels WHERE id=ANY($1) AND forge_planning_scope($2,project_id,group_id)",
    ).bind(ids).bind(project).fetch_all(&app.db).await.map_err(internal)?;
    if names.len() != ids.len() {
        return Err(bad_request("Invalid merge request labels"));
    }
    Ok(names)
}

async fn attributes(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    fields: &Params,
    edit: Option<i64>,
) -> WebResult<Value> {
    check_origin(app, headers)?;
    let (project, repo) = v4::repository(app, headers, path).await?;
    let field = |key: &str| value(fields, &format!("merge_request[{key}]"));
    let selection = |key: &str| value(fields, &format!("merge_request[{key}][]"));
    let title = field("title").ok_or_else(|| bad_request("Title is required"))?;
    let mut input = json!({"title":title,"description":field("description").unwrap_or_default()});
    if value(fields, "mark_as_draft") == Some("1") {
        input["draft"] = json!(true);
    }
    if edit.is_some() && repo.permission < Permission::Write {
        return Ok(input);
    }
    let target = field("target_branch").ok_or_else(|| bad_request("Target branch is required"))?;
    let target_id = field("target_project_id")
        .map(number)
        .transpose()?
        .unwrap_or(project.api_id);
    let target_project = if target_id != project.api_id {
        if edit.is_some() {
            return Err(missing());
        }
        forks::comparison_member(app, project.id, &repo.actor, target_id).await?
    } else {
        project.id
    };
    if let Some(iid) = edit {
        let row = merge_requests::find_row(app, project.id, iid).await?;
        if row.target_branch != target {
            input["target_branch"] = json!(target);
        }
    } else {
        input["target_project_id"] = json!(target_id);
        input["target_branch"] = json!(target);
        input["source_branch"] =
            json!(field("source_branch").ok_or_else(|| bad_request("Source branch is required"))?);
    }
    for (name, key) in [
        ("squash", "squash"),
        ("force_remove_source_branch", "remove_source_branch"),
    ] {
        if let Some(v) = field(name) {
            input[key] = json!(matches!(v, "1" | "true" | "on"));
        }
    }
    if let Some(milestone) = field("milestone_id") {
        input["milestone_id"] = json!(if milestone.is_empty() {
            0
        } else {
            number(milestone)?
        });
    }
    for (name, key) in [
        ("assignee_ids", "assignee_id"),
        ("reviewer_ids", "reviewer_ids"),
    ] {
        if let Some(selected) = selection(name) {
            input[key] = json!(if selected.is_empty() {
                0
            } else {
                number(selected)?
            });
        }
    }
    let labels = fields
        .iter()
        .filter(|(k, _)| k == "merge_request[label_ids][]")
        .map(|(_, v)| v.as_str())
        .filter(|v| !v.is_empty() && *v != "0")
        .map(number)
        .collect::<WebResult<BTreeSet<_>>>()?;
    // Only submit the user's label changes. A concurrent label assignment
    // must survive an edit of another field in the same form.
    let original = value(fields, "initial_label_ids")
        .unwrap_or_default()
        .split(',')
        .filter(|id| !id.is_empty())
        .map(number)
        .collect::<WebResult<BTreeSet<_>>>()?;
    if labels.len() > 100 || original.len() > 100 {
        return Err(bad_request("At most 100 labels are allowed"));
    }
    for (key, changes) in [
        ("add_labels", labels.difference(&original)),
        ("remove_labels", original.difference(&labels)),
    ] {
        let ids = changes.copied().collect::<Vec<_>>();
        if ids.is_empty() {
            continue;
        }
        input[key] = json!(label_names(app, target_project, &ids).await?);
    }
    Ok(input)
}

pub(crate) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project)): Path<(String, String)>,
    Form(fields): Form<Params>,
) -> WebResult<Redirect> {
    let path = format!("{owner}/{project}");
    let payload = attributes(&app, &headers, &path, &fields, None).await?;
    let input = serde_json::from_value(payload).map_err(internal)?;
    let (_, Json(mr)) = merge_requests::create(
        State(app),
        headers,
        Path(path),
        merge_requests::CreateInput(input),
    )
    .await?;
    Ok(Redirect::to(mr["web_url"].as_str().ok_or_else(missing)?))
}

pub(crate) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, kind, reference)): Path<(String, String, String, String)>,
    Form(fields): Form<Params>,
) -> Result<Redirect, merge_requests::EditError> {
    if kind != "merge_requests" || value(&fields, "_method") != Some("patch") {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Method not allowed").into());
    }
    let path = format!("{owner}/{project}");
    let iid = number(&reference)?;
    let payload = attributes(&app, &headers, &path, &fields, Some(iid)).await?;
    let input = serde_json::from_value(payload).map_err(internal)?;
    let Json(mr) =
        merge_requests::edit(State(app), headers, Path((path, iid)), NestedInput(input)).await?;
    Ok(Redirect::to(mr["web_url"].as_str().ok_or_else(missing)?))
}

#[derive(Deserialize)]
pub(super) struct UserSearch {
    project_id: i64,
    #[serde(flatten)]
    users: profiles::ProjectUsers,
}

// The CE assignee and reviewer pickers use the same project-scoped endpoint.
pub(super) async fn users(
    app: State<App>,
    headers: HeaderMap,
    uri: axum::extract::OriginalUri,
    Query(input): Query<UserSearch>,
) -> WebResult<Response> {
    crate::access::identify_v4(&app.db, &headers).await?;
    profiles::project_users(
        app,
        headers,
        uri,
        Path(input.project_id.to_string()),
        Query(input.users),
    )
    .await
}
