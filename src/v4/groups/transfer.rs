use super::{
    Filter, Namespace, SELECT, VISIBLE_GROUPS, bad_request, issues,
    lifecycle::{self, Tree},
    shared_runners::Setting,
};
use crate::{
    App,
    access::{WebResult, identify_v4, internal},
    v4::transfer::clear_inaccessible_assignments,
};
use axum::{
    Json,
    body::Bytes,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Response,
};
use serde::Deserialize;
use serde_json::Value;

pub(super) async fn locations(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    OriginalUri(uri): OriginalUri,
    Query(q): Query<Filter>,
) -> WebResult<Response> {
    let actor = identify_v4(&app.db, &headers).await?;
    let page = q.pagination.validate()?;
    let mut tx = issues::snapshot(&app.db).await?;
    let group = lifecycle::owner(&mut tx, &actor, &id).await?;
    let filter = format!(
        "{VISIBLE_GROUPS} AND a.access_level=50 AND n.kind='group'
        AND NOT $2=ANY(n.traversal_ids) AND n.id IS DISTINCT FROM $3
        AND (strpos(lower(n.full_path),lower($4))>0 OR strpos(lower(n.name),lower($4))>0)"
    );
    let search = q.search.unwrap_or_default();
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(&actor)
        .bind(group.id)
        .bind(group.parent_id)
        .bind(&search)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Namespace> = sqlx::query_as(&format!(
        "{SELECT} {filter}
        ORDER BY (lower(n.name)=lower($4)) DESC,lower(n.name),n.id LIMIT $5 OFFSET $6"
    ))
    .bind(actor)
    .bind(group.id)
    .bind(group.parent_id)
    .bind(search)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        rows.iter().map(|n| n.summary_json(&app)).collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Target {
    pub(super) group_id: Option<i64>,
}

async fn validate(
    tree: &mut Tree,
    actor: &str,
    group: &Namespace,
    parent: Option<i64>,
) -> WebResult<Setting> {
    if group.archived || group.pending_deletion {
        return Err(lifecycle::forbidden());
    }
    if group.parent_id == parent {
        return Err(bad_request(if parent.is_some() {
            "Group is already associated to the parent group."
        } else {
            "Group is already a root group."
        }));
    }
    let parent_setting = if let Some(id) = parent {
        let target =
            super::lookup_from(&mut tree.tx, actor, &id.to_string(), true, VISIBLE_GROUPS).await?;
        if target.archived
            || target.pending_deletion
            || target.access_level
                < if target.subgroup_creation_level == "maintainer" {
                    40
                } else {
                    50
                }
        {
            return Err(bad_request("You don't have enough permissions."));
        }
        let (cycle,depth):(bool,i32)=sqlx::query_as("SELECT $1=ANY(traversal_ids), cardinality(traversal_ids)+
            (SELECT max(cardinality(traversal_ids)-array_position(traversal_ids,$1)+1) FROM namespaces WHERE kind='group' AND $1=ANY(traversal_ids))
            FROM namespaces WHERE id=$2")
            .bind(group.id).bind(id).fetch_one(&mut *tree.tx).await.map_err(internal)?;
        if cycle {
            return Err(bad_request("Cannot transfer group to one of its subgroup."));
        }
        if depth > 20 {
            return Err(bad_request("Namespace depth exceeds 20"));
        }
        target.shared_runners_setting()
    } else {
        crate::v4::admin_accounts::require_group_creation(&mut tree.tx, actor).await?;
        if !crate::namespaces::group_slug(&group.path, true) {
            return Err(bad_request("Invalid group path"));
        }
        Setting::Enabled
    };
    let conflict: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM namespace_routes
        WHERE full_path=coalesce((SELECT full_path||'/' FROM namespaces WHERE id=$1),'')||$2)",
    )
    .bind(parent)
    .bind(&group.path)
    .fetch_one(&mut *tree.tx)
    .await
    .map_err(internal)?;
    if conflict {
        return Err(bad_request(
            "The parent group already has a subgroup or a project with the same path.",
        ));
    }
    if lifecycle::has_registry(tree).await? {
        return Err(bad_request(
            "Cannot update the path because there are projects under this group that contain Docker images in their container registry. Please remove the images from your projects first and try again.",
        ));
    }
    let scoped: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM generic_packages p
        JOIN namespaces n ON n.id=$1 JOIN namespaces root ON root.id=n.traversal_ids[1]
        WHERE project_id=ANY($2) AND package_type='npm' AND starts_with(p.name,'@'||root.path||'/')
        AND root.id IS DISTINCT FROM (SELECT traversal_ids[1] FROM namespaces WHERE id=$3))",
    )
    .bind(group.id)
    .bind(&tree.projects)
    .bind(parent)
    .fetch_one(&mut *tree.tx)
    .await
    .map_err(internal)?;
    if scoped {
        return Err(bad_request(
            "Group contains projects with NPM packages scoped to the current root level group.",
        ));
    }
    Ok(parent_setting)
}

pub(super) async fn schedule(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Target>,
    body: Bytes,
) -> WebResult<(StatusCode, Json<Value>)> {
    let parent = lifecycle::parameters(q, &headers, &body)?.group_id;
    let (mut tree, actor, group) = lifecycle::acquire(&app, &headers, &id).await?;
    validate(&mut tree, &actor, &group, parent).await?;
    let inserted = sqlx::query(
        "INSERT INTO group_transfer_requests(namespace_id,requested_by,new_parent_id)
        VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
    )
    .bind(group.id)
    .bind(actor)
    .bind(parent)
    .execute(&mut *tree.tx)
    .await
    .map_err(internal)?;
    if inserted.rows_affected() == 0 {
        return Err(bad_request(
            "Unable to initiate transfer. The group may already have a transfer in progress.",
        ));
    }
    tree.tx.commit().await.map_err(internal)?;
    let result = group.json(&app);
    tokio::spawn(async move {
        let _ = run(&app, group.id).await;
    });
    Ok((StatusCode::CREATED, Json(result)))
}

// A transfer may be resumed after a restart. Validate the entire target and
// current permissions again under the same locks used by the group writers.
async fn run(app: &App, id: i64) -> WebResult<()> {
    let mut tree = lifecycle::lock_tree(app, id).await?;
    let Some((actor,parent)):Option<(String,Option<i64>)>=sqlx::query_as(
        "DELETE FROM group_transfer_requests WHERE namespace_id=$1 RETURNING requested_by,new_parent_id")
        .bind(id).fetch_optional(&mut *tree.tx).await.map_err(internal)? else{return Ok(());};
    let checked = async {
        let active: bool =
            sqlx::query_scalar("SELECT NOT blocked FROM accounts WHERE username=$1 FOR SHARE")
                .bind(&actor)
                .fetch_optional(&mut *tree.tx)
                .await
                .map_err(internal)?
                .unwrap_or(false);
        if !active {
            return Err(lifecycle::forbidden());
        }
        let group = lifecycle::owner(&mut tree.tx, &actor, &id.to_string()).await?;
        let parent_setting = validate(&mut tree, &actor, &group, parent).await?;
        Ok((group, parent_setting))
    }
    .await;
    let (group, parent_setting) = match checked {
        Ok(group) => group,
        Err(crate::access::WebError(status, _)) if status.is_client_error() => {
            return tree.tx.commit().await.map_err(internal);
        }
        Err(err) => return Err(err),
    };
    sqlx::query(
        "SELECT u.username FROM accounts u WHERE u.username=$1 OR EXISTS(
        SELECT FROM project_access a WHERE a.id=ANY($2) AND a.actor=u.username)
        ORDER BY u.username FOR NO KEY UPDATE OF u",
    )
    .bind(&actor)
    .bind(&tree.projects)
    .execute(&mut *tree.tx)
    .await
    .map_err(internal)?;
    for &project in &tree.projects {
        clear_inaccessible_assignments(&mut tree.tx, project).await?;
    }
    sqlx::query("INSERT INTO ci_schedule_owner_checks(owner)
        SELECT DISTINCT s.owner FROM ci_pipeline_schedules s WHERE s.project_id=ANY($1) AND s.active
        AND EXISTS(SELECT FROM project_access a WHERE a.id=s.project_id AND a.actor=s.owner) ON CONFLICT DO NOTHING")
        .bind(&tree.projects).execute(&mut *tree.tx).await.map_err(internal)?;
    if let Some(destination) = parent {
        if parent_setting.stricter_than(group.shared_runners_setting()) {
            parent_setting.apply(&mut tree.tx, &group).await?;
        }
        sqlx::query("UPDATE namespaces n SET visibility=forge_project_visibility_for(p.full_path,n.visibility),
            require_two_factor_authentication=n.require_two_factor_authentication AND root.allow_mfa_for_subgroups
            FROM namespaces p JOIN namespaces root ON root.id=p.traversal_ids[1] WHERE p.id=$2 AND n.kind='group' AND $1=ANY(n.traversal_ids)")
            .bind(id).bind(destination).execute(&mut *tree.tx).await.map_err(internal)?;
        sqlx::query("UPDATE forge_projects p SET visibility=forge_project_visibility_for(n.full_path,p.visibility)
            FROM namespaces n WHERE n.id=p.namespace_id AND $1=ANY(n.traversal_ids)")
            .bind(id).execute(&mut *tree.tx).await.map_err(internal)?;
    } else {
        sqlx::query("INSERT INTO group_members(namespace_id,username,access_level)
            SELECT $1,$2,50 WHERE NOT EXISTS(SELECT FROM group_members WHERE namespace_id=$1 AND access_level=50 AND expires_at IS NULL)
            ON CONFLICT(namespace_id,username) DO UPDATE SET access_level=50,expires_at=NULL")
            .bind(id).bind(actor).execute(&mut *tree.tx).await.map_err(internal)?;
    }
    lifecycle::relocate(&mut tree.tx, id, &group.path, parent).await?;
    for &project in &tree.projects {
        clear_inaccessible_assignments(&mut tree.tx, project).await?;
    }
    tree.tx.commit().await.map_err(internal)
}

pub(super) async fn resume(app: &App) -> WebResult<()> {
    let ids: Vec<i64> = sqlx::query_scalar(
        "SELECT namespace_id FROM group_transfer_requests ORDER BY requested_at",
    )
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let mut result = Ok(());
    for id in ids {
        if let Err(err) = run(app, id).await {
            result = Err(err);
        }
    }
    result
}
