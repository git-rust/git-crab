//! Server-side contract of the pinned CE project_members and group_members apps.
mod changes;
mod invites;
mod links;

use crate::{
    App,
    access::{WebResult, internal},
    sessions,
    v4::{
        PROJECT_MEMBERSHIP, Project, bad_request, find_from_connection, groups, issues, profiles,
        viewer,
        web_repository::stock_shell::{self, scripts},
    },
    web::{Content, escape},
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Uri, header},
    response::{IntoResponse, Response},
    routing::{get, put},
};
use chrono::{DateTime, NaiveDate, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

const STYLE: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/members-ea3473ec1b219247bb8d710f8590598cc3efef041c331b27dac7a523bb5cb192.css">"#;
const ROLES: [(i32, &str); 6] = [
    (10, "Guest"),
    (15, "Planner"),
    (20, "Reporter"),
    (30, "Developer"),
    (40, "Maintainer"),
    (50, "Owner"),
];

pub(crate) fn browser_routes() -> Router<App> {
    Router::new()
        .route("/{owner}/{project}/-/project_members", get(project_page))
        .route(
            "/{owner}/{project}/-/project_members.json",
            get(project_page),
        )
        .route(
            "/{owner}/{project}/-/project_members/invite_search.json",
            get(project_page),
        )
        .route(
            "/{owner}/{project}/-/group_links/{link}",
            put(links::update).post(links::remove),
        )
        .route(
            "/-/members/{kind}/{source}/{user}",
            put(changes::update).post(changes::remove),
        )
}

async fn project_page(
    State(app): State<App>,
    headers: HeaderMap,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
) -> WebResult<Response> {
    page(&app, &headers, &uri, &format!("{owner}/{name}"), false).await
}

pub(in crate::v4) async fn group_page(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    group: &str,
) -> WebResult<Response> {
    page(app, headers, uri, group, true).await
}

struct Source {
    kind: &'static str,
    id: i64,
    namespace: i64,
    project: Option<Uuid>,
    path: String,
    name: String,
    full_name: String,
    manage: bool,
    invite: bool,
}

impl Source {
    fn project(p: &Project) -> Self {
        let manage = matches!(p.role.as_str(), "maintainer" | "owner");
        Self {
            kind: "project",
            id: p.api_id,
            namespace: p.namespace_id,
            project: Some(p.id),
            path: format!("{}/{}", p.owner, p.name),
            name: p.display_name.clone(),
            full_name: format!("{} / {}", p.namespace_full_name, p.display_name),
            manage,
            invite: manage,
        }
    }
    fn group(g: groups::Namespace) -> Self {
        Self {
            kind: "group",
            id: g.id,
            namespace: g.id,
            project: None,
            manage: g.access_level == 50,
            invite: g.access_level == 50 && g.can_push_initial_commit(),
            path: g.full_path,
            name: g.name,
            full_name: g.full_name,
        }
    }
    fn url(&self) -> String {
        if self.project.is_some() {
            format!("/{}", self.path)
        } else {
            format!("/groups/{}", self.path)
        }
    }
    fn page(&self) -> String {
        format!("{}/-/{}_members", self.url(), self.kind)
    }
    fn member_path(&self) -> String {
        format!("/-/members/{}/{}/:id", self.kind, self.id)
    }
    fn roles(&self, minimum: i32) -> Value {
        let roles = ROLES
            .iter()
            .filter(|(level, _)| *level >= minimum && (*level < 50 || self.project.is_none()))
            .map(|(level, name)| (name.to_string(), json!(level)))
            .collect::<serde_json::Map<_, _>>();
        Value::Object(roles)
    }

    async fn search(&self, app: &App, conn: &mut PgConnection, query: &str) -> WebResult<Response> {
        if !self.invite {
            return Err(issues::forbidden());
        }
        let users:Vec<(i64,String,String)>=sqlx::query_as(
            "SELECT api_id,username,coalesce(display_name,username) FROM accounts a
             WHERE NOT blocked AND NOT resource_bot AND length($1)>0
               AND (strpos(lower(username),lower($1))>0 OR strpos(lower(display_name),lower($1))>0)
               AND NOT EXISTS(SELECT FROM project_membership p WHERE p.id=$2 AND p.actor=a.username AND p.direct_level IS NOT NULL)
               AND NOT EXISTS(SELECT FROM group_members m WHERE $2 IS NULL AND m.namespace_id=$3 AND m.username=a.username AND forge_membership_active(m.expires_at))
             ORDER BY lower(username)=lower($1) DESC,username LIMIT 20"
        ).bind(query).bind(self.project).bind(self.namespace).fetch_all(conn).await.map_err(internal)?;
        let result = users
            .into_iter()
            .map(|(id, username, name)| {
                let mut u = profiles::basic(app, id, &username);
                u["name"] = json!(name);
                u
            })
            .collect::<Vec<_>>();
        Ok(([(header::CACHE_CONTROL, "no-store")], Json(result)).into_response())
    }
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Filters {
    search: String,
    search_direct_members: String,
    search_invited: String,
    search_groups: String,
    groups_page: Option<u32>,
    invited_members_page: Option<u32>,
    page: Option<u32>,
    direct_members_page: Option<u32>,
    sort: String,
    with_inherited_permissions: String,
    max_role: String,
    two_factor: String,
}

impl Filters {
    async fn list(
        &self,
        conn: &mut PgConnection,
        app: &App,
        source: &Source,
        actor: &str,
        direct_tab: bool,
    ) -> WebResult<Value> {
        let (search, page, param) = if direct_tab {
            (
                &self.search_direct_members,
                self.direct_members_page,
                "direct_members_page",
            )
        } else {
            (&self.search, self.page, "page")
        };
        let page = page.unwrap_or(1);
        if page == 0 {
            return Err(bad_request("Invalid members page"));
        }
        let size = if source.project.is_some() { 20_i64 } else { 50 };
        let direct = match self.with_inherited_permissions.as_str() {
            _ if direct_tab => Some(true),
            "exclude" => Some(true),
            "only" => Some(false),
            _ => None,
        };
        let two_factor = match self.two_factor.as_str() {
            "enabled" => Some(true),
            "disabled" => Some(false),
            _ => None,
        };
        let role = self
            .max_role
            .trim_start_matches("static-")
            .parse::<i32>()
            .ok();
        let order = match self.sort.as_str() {
            "name_desc" => "lower(name) DESC",
            "last_joined" => "granted DESC",
            "oldest_joined" => "granted ASC",
            "access_level_asc" => "level ASC",
            "access_level_desc" => "level DESC",
            "oldest_created_user" => "created_at ASC",
            "recent_created_user" => "created_at DESC",
            "recent_sign_in" => "last_sign_in DESC NULLS LAST",
            "oldest_sign_in" => "last_sign_in NULLS LAST",
            "last_activity_on_asc" => "last_activity NULLS LAST",
            "last_activity_on_desc" => "last_activity DESC NULLS LAST",
            _ => "lower(name)",
        };
        let rows: Vec<Row> =
            sqlx::query_as(&include_str!("roster.sql").replace("/* ORDER */", order))
                .bind(source.project)
                .bind(source.namespace)
                .bind(direct)
                .bind(source.manage)
                .bind(actor)
                .bind(search)
                .bind(role)
                .bind(two_factor)
                .bind(size)
                .bind(i64::from(page - 1) * size)
                .fetch_all(conn)
                .await
                .map_err(internal)?;
        let total = rows.first().map_or(0, |r| r.total);
        let members = rows
            .into_iter()
            .map(|r| r.json(app, source))
            .collect::<Vec<_>>();
        Ok(json!({"members":members,"member_path":source.member_path(),
            "pagination":{"current_page":page,"per_page":size,"total_items":total,"param_name":param,"params":{}}}))
    }
}

#[derive(sqlx::FromRow)]
struct Row {
    id: i64,
    name: String,
    username: String,
    has_avatar: bool,
    creator_username: Option<String>,
    creator_name: Option<String>,
    created_at: DateTime<Utc>,
    blocked: bool,
    granted: DateTime<Utc>,
    level: i32,
    direct: bool,
    last_owner: bool,
    inherited: Option<i32>,
    expires_at: Option<NaiveDate>,
    source: Option<String>,
    source_name: Option<String>,
    two_factor: Option<bool>,
    last_activity: Option<NaiveDate>,
    total: i64,
}

fn access_level(level: i32) -> Value {
    let name = ROLES.iter().find(|r| r.0 == level).map(|r| r.1);
    // From CE access_level/constants.js, displayed by the role drawer.
    let description = match level {
        10 => {
            "The Guest role is for users who need visibility into a project or group but should not have the ability to make changes, such as external stakeholders."
        }
        15 => {
            "The Planner role is suitable for team members who need to manage projects and track work items but do not need to contribute code, such as project managers and scrum masters."
        }
        20 => {
            "The Reporter role is suitable for team members who need to stay informed about a project or group but do not actively contribute code."
        }
        30 => {
            "The Developer role gives users access to contribute code while restricting sensitive administrative actions."
        }
        40 => {
            "The Maintainer role is primarily used for managing code reviews, approvals, and administrative settings for projects. This role can also manage project memberships."
        }
        50 => {
            "The Owner role is typically assigned to the individual or team responsible for managing and maintaining the group or creating the project. This role has the highest level of administrative control, and can manage all aspects of the group or project, including managing other Owners."
        }
        _ => "",
    };
    json!({"string_value":name,"integer_value":level,"description":description,"member_role_id":null})
}
impl Row {
    fn json(self, app: &App, s: &Source) -> Value {
        let mut user = profiles::basic(app, self.id, &self.username);
        if !self.has_avatar && !app.gravatar_enabled {
            user["avatar_url"] = Value::Null;
        }
        let creator = self.creator_username.map(
            |name| json!({"name":self.creator_name, "web_url":format!("{}{name}",app.origin)}),
        );
        user["name"] = json!(self.name);
        user["created_at"] = json!(self.created_at);
        user["last_activity_on"] = json!(self.last_activity);
        user["blocked"] = json!(self.blocked);
        user["two_factor_enabled"] = json!(self.two_factor);
        let last_owner = self.last_owner;
        let edit = s.manage && self.direct && !last_owner;
        let src = if self.direct {
            json!({"id":s.id,"full_name":s.full_name,"web_url":s.url()})
        } else {
            json!({"full_name":self.source_name,"web_url":self.source.as_ref().map(|path|format!("/groups/{path}"))})
        };
        json!({"id":self.id,"user":user,"source":src,"created_at":self.granted,"expires_at":self.expires_at,
            "created_by":creator,
            "can_update":edit,"can_remove":edit,"is_last_owner":last_owner,
            "is_direct_member":self.direct,"is_inherited_member":!self.direct,"is_shared_member":false,
            "is_shared_with_group_private":!self.direct && self.source.is_none(),
            "access_level":access_level(self.level),"valid_roles":s.roles(self.inherited.unwrap_or_default()),
            "type":if self.direct && s.project.is_some(){"ProjectMember"}else{"GroupMember"},"state":0,"custom_roles":[]})
    }
}

async fn page(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    path: &str,
    group: bool,
) -> WebResult<Response> {
    let actor = viewer(app, headers).await?;
    if actor.is_empty() {
        return Ok(sessions::redirect_to_login(app, uri));
    }
    let mut tx = issues::snapshot(&app.db).await?;
    let (mut source, project) = if group {
        (
            Source::group(groups::visible_members_group(&mut tx, &actor, path).await?),
            None,
        )
    } else {
        let p = find_from_connection(&mut *tx, &actor, path, PROJECT_MEMBERSHIP).await?;
        (Source::project(&p), Some(p))
    };
    if let Some(id) = source.project
        && source.manage
        && sqlx::query_scalar::<_, bool>(
            "SELECT archived OR deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(namespace_id) OR forge_group_archived(namespace_id)
             FROM forge_projects WHERE id=$1",
        )
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?
    {
        source.manage = false;
        source.invite = false;
    }
    let Query(filters) =
        Query::<Filters>::try_from_uri(uri).map_err(|_| bad_request("Invalid member filters"))?;
    if uri.path().ends_with("/invite_search.json") {
        return source.search(app, &mut tx, &filters.search).await;
    }
    let direct = uri.path().ends_with("project_members.json");
    let list = filters.list(&mut tx, app, &source, &actor, direct).await?;
    if direct {
        return Ok(([(header::CACHE_CONTROL, "no-store")], Json(list)).into_response());
    }
    let empty = json!({"members":[],"pagination":{"total_items":0,"params":{}},"member_path":source.member_path()});
    let roles = ROLES
        .iter()
        .map(|(level, name)| json!({"title":name,"value":format!("static-{level}")}))
        .collect::<Vec<_>>();
    let mut data = json!({"user":list,"group":empty,"invite":empty,"access_request":empty,
        "source_id":source.id,"can_manage_members":source.manage,"can_manage_access_requests":false,
        "can_approve_access_requests":false,"available_roles":roles});
    if source.invite {
        data["invite"] = invites::list(&mut tx, &source, &filters).await?;
    }
    if group {
        data["group_name"] = json!(source.name);
        data["group_path"] = json!(source.path);
        data["placeholder"] = json!({"pagination":{"total_items":0,"awaiting_reassignment_items":0,"reassigned_items":0}});
    } else {
        if let Some(p) = &project {
            data["group"] = links::list(&mut tx, &source, p, &actor, &filters).await?;
        }
        let count: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM project_membership WHERE id=$1 AND direct_level IS NOT NULL",
        )
        .bind(source.project)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        data["project_path"] = json!(source.path);
        data["direct_members"] = json!({"members":[],"member_path":source.member_path(),
            "members_path":format!("{}.json",source.page()),
            "pagination":{"total_items":count,"per_page":20,"param_name":"direct_members_page","params":{}}});
    }
    let (root, ancestors): (i64, Vec<i64>) =
        sqlx::query_as("SELECT traversal_ids[1],traversal_ids FROM namespaces WHERE id=$1")
            .bind(source.namespace)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let lang = sessions::page_locale(headers);
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let heading = if group {
        text("Group members", "Участники группы")
    } else {
        text("Project members", "Участники проекта")
    };
    let kind = source.kind;
    let name = escape(&source.name);
    let (modal, actions, description) = if source.invite {
        let modal = format!(
            include_str!("../../../web/members/invite.html"),
            roles = escape(&source.roles(0).to_string()),
            path = escape(&source.path),
            id = source.id,
            project = !group,
            name = name,
            root = root,
            search = escape(&format!("{}/invite_search.json", source.page()))
        );
        let actions = format!(
            include_str!("../../../web/members/actions.html"),
            project_actions = if group {
                String::new()
            } else {
                format!(
                    include_str!("../../../web/members/project_actions.html"),
                    id = source.id,
                    name = name,
                    label = text("Invite a group", "Пригласить группу"),
                    roles = escape(&source.roles(0).to_string()),
                    path = escape(&source.path),
                    invalid = json!(ancestors),
                    root = root,
                )
            },
            kind = kind,
            label = text("Invite members", "Пригласить участников")
        );
        let prefix = if group {
            text("You're viewing members of", "Участники группы")
        } else {
            text("You can invite a new member to", "Пригласите участника в")
        };
        let suffix = if group {
            "."
        } else {
            text(
                " or invite another group.",
                " или пригласите другую группу.",
            )
        };
        let description = format!(
            r#"<div class="gl-w-full gl-text-subtle" data-testid="page-heading-description">{prefix} <strong>{name}</strong>{suffix}</div>"#
        );
        (modal, actions, description)
    } else {
        (String::new(), String::new(), String::new())
    };
    let body = format!(
        include_str!("../../../web/members/index.html"),
        modal = modal,
        hidden = if source.invite { "" } else { " gl-sr-only" },
        heading = heading,
        actions = actions,
        description = description,
        kind = kind,
        data = escape(&data.to_string()),
        loading = text("Loading", "Загрузка")
    );
    let Some(project) = project else {
        return Ok(Extension(Content {
            title: heading.into(),
            body,
            assets: STYLE.into(),
            guest: false,
            lang,
        })
        .into_response());
    };
    let assets = format!("{STYLE}{}", scripts(&["pages.projects.project_members"]));
    stock_shell::render(
        app,
        &project,
        &actor,
        stock_shell::Page {
            lang,
            active: "members",
            body: &body,
            assets: &assets,
            id: "projects:project_members:index",
            type_id: "",
            title: &format!("{} · {}", text("Members", "Участники"), source.name),
            reference: None,
            globals: None,
        },
    )
    .await
}
