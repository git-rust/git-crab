//! Mount the pinned CE shared/boards/show template for project and group boards.
use super::{Board, Parent, Scope, find, insert, reader};
use crate::{
    App,
    access::{WebResult, internal, missing},
    sessions::page_locale,
    v4::web_repository::stock_shell::scripts,
    v4::{groups, web_repository::stock_shell},
    web::{Content, escape},
};
use axum::{
    Extension,
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use sqlx::PgConnection;

async fn first(db: &mut PgConnection, scope: Scope, actor: &str) -> WebResult<Option<Board>> {
    sqlx::query_as(
        "SELECT b.id,b.name,b.hide_backlog_list,b.hide_closed_list FROM project_boards b
         LEFT JOIN board_visits v ON v.board_id=b.id AND v.username=$1
         WHERE b.project_id=$2 OR b.group_id=$3
         ORDER BY v.visited_at DESC NULLS LAST,b.id LIMIT 1",
    )
    .bind(actor)
    .bind(scope.project())
    .bind(scope.group())
    .fetch_optional(db)
    .await
    .map_err(internal)
}

// CE initializes a single Development board on first visit. Serialize that
// one-time operation on its owner and recheck after concurrent first visits.
async fn default_board(db: &mut PgConnection, scope: Scope, actor: &str) -> WebResult<Board> {
    if let Some(board) = first(db, scope, actor).await? {
        return Ok(board);
    }
    let lock = match scope {
        Scope::Group(id) => {
            sqlx::query("SELECT id FROM namespaces WHERE id=$1 FOR NO KEY UPDATE").bind(id)
        }
        Scope::Project(id) => {
            sqlx::query("SELECT id FROM forge_projects WHERE id=$1 FOR NO KEY UPDATE").bind(id)
        }
    };
    lock.fetch_optional(&mut *db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    if let Some(board) = first(db, scope, actor).await? {
        return Ok(board);
    }
    insert(db, scope, "Development".into()).await
}

pub(crate) async fn page(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    parent: Parent,
    board: Option<&str>,
) -> WebResult<Response> {
    let actor = crate::v4::viewer(app, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let (scope, project) =
        reader(&mut tx, &actor, id, parent)
            .await
            .map_err(|error| match error.0 {
                StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED => missing(),
                _ => error,
            })?;
    let explicit = board.is_some();
    let board = match board {
        Some(id) => {
            let id = id
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or_else(missing)?;
            find(&mut tx, scope, id).await?.ok_or_else(missing)?
        }
        None => default_board(&mut tx, scope, &actor).await?,
    };
    if explicit && !actor.is_empty() {
        sqlx::query(
            "INSERT INTO board_visits(username,board_id) VALUES($1,$2)
             ON CONFLICT(username,board_id) DO UPDATE SET visited_at=excluded.visited_at",
        )
        .bind(&actor)
        .bind(board.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    let (resource, level, writable, multiple, name, full_path) = if let Some(p) = &project {
        let writable: bool = sqlx::query_scalar(
            "SELECT NOT archived AND deletion_marked_at IS NULL
             AND NOT forge_group_pending_deletion(namespace_id)
             AND NOT forge_group_archived(namespace_id) FROM forge_projects WHERE id=$1",
        )
        .bind(p.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        (
            "project",
            p.direct_level.max(p.group_level).unwrap_or_default(),
            writable,
            true,
            p.display_name.clone(),
            format!("{}/{}", p.owner, p.name),
        )
    } else {
        let group = groups::planning(&mut tx, &actor, id).await?;
        (
            "group",
            group.access_level,
            !group.archived,
            false,
            group.name,
            group.full_path,
        )
    };
    // A project planner can move that project's issues on a group board
    // without permission to reconfigure the group's lists.
    let can_plan = !actor.is_empty() && level >= 15 && writable;
    let can_move = if let Some(group) = scope.group()
        && !can_plan
        && !actor.is_empty()
        && writable
    {
        sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_membership p
             WHERE p.actor=$1 AND forge_project_in_group(p.id,$2)
             AND greatest(p.direct_level,p.group_level)>=15 AND forge_issues_available(p.id,$1))",
        )
        .bind(&actor)
        .bind(group)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?
    } else {
        can_plan
    };
    tx.commit().await.map_err(internal)?;
    let lang = page_locale(headers);
    let heading = if lang == "ru" {
        "Доски задач"
    } else {
        "Issue Boards"
    };
    let title = format!("{} · {heading} · {name}", board.name);
    let signed_in = !actor.is_empty();
    let disabled = !can_move;
    let can_report = signed_in && writable;
    let can_create_label = can_plan && (project.is_some() || level >= 30);
    let path = escape(&full_path);
    let base = if project.is_some() {
        format!("/{path}/-")
    } else {
        format!("/groups/{path}/-")
    };
    let namespace_data = project
        .as_ref()
        .map(|p| {
            format!(
                r#"data-wi-default-branch="{}" data-wi-project-namespace-full-path="{}""#,
                escape(&p.default_branch),
                escape(&p.owner)
            )
        })
        .unwrap_or_else(|| format!(r#"data-wi-group-path="{path}""#));
    let body = format!(
        r#"<h1 class="gl-sr-only">{heading}</h1>
<div id="js-issuable-board-app" data-board-id="{}" data-board-type="Board" data-root-path="/"
 data-full-path="{path}" data-parent="{resource}" data-board-base-url="{base}/boards"
 data-can-update="{can_plan}" data-can-admin-board="{can_plan}" data-can-admin-list="{can_plan}"
 data-disabled="{disabled}" data-has-missing-boards="false" data-multiple-boards-available="{multiple}"
 data-time-tracking-limit-to-hours="false" data-labels-manage-path="{base}/labels" data-releases-fetch-path="{base}/releases"
 data-wi-full-path="{path}" data-wi-is-signed-in="{signed_in}" data-wi-can-edit="{can_plan}"
 data-wi-show-new-work-item="{can_report}" data-wi-can-create-label="{can_create_label}" data-wi-labels-manage-path="{base}/labels"
 data-wi-issues-list-path="{base}/issues" data-wi-new-issue-path="{base}/issues/new" data-wi-time-tracking-limit-to-hours="false"
 data-wi-register-path="/users/sign_up?redirect_to_referer=yes" data-wi-sign-in-path="/users/sign_in?redirect_to_referer=yes"
 data-wi-autocomplete-award-emojis-path="/-/autocomplete/award_emojis" {namespace_data}></div>"#,
        board.id
    );
    let assets = format!(
        r#"<link rel="stylesheet" href="/assets/page_bundles/boards-76abc858d21e6dca8f910d198adffbcd6a8fe5e8f86e544fa639ff5950353809.css">
<link rel="stylesheet" href="/assets/page_bundles/labels-b0b5ba3e5f6e1a541667c57dea134c151fd0ff3823e3218246f5147a12654fbf.css">{}"#,
        if project.is_some() {
            scripts(&["pages.projects.boards"])
        } else {
            String::new()
        }
    );
    if let Some(project) = project {
        return stock_shell::render(
            app,
            &project,
            &actor,
            stock_shell::Page {
                lang,
                active: "boards",
                body: &body,
                assets: &assets,
                id: if explicit {
                    "projects:boards:show"
                } else {
                    "projects:boards:index"
                },
                type_id: &board.id.to_string(),
                title: &title,
                reference: None,
                globals: None,
            },
        )
        .await;
    }
    Ok(Extension(Content {
        title,
        body,
        assets,
        guest: !signed_in,
        lang,
    })
    .into_response())
}
