use super::{Project, issues};
use crate::access::{Permission, WebError, WebResult, internal};
use axum::{
    Json,
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum Level {
    Disabled,
    Private,
    Enabled,
}

impl Level {
    pub(super) fn feature_available(self, project: &Project, private_minimum: Permission) -> bool {
        match self {
            Self::Enabled => true,
            Self::Private => project
                .direct_level
                .max(project.group_level)
                .is_some_and(|level| level >= i32::from(private_minimum.level())),
            Self::Disabled => false,
        }
    }

    pub(super) fn from_value(
        value: Option<&Value>,
        message: &'static str,
    ) -> Result<Self, WriteError> {
        match value.and_then(Value::as_str) {
            Some("disabled") => Ok(Self::Disabled),
            Some("private") => Ok(Self::Private),
            Some("enabled") => Ok(Self::Enabled),
            _ => Err(WriteError::bad_request(message)),
        }
    }
}

#[derive(Clone, Copy)]
pub(crate) struct Settings {
    pub(crate) public_jobs: bool,
    pub(crate) builds_access_level: Level,
}

impl Settings {
    pub(super) fn permits(self, visibility: &str, level: Option<i32>) -> bool {
        if self.builds_access_level == Level::Disabled {
            return false;
        }
        level.is_some_and(|level| level >= 20)
            || (self.public_jobs
                && (level.is_some()
                    || (self.builds_access_level == Level::Enabled && visibility == "public")))
    }
}

/// Keeps the route's existing authentication/project lookup intact. A legacy project
/// with neither setting keeps its previous route-specific read behavior.
pub(super) async fn existing_reader<'c>(
    db: impl sqlx::PgExecutor<'c>,
    project: &Project,
) -> WebResult<()> {
    if let Some(settings) = stored(db, project).await?
        && !settings.permits(
            &project.visibility,
            project.direct_level.max(project.group_level),
        )
    {
        return Err(issues::forbidden());
    }
    Ok(())
}

pub(super) async fn stored<'c>(
    db: impl sqlx::PgExecutor<'c>,
    project: &Project,
) -> WebResult<Option<Settings>> {
    let (public_jobs, builds_access_level): (Option<bool>, Option<Level>) =
        sqlx::query_as("SELECT public_jobs,builds_access_level FROM forge_projects WHERE id=$1")
            .bind(project.id)
            .fetch_one(db)
            .await
            .map_err(internal)?;
    Ok(public_jobs
        .zip(builds_access_level)
        .map(|(public_jobs, builds_access_level)| Settings {
            public_jobs,
            builds_access_level,
        }))
}

#[derive(Default, Deserialize)]
pub(super) struct QueryCredentials {
    private_token: Option<String>,
    access_token: Option<String>,
    job_token: Option<String>,
}

impl QueryCredentials {
    pub(super) fn supplied(&self, headers: &HeaderMap) -> bool {
        self.private_token.is_some()
            || self.access_token.is_some()
            || self.job_token.is_some()
            || headers.contains_key("job-token")
            || crate::sessions::has_session_cookie(headers)
    }
}

pub(super) struct Change {
    pub(super) public_jobs: Option<bool>,
    pub(super) builds_access_level: Option<Level>,
}

impl Change {
    pub(super) fn parse(
        public_jobs: Option<Option<Value>>,
        builds_access_level: Option<Option<Value>>,
        creating: bool,
    ) -> Result<Self, WriteError> {
        let public_jobs = public_jobs
            .map(|value| match value.as_ref() {
                Some(Value::Bool(flag)) => Ok(*flag),
                Some(Value::String(flag)) if flag == "true" => Ok(true),
                Some(Value::String(flag)) if flag == "false" => Ok(false),
                None if !creating => Err(WriteError::field(
                    StatusCode::UNPROCESSABLE_ENTITY,
                    "message",
                    "Project could not be updated!",
                )),
                _ => Err(WriteError::bad_request("public_jobs is invalid")),
            })
            .transpose()?;
        let builds_access_level = builds_access_level
            .map(|value| {
                Level::from_value(
                    value.as_ref(),
                    "builds_access_level does not have a valid value",
                )
            })
            .transpose()?;
        Ok(Self {
            public_jobs,
            builds_access_level,
        })
    }

    pub(super) fn creation(self) -> Settings {
        Settings {
            public_jobs: self.public_jobs.unwrap_or(true),
            builds_access_level: self.builds_access_level.unwrap_or(Level::Enabled),
        }
    }
}

pub(super) enum WriteError {
    Request(WebError),
    Invalid(StatusCode, &'static str, &'static str),
}

impl WriteError {
    fn bad_request(message: &'static str) -> Self {
        Self::field(StatusCode::BAD_REQUEST, "error", message)
    }

    fn field(status: StatusCode, key: &'static str, message: &'static str) -> Self {
        Self::Invalid(status, key, message)
    }
}

impl From<WebError> for WriteError {
    fn from(error: WebError) -> Self {
        Self::Request(error)
    }
}

impl IntoResponse for WriteError {
    fn into_response(self) -> Response {
        match self {
            Self::Request(error) => error.into_response(),
            Self::Invalid(status, key, message) => {
                let mut response = (status, Json(json!({(key): message}))).into_response();
                response.headers_mut().insert(
                    axum::http::header::CACHE_CONTROL,
                    axum::http::HeaderValue::from_static("no-store"),
                );
                response
            }
        }
    }
}
