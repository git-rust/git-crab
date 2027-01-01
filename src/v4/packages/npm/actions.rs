use super::{JSON_LIMIT, Scope, grant, too_large};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
};
use axum::{
    Extension, Json,
    body::{Body, to_bytes},
    extract::{FromRequestParts, Path, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Deserialize)]
struct Deprecation {
    name: String,
    versions: BTreeMap<String, VersionChange>,
}

#[derive(Deserialize)]
struct VersionChange {
    deprecated: Option<String>,
}

pub(super) async fn deprecate(
    app: &App,
    id: &str,
    name: &str,
    headers: HeaderMap,
    body: Body,
) -> WebResult<Response> {
    let preliminary = grant(
        app,
        headers.clone(),
        Scope::Project,
        id,
        name,
        Permission::Maintain,
    )
    .await?;
    let project = preliminary.project.id;
    preliminary.tx.commit().await.map_err(internal)?;
    let data = to_bytes(body, JSON_LIMIT).await.map_err(|_| too_large())?;
    let changes: Deprecation = serde_json::from_slice(&data)
        .map_err(|_| super::bad_request("Invalid npm deprecation JSON"))?;
    if changes.name != name {
        return Err(super::bad_request(
            "The npm deprecation package name does not match",
        ));
    }
    let messages: BTreeMap<_, _> = changes
        .versions
        .into_iter()
        .filter_map(|(version, change)| change.deprecated.map(|message| (version, message)))
        .collect();
    let mut access = grant(app, headers, Scope::Project, id, name, Permission::Maintain).await?;
    if access.project.id != project {
        return Err(crate::access::missing());
    }
    super::super::protection::check_push(app, &mut access, "npm", name).await?;
    sqlx::query(
        "UPDATE generic_packages p
         SET status=CASE WHEN change.value='' THEN 'default' ELSE 'deprecated' END,
             npm_manifest=CASE WHEN change.value='' THEN p.npm_manifest - 'deprecated'
                 ELSE jsonb_set(p.npm_manifest, '{deprecated}', to_jsonb(change.value)) END
         FROM jsonb_each_text($3) AS change
         WHERE p.project_id=$1 AND p.package_type='npm' AND p.name=$2 AND p.version=change.key
           AND p.status IN ('default','hidden','deprecated')
           AND p.npm_manifest->>'deprecated' IS DISTINCT FROM NULLIF(change.value,'')",
    )
    .bind(access.project.id)
    .bind(name)
    .bind(json!(messages))
    .execute(&mut *access.tx)
    .await
    .map_err(internal)?;
    access.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::OK.into_response())
}

fn audit_missing(resource: &str) -> Response {
    (
        StatusCode::NOT_FOUND,
        Json(json!({"message":format!("404 {resource} Not Found"),"error":format!("{resource} not found")})),
    ).into_response()
}

pub(in crate::v4::packages) async fn audit(
    State(app): State<App>,
    Extension(scope): Extension<Scope>,
    request: Request,
) -> WebResult<Response> {
    let (mut parts, body) = request.into_parts();
    let id = if matches!(scope, Scope::Instance) {
        String::new()
    } else {
        Path::<String>::from_request_parts(&mut parts, &app)
            .await
            .map_err(|_| super::bad_request("Invalid npm registry scope"))?
            .0
    };
    let headers = super::super::auth::with_bearer_job(parts.headers);
    let group = matches!(scope, Scope::Group).then_some(id.as_str());
    if let Err(error) = super::super::auth::require_registry_identity(&app, &headers, group).await {
        if group.is_some() && error.0 == StatusCode::NOT_FOUND {
            return Ok(audit_missing("Group"));
        }
        return Err(error);
    }
    let forwarding = if matches!(scope, Scope::Project) {
        match super::super::auth::npm_project(&app, &headers, &id, Permission::Read).await {
            Ok(mut access) => {
                let namespace =
                    sqlx::query_scalar("SELECT namespace_id FROM forge_projects WHERE id=$1")
                        .bind(access.project.id)
                        .fetch_one(&mut *access.tx)
                        .await
                        .map_err(internal)?;
                let enabled =
                    super::super::settings::npm_forwarding(&app, &mut *access.tx, Some(namespace))
                        .await?;
                access.tx.commit().await.map_err(internal)?;
                if !enabled {
                    return Ok(Json(json!([])).into_response());
                }
                true
            }
            Err(WebError(StatusCode::NOT_FOUND | StatusCode::UNAUTHORIZED, _)) => {
                super::super::settings::npm_forwarding(&app, &app.db, None).await?
            }
            Err(error) => return Err(error),
        }
    } else {
        super::super::settings::npm_forwarding(&app, &app.db, None).await?
    };
    if !forwarding {
        return Ok(audit_missing("Project"));
    }
    let suffix = if parts.uri.path().ends_with("/advisories/bulk") {
        "advisories/bulk"
    } else {
        "audits/quick"
    };
    let target = format!("https://registry.npmjs.org/-/npm/v1/security/{suffix}");
    let bytes = to_bytes(body, JSON_LIMIT).await.map_err(|_| too_large())?;
    let document: Value = if bytes.is_empty() {
        json!({})
    } else {
        serde_json::from_slice(&bytes).map_err(|_| super::bad_request("Invalid npm audit JSON"))?
    };
    Ok((
        StatusCode::TEMPORARY_REDIRECT,
        [
            (header::LOCATION, target.as_str()),
            (header::CONTENT_TYPE, "text/plain"),
        ],
        document.to_string(),
    )
        .into_response())
}
