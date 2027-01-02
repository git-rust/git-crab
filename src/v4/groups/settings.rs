//! Render the supported forms from CE groups/edit. The settings panels,
//! validation and confirmation dialogs all run in pages.groups.edit.
use super::{EditGroup, Namespace, lifecycle, transfer};
use crate::{
    App,
    access::{WebResult, internal, missing},
    sessions,
    v4::{bad_request, input::Input},
    web::{Content, escape},
};
use axum::{
    Extension, Json,
    body::Bytes,
    extract::{Path, Query, State},
    http::HeaderMap,
    response::{IntoResponse, Redirect, Response},
};
use chrono::NaiveDate;
use sqlx::PgConnection;
use std::collections::HashMap;

fn checked(selected: bool) -> &'static str {
    if selected { "checked" } else { "" }
}

pub(super) async fn page(
    app: &App,
    conn: &mut PgConnection,
    headers: &HeaderMap,
    group: Namespace,
    csrf: &str,
    can_set: bool,
) -> WebResult<Response> {
    let path = escape(&group.full_path);
    let name = escape(&group.name);
    let group_id = group.id;
    let general = format!(
        include_str!("../../../web/groups/general.html"),
        group_id = group_id,
        csrf = csrf,
        path = path,
        name = name,
        description = escape(group.description.as_deref().unwrap_or_default()),
        private = checked(group.visibility == "private"),
        internal = checked(group.visibility == "internal"),
        public = checked(group.visibility == "public")
    );
    let mfa = if can_set {
        let subgroups = if group.parent_id.is_none() {
            format!(
                include_str!("../../../web/groups/mfa_subgroups.html"),
                checked = checked(group.allow_mfa_for_subgroups)
            )
        } else {
            String::new()
        };
        format!(
            include_str!("../../../web/groups/mfa.html"),
            required = checked(group.require_two_factor_authentication),
            grace = group.two_factor_grace_period,
            subgroups = subgroups
        )
    } else {
        "<p>The top-level group controls two-factor authentication.</p>".to_owned()
    };
    let selected = |level| {
        if group.project_creation_level == level {
            "selected"
        } else {
            ""
        }
    };
    let creation = format!(
        include_str!("../../../web/groups/creation_levels.html"),
        no_one = selected("noone"),
        owners = selected("owner"),
        maintainers = selected("maintainer"),
        developers = selected("developer"),
        subgroup_owners = checked(group.subgroup_creation_level == "owner"),
        subgroup_maintainers = checked(group.subgroup_creation_level == "maintainer")
    );
    let permissions = format!(
        include_str!("../../../web/groups/permissions.html"),
        group_id = group_id,
        path = path,
        csrf = csrf,
        lfs = checked(group.lfs_enabled),
        mfa = mfa,
        creation = creation
    );
    let advanced = advanced(app, conn, &group, csrf).await?;
    let assets = format!(
        r#"<meta name="csrf-token" content="{csrf}">
<link rel="stylesheet" href="/assets/page_bundles/settings-0a85475764aef5d8a80b73119c49c8580f964282e87b0e6ba3802792c53f78e9.css">
<link rel="stylesheet" href="/assets/page_bundles/group_edit-2171a637c53c811810e6757d0f3902286e124297b10579e4d76a6bb9ae50baba.css">"#
    );
    Ok(Extension(Content {
        title: format!("General settings · {}", group.full_name),
        body: format!(
            r#"<h1 class="gl-sr-only">General settings</h1>{general}{permissions}{advanced}"#
        ),
        assets,
        guest: false,
        lang: sessions::page_locale(headers),
    })
    .into_response())
}

async fn advanced(
    app: &App,
    conn: &mut PgConnection,
    g: &Namespace,
    csrf: &str,
) -> WebResult<String> {
    let path = escape(&g.full_path);
    let parent = g
        .full_path
        .rsplit_once('/')
        .map_or("", |(parent, _)| parent);
    let (parent_archived,subgroups,projects,scheduled):(bool,i64,i64,NaiveDate)=sqlx::query_as(
        "SELECT coalesce(forge_group_archived($1),false),
            (SELECT count(*) FROM namespaces WHERE kind='group' AND $2=ANY(traversal_ids) AND id<>$2),
            (SELECT count(*) FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE $2=ANY(n.traversal_ids)),
            (statement_timestamp() AT TIME ZONE 'UTC')::date + forge_deletion_days()"
    ).bind(g.parent_id).bind(g.id).fetch_one(conn).await.map_err(internal)?;
    let date = g.permanent_deletion_date.unwrap_or(scheduled);
    let pending = g.deletion_marked_at.is_some();
    let archive = if g.archived {
        format!(
            r#"<div data-ancestors-archived="{parent_archived}" data-resource-id="{}" data-resource-path="/groups/{path}" data-resource-type="group" id="js-unarchive-settings"></div>"#,
            g.id
        )
    } else {
        format!(
            r#"<div data-marked-for-deletion="{}" data-resource-id="{}" data-resource-path="/groups/{path}" data-resource-type="group" id="js-archive-settings"></div>"#,
            g.pending_deletion, g.id
        )
    };
    let (rename, transfer) = if g.pending_deletion || g.archived {
        (String::new(), String::new())
    } else {
        let mut base = app.origin.to_string();
        if !parent.is_empty() {
            base.push_str(parent);
            base.push('/');
        }
        (
            format!(
                include_str!("../../../web/groups/rename.html"),
                group_id = g.id,
                path = path,
                csrf = csrf,
                base = escape(&base),
                slug = escape(&g.path)
            ),
            format!(
                include_str!("../../../web/groups/transfer.html"),
                path = path,
                csrf = csrf,
                name = escape(&g.name),
                id = g.id
            ),
        )
    };
    let restore = if pending {
        format!(
            include_str!("../../../web/groups/restore.html"),
            date = date,
            path = path,
            csrf = csrf
        )
    } else {
        String::new()
    };
    let delete = if !g.pending_deletion || (pending && g.parent_id.is_some()) {
        let warning = if pending {
            "This action permanently deletes the group, its subgroups, and all their projects."
                .to_owned()
        } else {
            format!(
                "This action will permanently delete this group, including its subgroups and projects, on <strong>{date}</strong>. Scheduled pipelines will not run during deletion."
            )
        };
        format!(
            include_str!("../../../web/groups/delete.html"),
            warning = warning,
            path = path,
            full_name = escape(&g.full_name),
            pending = pending,
            date = date,
            projects = projects,
            subgroups = subgroups
        )
    } else {
        String::new()
    };
    Ok(format!(
        include_str!("../../../web/groups/advanced.html"),
        archive = archive,
        rename = rename,
        transfer = transfer,
        restore = restore,
        delete = delete
    ))
}

// The CE forms share the v4 handlers with API clients. Those handlers acquire
// the group tree lock and recheck ownership against the original numeric ID.
pub(super) async fn apply(
    app: &App,
    headers: HeaderMap,
    g: Namespace,
    fields: &HashMap<String, String>,
) -> WebResult<Response> {
    let field = |key| fields.get(key).map(String::as_str);
    let state = State(app.clone());
    let id = Path(g.id.to_string());
    let redirect = |path: &str| Ok(Redirect::to(path).into_response());
    if field("_method") == Some("delete") {
        let permanent = field("permanently_remove") == Some("true");
        let params = Query(lifecycle::Removal {
            permanently_remove: permanent,
            full_path: Some(g.full_path),
        });
        let _ = lifecycle::delete(state, headers, id, params, Bytes::new()).await?;
        return redirect(if permanent {
            "/dashboard/groups"
        } else {
            "/dashboard/groups/inactive"
        });
    }
    if field("restore") == Some("true") {
        let (_, Json(result)) = lifecycle::restore(state, headers, id).await?;
        return redirect(&format!(
            "/groups/{}",
            result["full_path"].as_str().ok_or_else(missing)?
        ));
    }
    if let Some(parent) = field("new_parent_group_id") {
        let group_id = match parent.parse::<i64>() {
            Ok(-1) => None,
            Ok(n) if n > 0 => Some(n),
            _ => return Err(bad_request("Invalid group transfer target")),
        };
        let _ = transfer::schedule(
            state,
            headers,
            id,
            Query(transfer::Target { group_id }),
            Bytes::new(),
        )
        .await?;
        return redirect("/dashboard/groups");
    }
    let input = if let Some(path) = field("group[path]") {
        EditGroup {
            path: Some(path.to_owned()),
            ..Default::default()
        }
    } else {
        let visibility = match field("group[visibility_level]") {
            Some("0") => "private",
            Some("10") => "internal",
            Some("20") => "public",
            _ => return Err(bad_request("Invalid group visibility")),
        };
        EditGroup {
            name: field("group[name]").map(str::to_owned),
            description: field("group[description]").map(str::to_owned),
            visibility: Some(visibility.to_owned()),
            ..Default::default()
        }
    };
    match super::edit(state, headers, id, Input(input)).await {
        Ok(Json(result)) => redirect(&format!(
            "/groups/{}/-/edit",
            result["full_path"].as_str().ok_or_else(missing)?
        )),
        Err(error) => Ok(error.into_response()),
    }
}
