use super::{App, HeaderMap, Path, State, WebResult, access, general};
use crate::{
    access::{internal, missing},
    sessions,
    v4::{
        bad_request,
        input::NestedInput,
        lifecycle, portable,
        project_creation::{self, AvatarChange, MergeSettings, WriteError},
        project_summary, transfer,
    },
};
use axum::{
    Form,
    extract::{FromRequest, Multipart, Query, Request},
    http::header,
    response::Redirect,
};
use serde_json::{Value, json};
use std::collections::HashMap;

type Fields = HashMap<String, String>;

async fn fields(app: &App, req: Request) -> WebResult<(Fields, Option<AvatarChange>)> {
    let invalid = || bad_request("Invalid project settings form");
    if !req
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|h| h.to_str().ok())
        .is_some_and(|s| s.starts_with("multipart/form-data"))
    {
        return Form::<Fields>::from_request(req, app)
            .await
            .map(|f| (f.0, None))
            .map_err(|_| invalid());
    }
    let mut parts = Multipart::from_request(req, app)
        .await
        .map_err(|_| invalid())?;
    let mut values = Fields::new();
    let mut avatar = None;
    while let Some(field) = parts.next_field().await.map_err(|_| invalid())? {
        let name = field.name().ok_or_else(invalid)?.to_owned();
        if name == "project[avatar]" {
            if avatar.is_some() {
                return Err(invalid());
            }
            // An untouched file picker sends filename="". CE removes a saved
            // avatar via a separate hidden field with no filename parameter.
            avatar = match field.file_name() {
                Some("") => None,
                Some(_) => {
                    let bytes = field.bytes().await.map_err(|_| invalid())?;
                    Some(AvatarChange::Set(
                        crate::profile_settings::Avatar::parse(bytes).map_err(bad_request)?,
                    ))
                }
                None => {
                    if !field.bytes().await.map_err(|_| invalid())?.is_empty() {
                        return Err(invalid());
                    }
                    Some(AvatarChange::Remove)
                }
            };
            continue;
        }
        if field.file_name().is_some_and(|name| !name.is_empty()) {
            return Err(invalid());
        }
        values.insert(name, field.text().await.map_err(|_| invalid())?);
    }
    Ok((values, avatar))
}

fn permissions(input: &Fields, info: &Value) -> WebResult<Value> {
    let mut changes = json!({});
    if let Some(level) = input.get("project[visibility_level]") {
        let value = match level.as_str() {
            "0" => "private",
            "10" => "internal",
            "20" => "public",
            _ => return Err(bad_request("Invalid visibility")),
        };
        if info["visibility"] != value {
            changes["visibility"] = json!(value);
        }
    }
    for &(key, _) in general::FEATURES {
        if let Some(level) = input.get(&format!("project[project_feature_attributes][{key}]")) {
            let value = match level.as_str() {
                "0" => "disabled",
                "10" => "private",
                "20" => "enabled",
                "30" => "public",
                _ => return Err(bad_request("Invalid feature access level")),
            };
            if info[key] != value {
                changes[key] = json!(value);
            }
        }
    }
    for key in ["lfs_enabled", "request_access_enabled"] {
        if let Some(value) = input.get(&format!("project[{key}]")) {
            let enabled = value
                .parse::<bool>()
                .map_err(|_| bad_request("Invalid project feature setting"))?;
            if info[key] != enabled {
                changes[key] = json!(enabled);
            }
        }
    }
    Ok(changes)
}

pub(in crate::v4) async fn writable(app: &App, p: &super::Project) -> WebResult<std::fs::File> {
    let guard = lifecycle::lock(app, p.id, false).await?;
    let mut conn = app.db.acquire().await.map_err(internal)?;
    lifecycle::writable(&mut conn, p.id).await?;
    Ok(guard)
}

pub(super) async fn save(
    State(app): State<App>,
    Path((owner, slug)): Path<(String, String)>,
    headers: HeaderMap,
    req: Request,
) -> Result<Redirect, WriteError> {
    if !sessions::same_origin(&app, &headers) {
        return Err(missing().into());
    }
    let (actor, p) = access(&app, &headers, &owner, &slug).await?;
    let (input, avatar) = fields(&app, req).await?;
    let value = |name: &str| {
        input
            .get(name)
            .ok_or_else(|| bad_request("Missing project setting"))
    };
    let section = input.get("update_section").map(String::as_str);
    if avatar.is_some() && section != Some("js-general-settings") {
        return Err(bad_request("Unexpected avatar").into());
    }
    let changes = match section {
        Some("js-general-settings") => json!({
            "name":value("project[name]")?,
            "description":value("project[description]")?,
            "topics":value("project[topics]")?.split(',').map(str::trim).filter(|s|!s.is_empty()).collect::<Vec<_>>(),
        }),
        Some("js-merge-request-settings") => json!({
            "merge_method":input.get("project[merge_method]"),
            "remove_source_branch_after_merge":match input.get("project[remove_source_branch_after_merge]").map(String::as_str) {
                None => None,
                Some("1") => Some(true),
                Some("0") => Some(false),
                _ => return Err(bad_request("Invalid branch removal setting").into()),
            },
            "squash_option":value("project[project_setting_attributes][squash_option]")?,
            "only_allow_merge_if_all_discussions_are_resolved":value("project[only_allow_merge_if_all_discussions_are_resolved]")?=="1"
        }),
        Some("js-shared-permissions") => {
            permissions(&input, &project_summary::full(&app, &actor, &p).await?)?
        }
        None if p.role == "owner" => json!({"path":value("project[path]")?}),
        _ => return Err(bad_request("Unknown project settings section").into()),
    };
    if changes == json!({}) {
        return Ok(Redirect::to(&format!("/{}/{}/edit", p.owner, p.name)));
    }
    let updated = change(app, headers, &p, changes, avatar).await?;
    let path = updated["path_with_namespace"]
        .as_str()
        .ok_or_else(missing)?;
    let suffix = if section == Some("js-merge-request-settings") {
        "-/settings/merge_requests"
    } else {
        "edit"
    };
    Ok(Redirect::to(&format!("/{path}/{suffix}")))
}

pub(super) async fn action(
    State(app): State<App>,
    Path((owner, slug, action)): Path<(String, String, String)>,
    headers: HeaderMap,
    req: Request,
) -> WebResult<Redirect> {
    if !sessions::same_origin(&app, &headers) {
        return Err(missing());
    }
    let (_, p) = access(&app, &headers, &owner, &slug).await?;
    let path = format!("{}/{}", p.owner, p.name);
    match action.as_str() {
        "export" => {
            let _guard = writable(&app, &p).await?;
            let _ = portable::start(State(app), Path(p.api_id.to_string()), req).await?;
        }
        "transfer" => {
            let (input, _) = fields(&app, req).await?;
            let namespace = input.get("new_namespace_id").cloned();
            let _guard = writable(&app, &p).await?;
            let updated = transfer::transfer(
                State(app),
                Path(p.api_id.to_string()),
                headers,
                Query(transfer::Params { namespace }),
                None,
            )
            .await?
            .0;
            let path = updated["path_with_namespace"]
                .as_str()
                .ok_or_else(missing)?;
            return Ok(Redirect::to(&format!("/{path}/edit")));
        }
        "delete" | "restore" | "purge" => {
            if sessions::browser_session_digest(&headers).is_none() {
                return Err(missing());
            }
            let path = format!("{owner}/{slug}");
            let change = match action.as_str() {
                "delete" => lifecycle::Change::Mark,
                "restore" => lifecycle::Change::Restore,
                _ => lifecycle::Change::Purge(path.clone()),
            };
            let (actor, id) = lifecycle::transition(&app, &headers, &path, change).await?;
            if action == "purge" {
                return Ok(Redirect::to("/dashboard/projects"));
            }
            // Both marking and restoring a project change its canonical path.
            let updated = crate::v4::find(&app, &actor, &id.to_string()).await?;
            return Ok(Redirect::to(&format!(
                "/{}/{}/edit",
                updated.owner, updated.name
            )));
        }
        _ => return Err(missing()),
    }
    Ok(Redirect::to(&format!("/{path}/edit")))
}

pub(in crate::v4) async fn change(
    app: App,
    headers: HeaderMap,
    p: &super::Project,
    changes: Value,
    avatar: Option<AvatarChange>,
) -> Result<Value, WriteError> {
    let _guard = writable(&app, p).await?;
    let mut data: MergeSettings =
        serde_json::from_value(changes).map_err(|_| bad_request("Invalid project settings"))?;
    data.avatar = avatar;
    Ok(project_creation::change(
        State(app),
        headers,
        Path(p.api_id.to_string()),
        NestedInput(data),
    )
    .await?
    .0)
}
