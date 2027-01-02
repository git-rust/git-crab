//! Archive toggles from the CE project and group labels dropdown.
use super::{ApiRequest, boards::label_lists::LabelObject, graphql_error};
use crate::{
    access::{WebResult, internal, missing},
    v4::{
        group_planning::{self, Scope},
        labels,
    },
};
use async_graphql::{Context, ID, InputObject, Result, SimpleObject};

#[derive(InputObject)]
pub(super) struct LabelUpdateInput {
    id: ID,
    archived: bool,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct LabelUpdatePayload {
    label: LabelObject,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn update(
    ctx: &Context<'_>,
    input: LabelUpdateInput,
) -> Result<LabelUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let label = set_archived(request, input.id.as_str(), input.archived)
        .await
        .map_err(graphql_error)?;
    Ok(LabelUpdatePayload {
        label,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

async fn set_archived(request: &ApiRequest, gid: &str, archived: bool) -> WebResult<LabelObject> {
    let id = gid
        .strip_prefix("gid://gitlab/Label/")
        .and_then(|id| id.parse::<i64>().ok())
        .filter(|id| *id > 0)
        .ok_or_else(missing)?;
    let app = &request.app;
    let (parent, group): (String, bool) = sqlx::query_as(
        "SELECT coalesce(l.group_id,p.api_id)::text,l.group_id IS NOT NULL
         FROM project_labels l LEFT JOIN forge_projects p ON p.id=l.project_id WHERE l.id=$1",
    )
    .bind(id)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    // Recheck both the membership and the label's parent under the same locks as REST.
    let (scope, mut tx) = if group {
        let (group, tx) = group_planning::writer(app, &request.headers, &parent, 30).await?;
        (Scope::Group(group.id), tx)
    } else {
        let (project, tx) = labels::writer(app, &request.headers, &parent).await?;
        (Scope::Project(project), tx)
    };
    let (title, color, description) = sqlx::query_as::<_, (String, String, String)>(
        "UPDATE project_labels SET archived=$2
         WHERE id=$1 AND (project_id=$3 OR group_id=$4)
         RETURNING name,color,description",
    )
    .bind(id)
    .bind(archived)
    .bind(scope.project())
    .bind(scope.group())
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(LabelObject::new(
        id,
        scope.group(),
        title,
        color,
        description,
        archived,
    ))
}
