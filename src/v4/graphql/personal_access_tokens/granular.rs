use super::IsoDate;
use crate::{
    access::granular::{self, Access, Boundary, Grant, Resource},
    v4::{
        self, admin_accounts,
        graphql::{ApiRequest, ProjectObject, boards, graphql_error, sidebar::Namespace},
    },
};
use async_graphql::{Context, Error, ID, InputObject, Object, Result, SimpleObject};
use axum::http::StatusCode;

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct AccessTokenPermission {
    name: &'static str,
    action: &'static str,
    description: &'static str,
    category: &'static str,
    category_name: &'static str,
    resource: &'static str,
    resource_name: &'static str,
    resource_description: &'static str,
    boundaries: Vec<Boundary>,
}

pub(super) struct AccessTokenGranularScope(pub(super) Grant);

#[Object]
impl AccessTokenGranularScope {
    async fn access(&self) -> Access {
        self.0.access
    }

    async fn group(&self, ctx: &Context<'_>) -> Result<Option<boards::GroupObject>> {
        let Some(Resource::Group(id)) = self.0.resource else {
            return Ok(None);
        };
        boards::group(ctx, ID(id.to_string())).await
    }

    async fn project(&self, ctx: &Context<'_>) -> Result<Option<ProjectObject>> {
        let Some(Resource::Project(id)) = self.0.resource else {
            return Ok(None);
        };
        let request = ctx.data::<ApiRequest>()?;
        match v4::find_from(
            &request.app,
            &request.actor,
            &id.to_string(),
            v4::VISIBLE_PROJECTS,
        )
        .await
        {
            Ok(project) => Ok(Some(ProjectObject::new(project))),
            Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(None),
            Err(error) => Err(graphql_error(error)),
        }
    }

    async fn namespace(&self, ctx: &Context<'_>) -> Result<Option<Namespace>> {
        if let Some(group) = self.group(ctx).await? {
            return Ok(Some(Namespace::Group(group.0)));
        }
        Ok(self
            .project(ctx)
            .await?
            .map(|project| Namespace::project(project.0)))
    }

    async fn permissions(&self) -> Option<Vec<AccessTokenPermission>> {
        Some(
            self.0
                .permissions
                .iter()
                .filter_map(|name| granular::permission(name))
                .map(permission_details)
                .collect(),
        )
    }
}

pub(in crate::v4::graphql) fn permissions() -> Vec<AccessTokenPermission> {
    granular::PERMISSIONS
        .iter()
        .map(permission_details)
        .collect()
}

fn permission_details(permission: &granular::Permission) -> AccessTokenPermission {
    AccessTokenPermission {
        name: permission.name,
        action: permission.action,
        description: permission.description,
        category: permission.category,
        category_name: match permission.category {
            "groups" => "Groups",
            "projects" => "Projects",
            "system_access" => "System Access",
            _ => "Repository",
        },
        resource: permission.resource,
        resource_name: match permission.resource {
            "project" => "Project",
            "group" => "Group",
            "user" => "User",
            "metadata" => "Metadata",
            "branch" => "Branch",
            "repository_tag" => "Repository Tag",
            "repository_health" => "Repository Health",
            "code" => "Code",
            _ => "Repository",
        },
        resource_description: match permission.resource {
            "project" => {
                "Grants the ability to archive, create, delete, fork, read, share, transfer, and update projects."
            }
            "group" => {
                "Grants the ability to archive, create, delete, read, share, transfer, and update groups."
            }
            "user" => {
                "Grants the ability to activate, approve, ban, block, create, deactivate, delete, disable two factor, follow, read, reject, transfer, unban, unblock, unfollow, and update users."
            }
            "branch" => "Grants the ability to create, delete, protect, and read branches.",
            "repository_tag" => "Grants the ability to create, delete, and read repository tags.",
            "repository" => "Grants the ability to create, delete, read, and update repositories.",
            "metadata" => "Grants the ability to read instance metadata.",
            "code" => "Grants the ability to download, push, and read code via Git.",
            _ => permission.description,
        },
        boundaries: permission.boundaries.to_vec(),
    }
}

#[derive(InputObject)]
struct GranularScopeInput {
    permissions: Vec<String>,
    access: Access,
    resource_ids: Option<Vec<ID>>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct PersonalAccessTokenCreateInput {
    name: String,
    description: Option<String>,
    expires_at: Option<IsoDate>,
    #[graphql(default)]
    sudo: bool,
    granular_scopes: Vec<GranularScopeInput>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct PersonalAccessTokenCreatePayload {
    token: Option<String>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: PersonalAccessTokenCreateInput,
) -> Result<PersonalAccessTokenCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (token, errors) = if input.sudo {
        (
            None,
            vec!["Sudo is unavailable for personal access tokens".into()],
        )
    } else {
        let mut grants = Vec::new();
        for scope in input.granular_scopes {
            let mut ids = scope.resource_ids.unwrap_or_default();
            if ids.is_empty() {
                grants.push(Grant {
                    access: scope.access,
                    resource: None,
                    permissions: scope.permissions,
                });
                continue;
            }
            ids.sort_unstable_by(|a, b| a.as_str().cmp(b.as_str()));
            ids.dedup();
            for id in ids {
                let resource = id
                    .as_str()
                    .strip_prefix("gid://gitlab/Group/")
                    .and_then(|id| id.parse().ok())
                    .map(Resource::Group)
                    .or_else(|| {
                        id.as_str()
                            .strip_prefix("gid://gitlab/Project/")
                            .and_then(|id| id.parse().ok())
                            .map(Resource::Project)
                    })
                    .ok_or_else(|| Error::new("Invalid project or group global ID"))?;
                grants.push(Grant {
                    access: scope.access,
                    resource: Some(resource),
                    permissions: scope.permissions.clone(),
                });
            }
        }
        match admin_accounts::issue_granular_browser(
            &request.app,
            &request.headers,
            &input.name,
            input.description.as_deref(),
            input.expires_at.map(|date| date.0),
            grants,
        )
        .await
        {
            Ok(secret) => (Some(secret), vec![]),
            Err(crate::access::WebError(StatusCode::BAD_REQUEST, message)) => {
                (None, vec![message.into()])
            }
            Err(error) => return Err(graphql_error(error)),
        }
    };
    Ok(PersonalAccessTokenCreatePayload {
        token,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}
