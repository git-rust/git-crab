use super::Namespace;
use crate::{
    access::{WebError, WebResult, internal},
    v4::{input::WriteResult, parameter_error},
};
use axum::{Json, http::StatusCode};
use serde::Serialize;
use serde_json::{Value, json};
use sqlx::PgConnection;

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Setting {
    Enabled,
    DisabledAndOverridable,
    DisabledAndUnoverridable,
}

impl Namespace {
    pub(super) fn shared_runners_setting(&self) -> Setting {
        if self.shared_runners_enabled {
            Setting::Enabled
        } else if self.allow_descendants_override_disabled_shared_runners {
            Setting::DisabledAndOverridable
        } else {
            Setting::DisabledAndUnoverridable
        }
    }
}

impl Setting {
    pub(super) fn stricter_than(self, other: Self) -> bool {
        match self {
            Self::Enabled => false,
            Self::DisabledAndOverridable => other == Self::Enabled,
            Self::DisabledAndUnoverridable => other != self,
        }
    }

    pub(super) async fn apply(self, conn: &mut PgConnection, group: &Namespace) -> WebResult<()> {
        // Allowing overrides on an already disabled group leaves its descendants alone.
        // On the first disable, each descendant keeps its own override flag.
        let overridable = self == Self::DisabledAndOverridable;
        let cascade = !overridable || group.shared_runners_enabled;
        sqlx::query(
            "UPDATE namespaces SET shared_runners_enabled=$2,
                allow_descendants_override_disabled_shared_runners=
                    $3 AND (id=$1 OR allow_descendants_override_disabled_shared_runners)
             WHERE kind='group' AND (id=$1 OR ($4 AND traversal_ids @> ARRAY[$1::bigint]))",
        )
        .bind(group.id)
        .bind(self == Self::Enabled)
        .bind(overridable)
        .bind(cascade)
        .execute(&mut *conn)
        .await
        .map_err(internal)?;
        if cascade {
            sqlx::query("SET LOCAL forge.inherit_shared_runners = 'on'")
                .execute(&mut *conn)
                .await
                .map_err(internal)?;
            sqlx::query(
                "UPDATE forge_projects p SET shared_runners_enabled=$2
                 FROM namespaces n WHERE n.id=p.namespace_id AND n.traversal_ids @> ARRAY[$1::bigint]
                   AND p.shared_runners_enabled<>$2",
            )
            .bind(group.id)
            .bind(self == Self::Enabled)
            .execute(&mut *conn)
            .await
            .map_err(internal)?;
            sqlx::query("SET LOCAL forge.inherit_shared_runners = DEFAULT")
                .execute(conn)
                .await
                .map_err(internal)?;
        }
        Ok(())
    }
}

pub(super) async fn edit(
    conn: &mut PgConnection,
    group: &Namespace,
    raw: Value,
) -> WriteResult<()> {
    let setting = match raw.as_str() {
        Some("enabled") => Setting::Enabled,
        Some("disabled_and_overridable") => Setting::DisabledAndOverridable,
        Some("disabled_and_unoverridable") => Setting::DisabledAndUnoverridable,
        Some(_) => {
            return Err(
                parameter_error("shared_runners_setting does not have a valid value").into(),
            );
        }
        None => return Err(parameter_error("shared_runners_setting is invalid").into()),
    };
    if group.archived || group.pending_deletion {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"message":{"update_shared_runners":["Operation not allowed"]}})),
        )
            .into());
    }
    // Disabling an ancestor can leave an existing override below a now-strict parent.
    if let Some(parent) = group.parent_id
        && setting != group.shared_runners_setting()
        && setting != Setting::DisabledAndUnoverridable
        && sqlx::query_scalar::<_, bool>(
            "SELECT NOT shared_runners_enabled AND NOT allow_descendants_override_disabled_shared_runners
             FROM namespaces WHERE id=$1",
        )
        .bind(parent)
        .fetch_one(&mut *conn)
        .await
        .map_err(internal)?
    {
        let (field, label, reason) = if setting == Setting::Enabled {
            (
                "shared_runners_enabled",
                "Shared runners enabled",
                "cannot be enabled because parent group has shared Runners disabled",
            )
        } else {
            (
                "allow_descendants_override_disabled_shared_runners",
                "Allow descendants override disabled shared runners",
                "cannot be enabled because parent group does not allow it",
            )
        };
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"message": {
                (field): [reason],
                "update_shared_runners": [format!("Validation failed: {label} {reason}")]
            }})),
        )
            .into());
    }
    setting.apply(conn, group).await?;
    Ok(())
}

pub(crate) const PROJECT_DENIED: &str = "cannot be enabled because parent group does not allow it";

// Callers hold the namespace lock through the project reservation.
pub(crate) async fn for_new_project(
    conn: &mut PgConnection,
    owner: &str,
    requested: Option<bool>,
) -> WebResult<bool> {
    let (enabled, overridable): (bool, bool) = sqlx::query_as(
        "SELECT shared_runners_enabled,allow_descendants_override_disabled_shared_runners
         FROM namespaces WHERE full_path=$1",
    )
    .bind(owner)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if requested == Some(true) && !enabled && !overridable {
        return Err(WebError(StatusCode::BAD_REQUEST, PROJECT_DENIED));
    }
    Ok(requested.unwrap_or(enabled))
}

pub(crate) async fn validate_project_enable(
    conn: &mut PgConnection,
    project: uuid::Uuid,
) -> WebResult<()> {
    let allowed: bool = sqlx::query_scalar(
        "SELECT n.shared_runners_enabled OR n.allow_descendants_override_disabled_shared_runners
         FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$1",
    )
    .bind(project)
    .fetch_one(conn)
    .await
    .map_err(internal)?;
    if !allowed {
        return Err(WebError(StatusCode::BAD_REQUEST, PROJECT_DENIED));
    }
    Ok(())
}
