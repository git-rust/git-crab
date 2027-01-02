use super::{WebError, WebResult, internal};
use async_graphql::Enum;
use axum::{
    extract::Request,
    http::{Method, StatusCode},
    middleware::Next,
    response::Response,
};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;

#[derive(Clone, Copy, Debug, Deserialize, Enum, Eq, PartialEq, Serialize)]
#[graphql(name = "AccessTokenGranularScopeAccess")]
pub(crate) enum Access {
    PersonalProjects,
    AllMemberships,
    SelectedMemberships,
    User,
    Instance,
}

#[derive(Clone, Copy, Debug, Enum, Eq, PartialEq)]
#[graphql(name = "PermissionBoundary")]
pub(crate) enum Boundary {
    Group,
    Project,
    User,
    Instance,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "type", content = "id")]
pub(crate) enum Resource {
    Group(i64),
    Project(i64),
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub(crate) struct Grant {
    pub access: Access,
    pub resource: Option<Resource>,
    #[serde(deserialize_with = "stored_permissions")]
    pub permissions: Vec<String>,
}

// Older Forge tokens stored this spelling in JSONB. New requests pass
// through GranularScopeInput and must use the CE permission name.
fn stored_permissions<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Vec<String>, D::Error> {
    let mut permissions = Vec::<String>::deserialize(deserializer)?;
    for name in &mut permissions {
        if name == "read_tag" {
            *name = "read_repository_tag".into();
        }
    }
    Ok(permissions)
}

pub(crate) struct Permission {
    pub name: &'static str,
    pub action: &'static str,
    pub category: &'static str,
    pub resource: &'static str,
    pub description: &'static str,
    pub boundaries: &'static [Boundary],
}

pub(crate) const PERMISSIONS: &[Permission] = &[
    Permission {
        name: "read_project",
        action: "read",
        category: "projects",
        resource: "project",
        description: "Grants the ability to read projects",
        boundaries: &[Boundary::Group, Boundary::Project, Boundary::User],
    },
    Permission {
        name: "read_group",
        action: "read",
        category: "groups",
        resource: "group",
        description: "Grants the ability to read a group",
        boundaries: &[Boundary::Group, Boundary::User],
    },
    Permission {
        name: "read_metadata",
        action: "read",
        category: "system_access",
        resource: "metadata",
        description: "Grants the ability to read metadata",
        boundaries: &[Boundary::Instance],
    },
    Permission {
        name: "read_user",
        action: "read",
        category: "system_access",
        resource: "user",
        description: "Grants the ability to read user information",
        boundaries: &[Boundary::Instance, Boundary::User],
    },
    Permission {
        name: "read_repository",
        action: "read",
        category: "repository",
        resource: "repository",
        description: "Grants the ability to read repositories contents and metadata",
        boundaries: &[Boundary::Project],
    },
    Permission {
        name: "read_branch",
        action: "read",
        category: "repository",
        resource: "branch",
        description: "Grants the ability to read a branch",
        boundaries: &[Boundary::Project],
    },
    Permission {
        name: "read_repository_health",
        action: "read",
        category: "repository",
        resource: "repository_health",
        description: "Grants the ability to read repository health",
        boundaries: &[Boundary::Project],
    },
    Permission {
        name: "read_repository_tag",
        action: "read",
        category: "repository",
        resource: "repository_tag",
        description: "Grants the ability to read repository tags",
        boundaries: &[Boundary::Project],
    },
    Permission {
        name: "download_code",
        action: "download",
        category: "repository",
        resource: "code",
        description: "Grants the ability to pull/clone code from a repository via Git",
        boundaries: &[Boundary::Project],
    },
    Permission {
        name: "push_code",
        action: "push",
        category: "repository",
        resource: "code",
        description: "Grants the ability to push code to a repository via Git",
        boundaries: &[Boundary::Project],
    },
];

pub(crate) fn permission(name: &str) -> Option<&'static Permission> {
    PERMISSIONS
        .iter()
        .find(|permission| permission.name == name)
}

pub(crate) async fn validate(db: &mut PgConnection, actor: &str, grant: &Grant) -> WebResult<()> {
    let bad_grant = || {
        WebError(
            StatusCode::BAD_REQUEST,
            "Invalid granular token permissions for this boundary",
        )
    };
    let boundary = match (grant.access, grant.resource) {
        (Access::SelectedMemberships, Some(Resource::Group(id))) => {
            if !sqlx::query_scalar("SELECT EXISTS(SELECT FROM namespace_membership WHERE actor=$1 AND namespace_id=$2)")
                .bind(actor).bind(id).fetch_one(&mut *db).await.map_err(internal)? {
                return Err(super::missing());
            }
            Boundary::Group
        }
        (Access::SelectedMemberships, Some(Resource::Project(id))) => {
            if !sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM project_membership WHERE actor=$1 AND api_id=$2)",
            )
            .bind(actor)
            .bind(id)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)?
            {
                return Err(super::missing());
            }
            Boundary::Project
        }
        (Access::PersonalProjects | Access::AllMemberships, None) => Boundary::Project,
        (Access::User, None) => Boundary::User,
        (Access::Instance, None) => Boundary::Instance,
        _ => return Err(bad_grant()),
    };
    if grant.permissions.is_empty()
        || grant.permissions.len() > PERMISSIONS.len()
        || grant.permissions.iter().any(|name| {
            permission(name).is_none_or(|permission| {
                !permission.boundaries.contains(&boundary)
                    && !((boundary == Boundary::Group || grant.access == Access::AllMemberships)
                        && permission.boundaries.contains(&Boundary::Project))
                    && !(grant.access == Access::AllMemberships
                        && permission.boundaries.contains(&Boundary::Group))
            })
        })
    {
        return Err(bad_grant());
    }
    Ok(())
}

#[derive(Clone)]
enum Target {
    Instance,
    User,
    UserById(i64),
    Project(String),
    Group(String),
}

#[derive(Clone)]
struct Operation {
    permission: &'static str,
    target: Target,
    git: bool,
}

tokio::task_local! { static OPERATION: Option<Operation>; }

pub(crate) async fn metadata_query<T>(query: impl Future<Output = T>) -> T {
    OPERATION
        .scope(
            Some(Operation {
                permission: "read_metadata",
                target: Target::Instance,
                git: false,
            }),
            query,
        )
        .await
}

pub(crate) async fn scope(request: Request, next: Next) -> Response {
    let operation = operation(request.method(), request.uri());
    OPERATION.scope(operation, next.run(request)).await
}

fn operation(method: &Method, uri: &axum::http::Uri) -> Option<Operation> {
    let read = *method == Method::GET || *method == Method::HEAD;
    let path = uri.path();
    if let Some(api) = path.strip_prefix("/api/v4/") {
        if !read {
            return None;
        }
        let mut segments = api.split('/');
        let kind = segments.next()?;
        let key = segments.next();
        let remainder = segments.collect::<Vec<_>>();
        let key = || {
            Some(
                percent_encoding::percent_decode_str(key?)
                    .decode_utf8()
                    .ok()?
                    .into_owned(),
            )
        };
        let (permission, target) = match (kind, remainder.as_slice()) {
            ("metadata" | "version", []) if api == kind => ("read_metadata", Target::Instance),
            ("user", []) if api == "user" => ("read_user", Target::User),
            ("users", []) => ("read_user", Target::UserById(key()?.parse().ok()?)),
            ("groups", []) => ("read_group", Target::Group(key()?)),
            ("projects", [] | ["users"]) => ("read_project", Target::Project(key()?)),
            ("projects", ["repository", "branches"] | ["repository", "branches", _]) => {
                ("read_branch", Target::Project(key()?))
            }
            ("projects", ["repository", "health"]) => {
                ("read_repository_health", Target::Project(key()?))
            }
            ("projects", ["repository", "tags"] | ["repository", "tags", _]) => {
                ("read_repository_tag", Target::Project(key()?))
            }
            (
                "projects",
                [
                    "repository",
                    "tree" | "archive" | "compare" | "contributors",
                ]
                | ["repository", "blobs" | "files", _]
                | ["repository", "blobs" | "files", _, "raw" | "blame"],
            ) => ("read_repository", Target::Project(key()?)),
            _ => return None,
        };
        return Some(Operation {
            permission,
            target,
            git: false,
        });
    }
    let (repo, command) = path.rsplit_once(".git/")?;
    let command = match (read, command) {
        (true, "info/refs") => {
            url::form_urlencoded::parse(uri.query()?.as_bytes())
                .find(|(name, _)| name == "service")?
                .1
        }
        (false, "git-upload-pack" | "git-receive-pack") if *method == Method::POST => {
            command.into()
        }
        _ => return None,
    };
    let permission = match command.as_ref() {
        "git-upload-pack" => "download_code",
        "git-receive-pack" => "push_code",
        _ => return None,
    };
    let route = percent_encoding::percent_decode_str(repo.strip_prefix('/')?)
        .decode_utf8()
        .ok()?
        .into_owned();
    Some(Operation {
        permission,
        target: Target::Project(route),
        git: true,
    })
}

pub(super) async fn allows(
    db: &mut PgConnection,
    actor: &str,
    grants: &[Grant],
    scopes: Option<&[&str]>,
) -> WebResult<bool> {
    let Some(operation) = OPERATION.try_with(Clone::clone).ok().flatten() else {
        return Ok(false);
    };
    if scopes.is_some_and(|scopes| {
        if operation.git {
            !scopes
                .iter()
                .any(|scope| matches!(*scope, "read_repository" | "write_repository"))
        } else {
            !scopes
                .iter()
                .any(|scope| matches!(*scope, "api" | "read_api"))
        }
    }) {
        return Ok(false);
    }
    let grants = grants.iter().filter(|grant| {
        grant
            .permissions
            .iter()
            .any(|name| name == operation.permission)
    });
    match operation.target {
        Target::Instance => Ok(grants
            .into_iter()
            .any(|grant| grant.access == Access::Instance)),
        Target::User => Ok(grants
            .into_iter()
            .any(|grant| matches!(grant.access, Access::User | Access::Instance))),
        Target::UserById(id) => {
            let mine: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM accounts WHERE username=$1 AND api_id=$2)",
            )
            .bind(actor)
            .bind(id)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)?;
            Ok(grants.into_iter().any(|grant| {
                grant.access == Access::Instance || (mine && grant.access == Access::User)
            }))
        }
        Target::Project(key) => {
            let (owner, name) = key.rsplit_once('/').unwrap_or(("", ""));
            let row: Option<(i64, Vec<i64>, bool, bool, bool)> = sqlx::query_as(
                "SELECT p.api_id,ARRAY(SELECT m.namespace_id FROM namespace_membership m
                     WHERE m.actor=$1 AND m.namespace_id=ANY(n.traversal_ids)),coalesce(n.kind='user' AND n.personal_owner=$1,false),
                     EXISTS(SELECT FROM project_membership m WHERE m.actor=$1 AND m.id=p.id),
                     p.visibility='public' AND forge_repository_code_readable(p.id,'')
                 FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
                 WHERE p.ready AND (p.api_id=$2 OR p.id=forge_project_for_route($3,$4))",
            ).bind(actor).bind(key.parse::<i64>().ok()).bind(owner).bind(name)
            .fetch_optional(&mut *db).await.map_err(internal)?;
            let Some((id, parents, personal, member, public_code)) = row else {
                return Ok(false);
            };
            Ok((operation.permission == "download_code" && public_code)
                || grants
                    .into_iter()
                    .any(|grant| match (grant.access, grant.resource) {
                        (Access::PersonalProjects, None) => personal,
                        (Access::AllMemberships, None) => member,
                        (Access::SelectedMemberships, Some(Resource::Project(project))) => {
                            member && project == id
                        }
                        (Access::SelectedMemberships, Some(Resource::Group(group))) => {
                            member && parents.contains(&group)
                        }
                        _ => false,
                    }))
        }
        Target::Group(key) => {
            let row: Option<(Vec<i64>,bool)> = sqlx::query_as(
                "SELECT ARRAY(SELECT m.namespace_id FROM namespace_membership m WHERE m.actor=$1 AND m.namespace_id=ANY(n.traversal_ids)),
                    EXISTS(SELECT FROM namespace_membership m WHERE m.actor=$1 AND m.namespace_id=n.id)
                 FROM namespaces n WHERE n.kind='group' AND (n.id=$2 OR n.full_path=$3)",
            ).bind(actor).bind(key.parse::<i64>().ok()).bind(&key).fetch_optional(&mut *db).await.map_err(internal)?;
            let Some((parents, member)) = row else {
                return Ok(false);
            };
            Ok(member && grants.into_iter().any(|grant| grant.access==Access::AllMemberships
                || matches!(grant.resource,Some(Resource::Group(group)) if parents.contains(&group))))
        }
    }
}
