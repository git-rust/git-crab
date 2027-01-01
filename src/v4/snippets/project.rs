use crate::{
    access::{WebResult, internal, missing},
    v4::{VISIBLE_PROJECTS, find_from_connection, issues::forbidden, lifecycle, wiki::Level},
};
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) struct Scope {
    pub id: Uuid,
    pub api_id: i64,
    pub path: String,
    pub level: i32,
}

impl Scope {
    pub fn location(&self) -> (i64, &str) {
        (self.api_id, &self.path)
    }

    pub async fn load(
        db: &mut PgConnection,
        actor: &str,
        route: Option<&str>,
    ) -> WebResult<Option<Self>> {
        let Some(route) = route else {
            return Ok(None);
        };
        let project = find_from_connection(&mut *db, actor, route, VISIBLE_PROJECTS).await?;
        let access: Level =
            sqlx::query_scalar("SELECT snippets_access_level FROM forge_projects WHERE id=$1")
                .bind(project.id)
                .fetch_optional(db)
                .await
                .map_err(internal)?
                .ok_or_else(missing)?;
        let level = project
            .direct_level
            .max(project.group_level)
            .unwrap_or_default();
        // GitLab allows Guests to read snippets in a project restricted to members.
        if access == Level::Disabled || (access == Level::Private && level < 10) {
            return Err(forbidden());
        }
        Ok(Some(Self {
            id: project.id,
            api_id: project.api_id,
            path: format!("{}/{}", project.owner, project.name),
            level,
        }))
    }

    pub async fn writable(&self, db: &mut PgConnection) -> WebResult<()> {
        lifecycle::writable(db, self.id).await
    }
}
