use crate::{
    access::{WebError, WebResult, internal},
    reviews::Strategy,
    squash,
};
use axum::http::StatusCode;
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum Method {
    Ff,
    RebaseMerge,
    Merge,
}

impl Method {
    pub(crate) fn requires_linear(self) -> bool {
        self != Self::Merge
    }
    pub(crate) fn merge_commit(self) -> bool {
        self != Self::Ff
    }
}

#[derive(sqlx::FromRow, Clone, Copy)]
pub(crate) struct Settings {
    pub(crate) squash_option: squash::Policy,
    pub(crate) merge_method: Option<Method>,
}

impl Settings {
    pub(crate) async fn load(db: &mut PgConnection, project: Uuid) -> WebResult<Self> {
        sqlx::query_as("SELECT squash_option,merge_method FROM forge_projects WHERE id=$1")
            .bind(project)
            .fetch_one(db)
            .await
            .map_err(internal)
    }
    pub(crate) fn plain_merge_commit(self) -> bool {
        self.merge_method.is_some_and(Method::merge_commit)
    }
    pub(crate) fn strategy(
        self,
        explicit: Option<Strategy>,
        squash: Option<bool>,
        preference: bool,
    ) -> WebResult<Strategy> {
        if explicit
            .zip(squash)
            .is_some_and(|(strategy, flag)| (strategy == Strategy::Squash) != flag)
        {
            return Err(WebError(
                StatusCode::BAD_REQUEST,
                "Conflicting squash and strategy parameters",
            ));
        }
        let strategy = explicit.unwrap_or_else(|| {
            if squash.unwrap_or(self.squash_option.effective(preference)) {
                Strategy::Squash
            } else if self.plain_merge_commit() {
                Strategy::MergeCommit
            } else {
                Strategy::FastForward
            }
        });
        self.squash_option.check(strategy)?;
        if self.merge_method.is_some()
            && strategy != Strategy::Squash
            && (strategy == Strategy::MergeCommit) != self.plain_merge_commit()
        {
            return Err(WebError(
                StatusCode::METHOD_NOT_ALLOWED,
                "Merge strategy conflicts with the target project method",
            ));
        }
        Ok(strategy)
    }
}
