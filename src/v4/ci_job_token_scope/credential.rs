use super::{groups, require_link};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    v4::{environments, issues},
};
use axum::{
    extract::Request,
    http::{HeaderMap, HeaderValue, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use uuid::Uuid;

pub(in crate::v4) struct JobCredential {
    id: i64,
    project: Uuid,
    pub(in crate::v4) actor: String,
    digest: [u8; 32],
}

fn invalid() -> WebError {
    WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized")
}

pub(in crate::v4) async fn job_token_query(mut request: Request, next: Next) -> Response {
    if !request.headers().contains_key("job-token")
        && let Some(token) = request.uri().query().and_then(|query| {
            url::form_urlencoded::parse(query.as_bytes())
                .find_map(|(name, value)| (name == "job_token").then(|| value.into_owned()))
        })
    {
        let Ok(mut value) = HeaderValue::from_str(&token) else {
            return invalid().into_response();
        };
        value.set_sensitive(true);
        request.headers_mut().insert("job-token", value);
    }
    next.run(request).await
}

impl JobCredential {
    pub(in crate::v4) async fn optional(app: &App, headers: &HeaderMap) -> WebResult<Option<Self>> {
        let Some(token) = headers.get("job-token") else {
            return Ok(None);
        };
        if token.is_empty() || token.len() > 512 {
            return Err(invalid());
        }
        let digest: [u8; 32] = Sha256::digest(token.as_bytes()).into();
        let (id, project, actor) = sqlx::query_as(
            "SELECT j.id,p.project_id,coalesce(j.retry_actor,p.actor) FROM ci_jobs j
             JOIN ci_pipelines p ON p.id=j.pipeline_id
             WHERE j.job_token_digest=$1 AND NOT EXISTS(SELECT FROM accounts WHERE username=coalesce(j.retry_actor,p.actor) AND blocked) AND j.status='running' AND j.deadline_at>clock_timestamp()",
        )
        .bind(digest.as_slice())
        .fetch_optional(&app.db)
        .await
        .map_err(internal)?
        .ok_or_else(invalid)?;
        Ok(Some(Self {
            id,
            project,
            actor,
            digest,
        }))
    }

    pub(in crate::v4) async fn lock_scope(
        &self,
        db: &mut PgConnection,
        path: &str,
        ctx: &issues::Context,
        minimum: Permission,
        write: bool,
    ) -> WebResult<Permission> {
        groups::lock_shared(db).await?;
        let destination = ctx.project.id;
        let projects = sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM forge_projects WHERE id=ANY($1) AND ready AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id)
             ORDER BY id FOR SHARE",
        )
        .bind(&[self.project, destination][..])
        .fetch_all(&mut *db)
        .await
        .map_err(internal)?;
        if !projects.contains(&self.project) || !projects.contains(&destination) {
            return Err(missing());
        }
        let source =
            crate::push_access::lock_membership(db, self.project, &self.actor, Permission::Manage)
                .await
                .map_err(|error| {
                    if error.0 == StatusCode::FORBIDDEN {
                        missing()
                    } else {
                        error
                    }
                })?;
        if source < Permission::Read {
            return Err(missing());
        }
        let project = environments::project_for(db, &self.actor, path).await?;
        if project.id != destination {
            return Err(missing());
        }
        let open_read = if self.project != destination
            && minimum == Permission::Read
            && matches!(project.visibility.as_str(), "public" | "internal")
        {
            sqlx::query_scalar(
                "SELECT coalesce(repository_access_level,'enabled')='enabled'
                    AND coalesce(builds_access_level,'enabled')='enabled'
                    AND (visibility='public' OR forge_can_read_internal($2))
                 FROM forge_projects WHERE id=$1",
            )
            .bind(destination)
            .bind(&self.actor)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)?
        } else {
            false
        };
        if self.project != destination && !open_read {
            require_link(db, destination, self.project)
                .await
                .map_err(|error| {
                    if error.0 == StatusCode::NOT_FOUND {
                        WebError(StatusCode::FORBIDDEN, "403 Forbidden")
                    } else {
                        error
                    }
                })?;
        }
        let permission = environments::permission(&project, minimum)?.min(ctx.permission);
        if write && minimum > Permission::Read {
            crate::v4::lifecycle::writable(db, destination).await?;
        }
        Ok(permission)
    }

    pub(in crate::v4) async fn lock_job(&self, db: &mut PgConnection) -> WebResult<()> {
        sqlx::query(
            "SELECT FROM ci_jobs j JOIN accounts u ON u.username=$3 AND NOT u.blocked WHERE j.id=$1 AND j.job_token_digest=$2
             AND j.status='running' AND j.deadline_at>clock_timestamp() FOR SHARE",
        )
        .bind(self.id)
        .bind(self.digest.as_slice())
        .bind(&self.actor)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .ok_or_else(invalid)?;
        Ok(())
    }
}
