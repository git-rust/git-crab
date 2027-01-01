use super::{
    ApiRequest, Enum, ID, Permission, Pipeline, PipelineMessage, PipelineMessageConnection,
    Project, Result, ScheduleOwner, SimpleObject, graphql_error, internal,
    pipeline_needs::GraphPipeline,
    repository::last_commit::{Commit, ensure_unsigned},
};
use crate::{
    repository::Repo,
    v4::{pipeline_create, refs},
};
use async_graphql::{Lookahead, Scalar, ScalarType};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat, Utc};
use percent_encoding::{AsciiSet, CONTROLS, utf8_percent_encode};
use sqlx::PgConnection;

#[derive(Clone, Copy, Debug, Enum, PartialEq, Eq)]
#[graphql(name = "PipelineStatusEnum")]
pub(super) enum Status {
    Created,
    Pending,
    Running,
    Success,
    Failed,
    Canceled,
    Canceling,
    Skipped,
    Manual,
    Scheduled,
}

impl Status {
    fn from_storage(value: &str) -> Self {
        match value {
            "pending" => Self::Pending,
            "running" => Self::Running,
            "success" | "warning" => Self::Success,
            "failed" => Self::Failed,
            "canceled" => Self::Canceled,
            "canceling" => Self::Canceling,
            "skipped" => Self::Skipped,
            "manual" => Self::Manual,
            "scheduled" => Self::Scheduled,
            _ => Self::Created,
        }
    }

    fn complete(self) -> bool {
        matches!(
            self,
            Self::Success | Self::Failed | Self::Canceled | Self::Skipped
        )
    }
}

#[derive(Clone, Copy, Enum, PartialEq, Eq)]
#[graphql(name = "PipelineConfigSourceEnum")]
enum ConfigSource {
    RepositorySource,
}

#[derive(Clone, Copy, Enum, PartialEq, Eq)]
#[graphql(name = "PipelineMergeRequestEventType")]
enum MergeRequestEventType {
    Detached,
    MergedResult,
}

struct Duration(f64);

#[Scalar(name = "Duration")]
impl ScalarType for Duration {
    fn parse(value: async_graphql::Value) -> async_graphql::InputValueResult<Self> {
        f64::parse(value)
            .map(Self)
            .map_err(async_graphql::InputValueError::propagate)
    }

    fn to_value(&self) -> async_graphql::Value {
        self.0.to_value()
    }
}

#[derive(SimpleObject)]
struct PipelinePermissions {
    destroy_pipeline: bool,
    update_pipeline: bool,
    cancel_pipeline: bool,
}

pub(super) type PipelineUser = ScheduleOwner;

#[derive(Clone, Copy, Enum, PartialEq, Eq)]
pub(super) enum UserType {
    Human,
}

#[derive(Clone, Copy, Enum, PartialEq, Eq)]
#[graphql(name = "AvailabilityEnum")]
enum Availability {
    NotSet,
    Busy,
}

#[derive(Clone, SimpleObject)]
pub(super) struct UserStatus {
    message: Option<String>,
    emoji: String,
    availability: Availability,
    pub(super) clear_status_at: Option<super::Time>,
}

impl UserStatus {
    pub(super) fn from_storage(emoji: String, message: Option<String>, availability: &str) -> Self {
        Self {
            emoji,
            message,
            clear_status_at: None,
            availability: if availability == "busy" {
                Availability::Busy
            } else {
                Availability::NotSet
            },
        }
    }
}

impl ScheduleOwner {
    pub(super) async fn by_commit_email(app: &crate::App, email: &str) -> Result<Option<Self>> {
        let row: Option<(i64, String, String)> = sqlx::query_as(
            "SELECT api_id,username,coalesce(display_name,username) FROM accounts
             WHERE lower(primary_email)=lower($1)",
        )
        .bind(email)
        .fetch_optional(&app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(row.map(|(id, username, name)| Self::account(app, id, username, name)))
    }

    pub(super) fn account(app: &crate::App, id: i64, username: String, name: String) -> Self {
        Self {
            name,
            avatar_url: Some(format!("{}api/v4/users/{id}/avatar", app.origin)),
            ..Self::new(id, username)
        }
    }

    pub(super) fn with_uploaded_avatar(mut self, has_avatar: bool) -> Self {
        if !has_avatar {
            self.avatar_url = None;
        }
        self
    }

    pub(super) fn with_status(mut self, status: Option<UserStatus>) -> Self {
        self.status_cache = status;
        self
    }
}

#[derive(Default, SimpleObject)]
pub(super) struct Fields {
    status: Option<Status>,
    user_permissions: Option<PipelinePermissions>,
    created_at: Option<String>,
    user: Option<PipelineUser>,
    commit_title: Option<String>,
    commit_author_name: Option<String>,
    commit_author_gravatar: Option<String>,
    commit_path: Option<String>,
    commit: Option<Commit>,
    finished_at: Option<String>,
    queued_duration: Option<Duration>,
    duration: Option<i32>,
    total_jobs: Option<i64>,
    ref_text: Option<String>,
    ref_path: Option<String>,
    #[graphql(name = "type")]
    pipeline_type: Option<&'static str>,
    triggered_by_path: Option<String>,
    stuck: Option<bool>,
    child: Option<bool>,
    complete: Option<bool>,
    #[graphql(name = "ref")]
    reference: Option<String>,
    latest: Option<bool>,
    merge_request_event_type: Option<MergeRequestEventType>,
    config_source: Option<ConfigSource>,
    failure_reason: Option<&'static str>,
    source: Option<String>,
    // Current pipelines report configuration failures through errorMessages.
    // The legacy YAML fields keep their defaults (false and null).
    yaml_errors: bool,
    yaml_error_messages: Option<String>,
    has_manual_actions: Option<bool>,
    has_scheduled_actions: Option<bool>,
    failed_jobs_count: Option<i64>,
    trigger: Option<bool>,
    merge_request: Option<super::mr_list::MergeRequestObject>,
}

impl Fields {
    pub(super) fn status_summary(status: &str) -> Self {
        Self {
            status: Some(Status::from_storage(status)),
            ..Self::default()
        }
    }

    pub(super) fn for_ref(status: &str, reference: String) -> Self {
        Self {
            reference: Some(reference),
            ..Self::status_summary(status)
        }
    }

    pub(super) fn for_merge_request(status: &str, reference: String) -> Self {
        Self {
            source: Some("merge_request_event".into()),
            merge_request_event_type: Some(MergeRequestEventType::Detached),
            pipeline_type: Some("merge_request"),
            ..Self::for_ref(status, reference)
        }
    }

    pub(super) fn requested(fields: &Lookahead<'_>) -> bool {
        [
            "status",
            "userPermissions",
            "errorMessages",
            "createdAt",
            "user",
            "commitTitle",
            "commitAuthorName",
            "commitAuthorGravatar",
            "commitPath",
            "commit",
            "finishedAt",
            "queuedDuration",
            "duration",
            "totalJobs",
            "refText",
            "refPath",
            "type",
            "triggeredByPath",
            "stuck",
            "child",
            "complete",
            "ref",
            "latest",
            "configSource",
            "failureReason",
            "source",
            "hasManualActions",
            "hasScheduledActions",
            "failedJobsCount",
            "trigger",
        ]
        .iter()
        .any(|&field| fields.field(field).exists())
            || fields.field("detailedStatus").field("favicon").exists()
    }
}

#[derive(sqlx::FromRow)]
pub(super) struct Header {
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    config_error: Option<String>,
    user_id: i64,
    username: String,
    display_name: String,
    emoji: Option<String>,
    message: Option<String>,
    availability: Option<String>,
    total_jobs: i64,
    has_manual_actions: bool,
    has_scheduled_actions: bool,
    failed_jobs_count: i64,
    started_at: Option<DateTime<Utc>>,
    finished_at: Option<DateTime<Utc>>,
    duration: Option<f64>,
    stuck: bool,
    parent_path: Option<String>,
    merge_request_ref: Option<String>,
}

pub(super) async fn load(db: &mut PgConnection, id: i64) -> Result<Header> {
    sqlx::query_as("SELECT c.created_at,c.updated_at,c.config_error,c.merge_request_ref,u.api_id user_id,u.username,
            coalesce(u.display_name,u.username) display_name,s.emoji,s.message,s.availability,j.total_jobs,
            CASE WHEN c.history_finished_at IS NOT NULL THEN c.history_started_at ELSE j.started_at END started_at,
            coalesce(c.history_finished_at,j.finished_at) finished_at,
            (SELECT sum(extract(epoch FROM upper(period)-lower(period)))::double precision FROM unnest(j.periods) period) duration,
            coalesce(j.stuck,false) stuck, j.has_manual_actions,j.has_scheduled_actions,j.failed_jobs_count,
            (SELECT '/'||p.owner||'/'||p.name||'/-/pipelines/'||up.id FROM ci_jobs parent
                JOIN ci_pipelines up ON up.id=parent.pipeline_id JOIN forge_projects p ON p.id=up.project_id
                WHERE parent.downstream_pipeline_id=c.id AND up.project_id=c.project_id) parent_path
        FROM ci_pipelines c JOIN accounts u ON u.username=c.actor
        LEFT JOIN user_statuses s ON s.username=u.username AND (s.clear_status_at IS NULL OR s.clear_status_at>now())
        CROSS JOIN LATERAL (
            SELECT count(*) total_jobs,min(job.started_at) FILTER (WHERE NOT job.retried) started_at,
                coalesce(bool_or(NOT job.retried AND job.status='manual'),false) has_manual_actions,
                coalesce(bool_or(NOT job.retried AND job.status='scheduled'),false) has_scheduled_actions,
                count(*) FILTER (WHERE NOT job.retried AND job.status='failed') failed_jobs_count,
                max(job.finished_at) FILTER (WHERE NOT job.retried) finished_at,
                range_agg(tstzrange(job.started_at,coalesce(job.finished_at,now()),'[)')) FILTER (
                   WHERE NOT job.retried AND job.bridge_includes IS NULL AND job.started_at IS NOT NULL
                   AND coalesce(job.finished_at,now())>job.started_at AND job.status IN ('success','failed','running','canceled')) periods,
                bool_or(job.status='pending' AND NOT job.retried AND job.bridge_includes IS NULL
                    AND NOT forge_job_has_online_runner(c.project_id,c.protected_ref,job.tags)) stuck
            FROM ci_jobs job WHERE job.pipeline_id=c.id
        ) j WHERE c.id=$1")
        .bind(id).fetch_one(db).await.map_err(|error| graphql_error(internal(error)))
}

impl Header {
    pub(super) async fn attach(
        self,
        pipeline: &mut Pipeline,
        request: &ApiRequest,
        project: &Project,
        row: &GraphPipeline,
        path: &str,
        fields: &Lookahead<'_>,
    ) -> Result<()> {
        let role = Permission::from_role(&row.role).map_err(graphql_error)?;
        let want_commit = [
            "commit",
            "commitTitle",
            "commitAuthorName",
            "commitAuthorGravatar",
            "commitPath",
        ]
        .into_iter()
        .any(|field| fields.field(field).exists());
        let want_ref = fields.field("latest").exists() || fields.field("refText").exists();
        let want_write =
            fields.field("userPermissions").exists() && row.writable && role >= Permission::Write;
        let (commit, tip, can_manage) = if want_commit || want_ref || want_write {
            let repo = Repo::authorized(&request.app, request.actor.clone(), project.id, role)
                .map_err(graphql_error)?;
            tokio::try_join!(
                async {
                    if !want_commit {
                        return Ok(None);
                    }
                    let commit = match refs::commits(&repo, std::slice::from_ref(&row.sha)).await {
                        Ok(mut commits) => commits.remove(&row.sha),
                        Err(error) if error.0 == StatusCode::NOT_FOUND => None,
                        Err(error) => return Err(graphql_error(error)),
                    };
                    if commit.is_some() && fields.field("commit").field("signature").exists() {
                        ensure_unsigned(&repo, &row.sha).await?;
                    }
                    let mut commit = commit.and_then(|commit| {
                        Commit::from_metadata(&row.sha, project.id, path, &commit)
                    });
                    if fields.field("commit").field("author").exists()
                        && let Some(commit) = &mut commit
                        && let Some(email) = &commit.author_email
                    {
                        commit.author = PipelineUser::by_commit_email(&request.app, email).await?;
                    }
                    Ok(commit)
                },
                async {
                    if !want_ref {
                        return Ok(None);
                    }
                    let kind = if row.tag { "tags" } else { "heads" };
                    match repo
                        .commit(Some(&format!("refs/{kind}/{}", row.branch)))
                        .await
                    {
                        Ok(tip) => Ok(tip),
                        Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(None),
                        Err(error) => Err(graphql_error(error)),
                    }
                },
                async {
                    if !want_write {
                        return Ok(false);
                    }
                    pipeline_create::ref_allowed(&repo, &row.branch, row.tag, role)
                        .await
                        .map_err(graphql_error)
                },
            )?
        } else {
            (None, None, false)
        };
        let status = Status::from_storage(&row.status);
        let complete = status.complete();
        let finished = complete.then(|| self.finished_at.unwrap_or(self.updated_at));
        let queued = self
            .started_at
            .or(finished)
            .map(|at| (at - self.created_at).num_seconds())
            .filter(|&seconds| seconds > 0);
        let user = fields.field("user").exists().then(|| {
            let status = self.emoji.map(|emoji| {
                UserStatus::from_storage(
                    emoji,
                    self.message,
                    self.availability.as_deref().unwrap_or_default(),
                )
            });
            PipelineUser::account(&request.app, self.user_id, self.username, self.display_name)
                .with_status(status)
        });
        pipeline.error_messages = Some(PipelineMessageConnection {
            nodes: self
                .config_error
                .iter()
                .map(|content| PipelineMessage {
                    id: ID(format!("gid://gitlab/Ci::PipelineMessage/{}", row.id)),
                    content: content.clone(),
                })
                .collect(),
        });
        pipeline.detailed_status.favicon =
            crate::web::pipeline_favicon_path(&pipeline.detailed_status.icon);
        *pipeline.header = Fields {
            status: Some(status),
            user_permissions: Some(PipelinePermissions {
                destroy_pipeline: row.writable && role == Permission::Manage,
                update_pipeline: can_manage,
                cancel_pipeline: can_manage,
            }),
            created_at: Some(self.created_at.to_rfc3339_opts(SecondsFormat::Secs, true)),
            user,
            commit_title: commit.as_ref().map(|commit| commit.title.clone()),
            commit_author_name: commit
                .as_ref()
                .and_then(|commit| commit.author_name.clone()),
            commit_author_gravatar: commit
                .as_ref()
                .and_then(|commit| commit.gravatar(&request.app)),
            commit_path: commit.as_ref().map(|commit| commit.web_path.clone()),
            commit,
            finished_at: finished.map(|at| at.to_rfc3339_opts(SecondsFormat::Secs, true)),
            queued_duration: queued.map(|seconds| Duration(seconds as f64)),
            duration: self.duration.map(|duration| duration as i32),
            total_jobs: Some(self.total_jobs),
            ref_text: want_ref.then(|| ref_text(path, &row.branch, tip.is_some())),
            ref_path: Some(format!(
                "refs/{}/{}",
                if row.tag { "tags" } else { "heads" },
                row.branch
            )),
            pipeline_type: Some(if self.merge_request_ref.is_some() {
                "merge_request"
            } else if row.tag {
                "tag"
            } else {
                "branch"
            }),
            triggered_by_path: Some(self.parent_path.unwrap_or_default()),
            stuck: Some(self.stuck),
            child: Some(row.source == "parent_pipeline"),
            complete: Some(complete),
            merge_request_event_type: self
                .merge_request_ref
                .as_ref()
                .map(|_| MergeRequestEventType::Detached),
            reference: Some(self.merge_request_ref.unwrap_or_else(|| row.branch.clone())),
            latest: want_ref.then(|| tip.as_deref() == Some(row.sha.as_str())),
            config_source: Some(ConfigSource::RepositorySource),
            failure_reason: self
                .config_error
                .is_some()
                .then_some("The pipeline failed due to an error on the CI/CD configuration file."),
            source: Some(row.source.clone()),
            has_manual_actions: Some(self.has_manual_actions),
            has_scheduled_actions: Some(self.has_scheduled_actions),
            failed_jobs_count: Some(self.failed_jobs_count),
            trigger: Some(row.source == "trigger"),
            ..Fields::default()
        };
        Ok(())
    }
}

fn ref_text(path: &str, reference: &str, exists: bool) -> String {
    const PATH_CHARS: &AsciiSet = &CONTROLS
        .add(b'%')
        .add(b' ')
        .add(b'#')
        .add(b'?')
        .add(b'"')
        .add(b'<')
        .add(b'>');
    let escape = |text: &str| {
        text.replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;")
            .replace('"', "&quot;")
            .replace('\'', "&#39;")
    };
    let name = escape(reference);
    if exists {
        let route = format!(
            "{path}/-/commits/{}",
            utf8_percent_encode(reference, PATH_CHARS)
        );
        format!(
            "In <a class=\"ref-container gl-link\" href=\"{}\">{name}</a>",
            escape(&route)
        )
    } else {
        format!("In <span class=\"ref-name\">{name}</span>")
    }
}
