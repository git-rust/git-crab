//! CE's role drawer and date picker send independent, nested PUTs. Read and
//! write the direct grant under the existing membership lock, so changing an
//! expiration never overwrites a concurrent role change.
use super::{Source, groups};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
    membership::Expiry,
    projects::{MemberChange, Role, change_member},
    sessions,
    v4::{PROJECT_MEMBERSHIP, bad_request, find_from_connection, issues},
};
use axum::{
    Form, Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::Redirect,
};
use chrono::NaiveDate;
use serde::Deserialize;

#[derive(Deserialize)]
pub(super) struct Edit {
    project_member: Option<Patch>,
    group_member: Option<Patch>,
    group_link: Option<Patch>,
    access_level: Option<i32>,
    group_access: Option<i32>,
    member_role_id: Option<i64>,
}

#[derive(Deserialize)]
struct Patch {
    #[serde(alias = "group_access")]
    access_level: Option<i32>,
    expires_at: Option<String>,
    member_role_id: Option<i64>,
}

#[derive(Deserialize)]
pub(super) struct Delete {
    #[serde(rename = "_method")]
    method: String,
    remove_sub_memberships: Option<String>,
    unassign_issuables: Option<String>,
}

fn checked(value: Option<&str>) -> bool {
    matches!(value, Some("1" | "true" | "on"))
}

enum Action {
    Update { role: Option<i32>, expiry: Expiry },
    Remove { recursive: bool, unassign: bool },
}

type Route = (String, i64, String);

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Path(route): Path<Route>,
    Json(edit): Json<Edit>,
) -> WebResult<StatusCode> {
    // The drawer sends a flat role. The table sends a nested patch.
    let group_link = route.0 == "project" && route.2.starts_with("link-");
    let patch = match (
        route.0.as_str(),
        edit.project_member,
        edit.group_member,
        edit.group_link,
    ) {
        (_, None, None, None) => Patch {
            access_level: if group_link {
                edit.group_access
            } else {
                edit.access_level
            },
            expires_at: None,
            member_role_id: edit.member_role_id,
        },
        ("project", None, None, Some(patch)) if group_link => patch,
        ("project", Some(patch), None, None) if !group_link => patch,
        ("group", None, Some(patch), None) => patch,
        _ => return Err(bad_request("Invalid member update")),
    };
    if patch.member_role_id.is_some()
        || (patch.access_level.is_none() && patch.expires_at.is_none())
    {
        return Err(bad_request("Specify a role or expiration date"));
    }
    let expiry = match patch.expires_at.as_deref() {
        None => None,
        Some("") => Some(None),
        Some(date) => Some(Some(
            date.parse::<NaiveDate>()
                .map_err(|_| bad_request("Invalid expiration date"))?,
        )),
    };
    apply(
        &app,
        &headers,
        route,
        Action::Update {
            role: patch.access_level,
            expiry,
        },
    )
    .await?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn remove(
    State(app): State<App>,
    headers: HeaderMap,
    Path(route): Path<Route>,
    Form(form): Form<Delete>,
) -> WebResult<Redirect> {
    if form.method != "delete" {
        return Err(missing());
    }
    let path = apply(
        &app,
        &headers,
        route,
        Action::Remove {
            recursive: checked(form.remove_sub_memberships.as_deref()),
            unassign: checked(form.unassign_issuables.as_deref()),
        },
    )
    .await?;
    Ok(Redirect::to(&path))
}

async fn apply(
    app: &App,
    headers: &HeaderMap,
    (kind, id, user): Route,
    action: Action,
) -> WebResult<String> {
    if !sessions::same_origin(app, headers) || sessions::browser_session_digest(headers).is_none() {
        return Err(issues::forbidden());
    }
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock(&mut tx).await?;
    lock_token(&mut tx, &actor, &digest).await?;
    let source = match kind.as_str() {
        "group" => {
            Source::group(groups::visible_members_group(&mut tx, &actor, &id.to_string()).await?)
        }
        "project" => Source::project(
            &find_from_connection(&mut *tx, &actor, &id.to_string(), PROJECT_MEMBERSHIP).await?,
        ),
        _ => return Err(missing()),
    };
    if !source.manage || source.id != id {
        return Err(issues::forbidden());
    }
    if let Some(project) = source.project {
        crate::v4::lifecycle::writable(&mut tx, project).await?;
        if let Some(link) = user.strip_prefix("link-") {
            let link = link.parse::<i64>().map_err(|_| missing())?;
            let change = match action {
                Action::Update { role, expiry } => Some((role, expiry)),
                Action::Remove { .. } => None,
            };
            crate::v4::project_shares::change_link(&mut tx, &actor, id, link, change).await?;
            tx.commit().await.map_err(internal)?;
            return Ok(source.page());
        }
    }
    if let Some(invite) = user.strip_prefix("invite-") {
        let invite = invite.parse::<i64>().map_err(|_| missing())?;
        let patch = match action {
            Action::Update { role, expiry } => Some((role, expiry)),
            Action::Remove { .. } => None,
        };
        crate::v4::invitations::change_from_members(
            &mut tx,
            &actor,
            id,
            source.project.is_some(),
            invite,
            patch,
        )
        .await?;
        tx.commit().await.map_err(internal)?;
        return Ok(source.page());
    }
    let leave = user == "leave" && matches!(action, Action::Remove { .. });
    let uid = if leave {
        None
    } else {
        Some(user.parse::<i64>().map_err(|_| missing())?)
    };
    let (uid,username,level):(i64,String,i32)=sqlx::query_as(
        "SELECT a.api_id,a.username,coalesce(forge_project_member_level(m.role),g.access_level)
         FROM accounts a
         LEFT JOIN members m ON m.username=a.username AND m.project_id=$1 AND forge_membership_active(m.expires_at)
         LEFT JOIN group_members g ON $1 IS NULL AND g.username=a.username AND g.namespace_id=$2 AND forge_membership_active(g.expires_at)
         WHERE (a.api_id=$3 OR ($3 IS NULL AND a.username=$4)) AND (m.username IS NOT NULL OR g.username IS NOT NULL)"
    ).bind(source.project).bind(source.namespace).bind(uid).bind(&actor)
      .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    if username == actor && !leave {
        return Err(issues::forbidden());
    }
    let (role, expiry, recursive, unassign) = match action {
        Action::Update { role, expiry } => (Some(role.unwrap_or(level)), expiry, false, false),
        Action::Remove {
            recursive,
            unassign,
        } => (None, None, recursive, unassign),
    };
    if source.project.is_some() {
        let change = match role {
            Some(level) => MemberChange::Set(Role::from_level(level)?),
            None => MemberChange::Remove { required: true },
        };
        let (owner, project) = source.path.rsplit_once('/').ok_or_else(missing)?;
        change_member(&mut tx, &actor, owner, project, &username, change, expiry).await?;
    } else {
        let change = match role {
            Some(level) => groups::Change::Set(level),
            None => groups::Change::Remove {
                skip_subresources: !recursive,
            },
        };
        groups::change_membership(&mut tx, &actor, &id.to_string(), uid, change, expiry).await?;
    }
    if unassign {
        for table in ["issue_assignees", "review_assignees"] {
            sqlx::query(&format!("DELETE FROM {table} a USING projects p,namespaces n
                WHERE a.project_id=p.id AND p.namespace_id=n.id AND coalesce(a.member_name,a.owner_name)=$1
                AND (p.id=$2 OR ($2 IS NULL AND $3=ANY(n.traversal_ids)))"))
                .bind(&username).bind(source.project).bind(source.namespace).execute(&mut *tx).await.map_err(internal)?;
        }
    }
    tx.commit().await.map_err(internal)?;
    Ok(if leave {
        "/dashboard/projects".into()
    } else {
        source.page()
    })
}
