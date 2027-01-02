use crate::{
    access::{WebError, WebResult, internal},
    reviews::Strategy,
};
use axum::http::StatusCode;
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize, Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum Policy {
    Never,
    Always,
    DefaultOn,
    #[default]
    DefaultOff,
}

impl Policy {
    pub(crate) async fn load(conn: &mut PgConnection, project: Uuid) -> WebResult<Self> {
        sqlx::query_scalar("SELECT squash_option FROM forge_projects WHERE id=$1")
            .bind(project)
            .fetch_one(conn)
            .await
            .map_err(internal)
    }

    pub(crate) fn initial(self, requested: Option<bool>) -> bool {
        self.effective(requested.unwrap_or(self == Self::DefaultOn))
    }

    pub(crate) fn effective(self, preference: bool) -> bool {
        match self {
            Self::Never => false,
            Self::Always => true,
            Self::DefaultOn | Self::DefaultOff => preference,
        }
    }

    pub(crate) fn check(self, strategy: Strategy) -> WebResult<()> {
        if self.effective(strategy == Strategy::Squash) != (strategy == Strategy::Squash) {
            return Err(WebError(
                StatusCode::METHOD_NOT_ALLOWED,
                "Merge strategy conflicts with the target project's squash policy",
            ));
        }
        Ok(())
    }
}
