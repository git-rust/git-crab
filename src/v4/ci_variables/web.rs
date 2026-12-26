//! CE's project settings drawer sends one Rails variable attribute per PATCH.
//! Keep storage, authorization, validation and hidden-value handling shared with REST.
use super::*;

async fn rows(
    conn: &mut PgConnection,
    app: &App,
    owner: Owner,
    descending: bool,
    offset: i64,
    limit: Option<i64>,
) -> WebResult<Vec<Value>> {
    let Owner::Project(project_id) = owner else {
        return Err(missing());
    };
    let order = if descending { "DESC" } else { "ASC" };
    let variables: Vec<Variable> = sqlx::query_as(&format!(
        "SELECT * FROM ci_project_variables WHERE project_id=$1
            ORDER BY key {order}, environment_scope, id LIMIT $2 OFFSET $3"
    ))
    .bind(project_id)
    .bind(limit)
    .bind(offset)
    .fetch_all(conn)
    .await
    .map_err(internal)?;
    variables
        .into_iter()
        .map(|row| {
            let mut entity = row.entity(app, owner)?;
            entity["id"] = json!(row.id);
            Ok(entity)
        })
        .collect()
}

pub(in crate::v4) async fn page(
    app: &App,
    headers: &HeaderMap,
    project_id: i64,
    descending: bool,
    offset: i64,
    limit: i64,
) -> WebResult<Vec<Value>> {
    let (owner, mut tx) = authorized(
        app,
        headers,
        Some(&project_id.to_string()),
        OwnerKind::Project,
    )
    .await?;
    let result = rows(&mut tx, app, owner, descending, offset, Some(limit)).await?;
    tx.commit().await.map_err(internal)?;
    Ok(result)
}

#[derive(Deserialize)]
pub(in crate::v4) struct Submission {
    variables_attributes: [Value; 1],
}

pub(in crate::v4) async fn patch(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
    Json(input): Json<Submission>,
) -> Response {
    match submit(&app, &headers, &format!("{owner}/{slug}"), input).await {
        Ok(values) => private(Json(json!({"variables":values})).into_response()),
        Err(WebError(code, message)) => private((code, Json([message])).into_response()),
    }
}

async fn submit(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    input: Submission,
) -> WebResult<Vec<Value>> {
    if !crate::sessions::same_origin(app, headers)
        || crate::sessions::browser_session_digest(headers).is_none()
    {
        return Err(missing());
    }
    let actor = access::identify_v4(&app.db, headers).await?;
    let project = crate::v4::find(app, &actor, path).await?;
    let _guard = crate::v4::project_settings::writable(app, &project).await?;
    let (owner, mut tx) = authorized(
        app,
        headers,
        Some(&project.api_id.to_string()),
        OwnerKind::Project,
    )
    .await?;
    let [mut item] = input.variables_attributes;
    let fields = item
        .as_object_mut()
        .ok_or_else(|| bad_request("Invalid variable"))?;
    let id = match fields.remove("id") {
        None | Some(Value::Null) => None,
        Some(value) => Some(
            value
                .as_i64()
                .or_else(|| value.as_str()?.parse().ok())
                .filter(|id| *id > 0)
                .ok_or_else(missing)?,
        ),
    };
    let remove = fields.remove("_destroy") == Some(Value::Bool(true));
    let hidden = fields.remove("hidden") == Some(Value::Bool(true));
    // The drawer also sends client-side display fields such as visibility.
    fields.retain(|key, _| {
        matches!(
            key.as_str(),
            "key"
                | "description"
                | "value"
                | "variable_type"
                | "protected"
                | "masked"
                | "raw"
                | "environment_scope"
        )
    });
    if fields
        .values()
        .any(|value| value.is_array() || value.is_object())
    {
        return Err(bad_request("Invalid variable"));
    }
    let mut changes = Changes::deserialize(item).map_err(|_| bad_request("Invalid variable"))?;
    if let Some(id) = id {
        let row: Variable = sqlx::query_as(
            "SELECT * FROM ci_project_variables WHERE id=$1 AND project_id=$2 FOR UPDATE",
        )
        .bind(id)
        .bind(project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        if remove {
            delete_row(&mut tx, owner, row.id).await?;
        } else {
            if hidden != row.hidden {
                return Err(bad_request("Hidden variable visibility cannot be changed"));
            }
            if row.hidden && changes.value.as_deref() == Some("") {
                changes.value = None;
            }
            update_row(&mut tx, app, owner, row, changes).await?;
        }
    } else {
        if remove {
            return Err(missing());
        }
        changes.masked_and_hidden = Some(hidden);
        create_row(&mut tx, app, owner, changes)
            .await?
            .ok_or_else(|| bad_request(DUPLICATE_KEY))?;
    }
    let result = rows(&mut tx, app, owner, false, 0, None).await?;
    tx.commit().await.map_err(internal)?;
    Ok(result)
}
