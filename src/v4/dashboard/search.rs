//! Rails endpoints used by the CE command palette.
use super::super::{groups, tree, viewer, web_repository};
use crate::{
    App,
    access::{WebResult, internal, missing},
    repository::LIST_LIMIT,
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};

pub(super) async fn files(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, project, tail)): Path<(String, String, String)>,
) -> WebResult<Json<Vec<String>>> {
    let reference = tail.strip_suffix(".json").ok_or_else(missing)?;
    let repo = web_repository::open(&app, &headers, &owner, &project).await?;
    let commit = tree::resolve(&repo, Some(reference)).await?;
    let files = repo
        .read(
            &["ls-tree", "-rz", "--name-only", &commit, "--"],
            LIST_LIMIT,
        )
        .await?;
    Ok(Json(
        files
            .split(|b| *b == 0)
            .filter(|name| !name.is_empty())
            .filter_map(|name| std::str::from_utf8(name).ok().map(str::to_owned))
            .collect(),
    ))
}

#[derive(Deserialize)]
pub(super) struct BranchSearch {
    project_id: Option<i64>,
    group_id: Option<i64>,
    search: Option<String>,
}

pub(super) async fn source_branches(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<BranchSearch>,
) -> WebResult<Response> {
    branch_options(&app, &headers, query, true).await
}

pub(super) async fn target_branches(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<BranchSearch>,
) -> WebResult<Response> {
    branch_options(&app, &headers, query, false).await
}

async fn branch_options(
    app: &App,
    headers: &HeaderMap,
    query: BranchSearch,
    source: bool,
) -> WebResult<Response> {
    if query.project_id.is_none() && query.group_id.is_none() {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"At least one of group_id or project_id must be specified"})),
        )
            .into_response());
    }
    let actor = viewer(app, headers).await?;
    // The CE picker filters this list in the browser. Apply the 100-name
    // limit to the branches with the most recently updated merge requests.
    let names: Vec<String> = sqlx::query_scalar(
        "SELECT CASE WHEN $4 THEN r.source_branch ELSE r.target_branch END AS branch
         FROM forge_visible_projects($1) v JOIN reviews r ON r.project_id=v.id
         JOIN namespaces n ON n.id=v.namespace_id JOIN projects p ON p.id=v.id
         WHERE ($2::bigint IS NULL OR v.api_id=$2)
           AND ($3::bigint IS NULL OR $3=ANY(n.traversal_ids))
           AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(n.id)
           AND forge_repository_code_readable(v.id,$1) AND forge_merge_requests_available(v.id,$1)
           AND strpos(lower(CASE WHEN $4 THEN r.source_branch ELSE r.target_branch END),lower($5))>0
         GROUP BY 1 ORDER BY max(r.updated_at) DESC,branch LIMIT 100",
    )
    .bind(actor)
    .bind(query.project_id)
    .bind(query.group_id)
    .bind(source)
    .bind(query.search.unwrap_or_default())
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    Ok(Json(
        names
            .into_iter()
            .map(|title| json!({"title":title}))
            .collect::<Vec<_>>(),
    )
    .into_response())
}

#[derive(Deserialize)]
pub(super) struct Search {
    term: Option<String>,
    search: Option<String>,
    filter: Option<String>,
    scope: Option<String>,
}

pub(super) async fn autocomplete(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<Search>,
) -> WebResult<Json<Vec<Value>>> {
    let actor = viewer(&app, &headers).await?;
    let term = query.term.as_deref().unwrap_or_default().trim();
    let mut results = Vec::new();
    if actor.is_empty() || term.chars().count() < 3 || query.filter.as_deref() == Some("generic") {
        return Ok(Json(results));
    }
    if matches!(query.scope.as_deref(), None | Some("groups")) {
        for group in groups::profile_group_nodes(&app.db, &actor, Some(term.to_owned()))
            .await?
            .into_iter()
            .take(5)
        {
            results.push(json!({"category":"Groups","id":group.id,"value":group.name,
                "label":group.full_name,"url":format!("/groups/{}",group.full_path),"avatar_url":""}));
        }
    }
    if matches!(query.scope.as_deref(), None | Some("projects")) {
        let projects:Vec<Value>=sqlx::query_scalar(
            "SELECT jsonb_build_object('category','Projects','id',p.api_id,'value',p.display_name,
                'label',p.owner||' / '||p.display_name,'url','/'||p.owner||'/'||p.name,'avatar_url','')
             FROM forge_visible_projects($1) p
             WHERE strpos(lower(p.owner||'/'||p.name),lower($2))>0 OR strpos(lower(p.display_name),lower($2))>0
             ORDER BY p.api_id DESC LIMIT 5")
            .bind(&actor).bind(term).fetch_all(&app.db).await.map_err(internal)?;
        results.extend(projects);
    }
    Ok(Json(results))
}

mod query;
mod show;
pub(super) use show::{count, results};

// Dashboard filters span projects. Only expose metadata where the viewer can
// read issues, including inherited labels and milestones from ancestor groups.
pub(super) async fn labels(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<Search>,
) -> WebResult<Json<Vec<Value>>> {
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    let rows: Vec<(i64,String,String,Option<i64>)> = sqlx::query_as(
        "SELECT DISTINCT l.id,l.name,l.color,p.api_id
         FROM project_labels l LEFT JOIN projects p ON p.id=l.project_id
         WHERE NOT l.archived AND strpos(lower(l.name),lower($2))>0 AND EXISTS (
             SELECT FROM forge_visible_projects($1) v WHERE forge_planning_scope(v.id,l.project_id,l.group_id)
                 AND forge_issues_available(v.id,$1))
         ORDER BY l.name,l.id LIMIT 100")
        .bind(actor).bind(query.search.or(query.term).unwrap_or_default())
        .fetch_all(&app.db).await.map_err(internal)?;
    Ok(Json(rows.into_iter().map(|(id,title,color,project_id)|{
        let text_color=crate::v4::boards::lists::text_color(&color);
        json!({"id":id,"title":title,"color":color,"text_color":text_color,"project_id":project_id})
    }).collect()))
}

pub(super) async fn milestones(
    State(app): State<App>,
    headers: HeaderMap,
    Query(query): Query<Search>,
) -> WebResult<Json<Vec<Value>>> {
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    sqlx::query_scalar(
        "SELECT jsonb_build_object('id',m.id,'name',m.title,'title',m.title,'due_date',m.due_date)
         FROM project_milestones m WHERE strpos(lower(m.title),lower($2))>0 AND EXISTS (
             SELECT FROM forge_visible_projects($1) v WHERE forge_planning_scope(v.id,m.project_id,m.group_id)
                 AND forge_issues_available(v.id,$1))
         ORDER BY m.title,m.id LIMIT 100")
        .bind(actor).bind(query.search.or(query.term).unwrap_or_default())
        .fetch_all(&app.db).await.map(Json).map_err(internal)
}

pub(super) async fn reactions(
    State(app): State<App>,
    headers: HeaderMap,
) -> WebResult<Json<Vec<String>>> {
    let actor = crate::access::identify_v4(&app.db, &headers).await?;
    sqlx::query_scalar("SELECT DISTINCT name FROM issue_awards WHERE username=$1 ORDER BY name")
        .bind(actor)
        .fetch_all(&app.db)
        .await
        .map(Json)
        .map_err(internal)
}
