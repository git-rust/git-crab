use crate::{App, access::Permission, repository::Repo, v4::pipeline_create};
use anyhow::Result;
use serde::{Deserialize, Deserializer};
use std::time::Duration;
use yaml_serde::Value;

const MAX_SECONDS: f64 = 7.0 * 24.0 * 60.0 * 60.0;

#[derive(Debug)]
pub(super) struct Invalid(pub Vec<String>);

impl std::fmt::Display for Invalid {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        out.write_str(&self.0.join(", "))
    }
}

impl std::error::Error for Invalid {}

pub(super) fn deserialize<'de, D: Deserializer<'de>>(
    input: D,
) -> std::result::Result<Option<Value>, D::Error> {
    Value::deserialize(input).map(Some)
}

fn blank(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null | Value::Bool(false)) => true,
        Some(Value::String(text)) => text.trim().is_empty(),
        Some(Value::Sequence(items)) => items.is_empty(),
        Some(Value::Mapping(items)) => items.is_empty(),
        _ => false,
    }
}

pub(super) fn rule_delay(
    prefix: &str,
    delayed: bool,
    value: Option<&Value>,
) -> Result<Option<f64>> {
    if delayed {
        return duration(prefix, value, true).map(Some);
    }
    if value.is_some() {
        return Err(Invalid(vec![format!(
            "{prefix} config contains disallowed keys: start_in"
        )])
        .into());
    }
    Ok(None)
}

pub(super) fn job_delay(
    name: &str,
    delayed: bool,
    value: Option<&Value>,
    rules: bool,
    bridge: bool,
) -> Result<Option<f64>> {
    let prefix = format!("jobs:{name}");
    let value = value.filter(|value| !value.is_null());
    if bridge {
        let mut errors = Vec::new();
        if value.is_some() {
            errors.push(format!("{prefix} config contains unknown keys: start_in"));
        }
        if delayed {
            errors.push(format!(
                "{prefix} when should be one of: on_success, on_failure, always, manual"
            ));
        }
        if !errors.is_empty() {
            errors.push(format!(
                "{prefix} config should contain either a trigger or a needs:pipeline"
            ));
            return Err(Invalid(errors).into());
        }
        return Ok(None);
    }
    if rules && value.is_some() {
        let mut errors = vec![format!(
            "{prefix} config key may not be used with `rules`: start_in"
        )];
        if !blank(value) {
            errors.push(format!("{prefix} start in must be blank"));
        }
        return Err(Invalid(errors).into());
    }
    if delayed {
        return duration(&prefix, value, false).map(Some);
    }
    if !blank(value) {
        return Err(Invalid(vec![format!("{prefix} start in must be blank")]).into());
    }
    Ok(None)
}

fn duration(prefix: &str, value: Option<&Value>, required: bool) -> Result<f64> {
    let seconds = value
        .and_then(Value::as_str)
        .and_then(|text| super::artifact_expiry::parse_seconds(text).ok().flatten())
        .filter(|seconds| *seconds > 0.0);
    if let Some(seconds) = seconds.filter(|seconds| *seconds <= MAX_SECONDS) {
        return Ok(seconds);
    }
    let mut errors = Vec::new();
    if required && blank(value) {
        errors.push(format!("{prefix} start in can't be blank"));
    }
    if seconds.is_none() {
        errors.push(format!("{prefix} start in should be a duration"));
    }
    errors.push(format!("{prefix} start in should not exceed the limit"));
    Err(Invalid(errors).into())
}

#[derive(sqlx::FromRow)]
struct DuePipeline {
    id: i64,
    project_id: uuid::Uuid,
    actor: String,
    branch: String,
    tag: bool,
}

async fn enqueue(app: &App, pipeline: DuePipeline) -> Result<()> {
    let repo = Repo::authorized(app, pipeline.actor, pipeline.project_id, Permission::Manage)
        .map_err(|error| anyhow::anyhow!(error.1))?;
    let Some(_policy) = super::children::try_policy_lock(&repo).await? else {
        return Ok(());
    };
    let mut tx = app.db.begin().await?;
    let allowed = match crate::push_access::lock_level(
        &mut tx,
        repo.id,
        &repo.actor,
        repo.permission,
    )
    .await
    {
        Ok(permission) => {
            let enabled: bool = sqlx::query_scalar(
                "SELECT builds_access_level IS DISTINCT FROM 'disabled' AND forge_repository_code_readable(id,$2)
                 FROM forge_projects WHERE id=$1 FOR SHARE",
            )
            .bind(repo.id).bind(&repo.actor).fetch_one(&mut *tx).await?;
            enabled
                && pipeline_create::ref_allowed(&repo, &pipeline.branch, pipeline.tag, permission)
                    .await
                    .map_err(|error| anyhow::anyhow!(error.1))?
        }
        Err(error) if error.0.is_client_error() => false,
        Err(error) => return Err(anyhow::anyhow!(error.1)),
    };
    let locked: Option<i64> = sqlx::query_scalar(
        "SELECT id FROM ci_pipelines WHERE id=$1 AND project_id=$2 FOR UPDATE SKIP LOCKED",
    )
    .bind(pipeline.id)
    .bind(repo.id)
    .fetch_optional(&mut *tx)
    .await?;
    if locked.is_none() {
        return Ok(());
    }
    let changed = if allowed {
        sqlx::query(
            "UPDATE ci_jobs SET status='pending',pending_at=clock_timestamp(),scheduled_at=NULL,
             scheduled_retry_at=NULL,scheduled_denials=0
             WHERE pipeline_id=$1 AND status='scheduled' AND NOT retried AND scheduled_denials<4
               AND coalesce(scheduled_retry_at,scheduled_at)<=statement_timestamp()
               AND NOT ci_job_has_outdated_deployment(id)",
        )
        .bind(pipeline.id)
        .execute(&mut *tx)
        .await?
        .rows_affected()
    } else {
        0
    };
    // Keep the advertised timer while retrying permission failures three times, as in CE.
    sqlx::query(
        "UPDATE ci_jobs SET scheduled_denials=scheduled_denials+1,
         scheduled_retry_at=CASE WHEN scheduled_denials<3 THEN clock_timestamp() +
             (15 + power(scheduled_denials,4) + floor(random()*10)*(scheduled_denials+1)) * interval '1 second' END
         WHERE pipeline_id=$1 AND status='scheduled' AND NOT retried AND scheduled_denials<4
           AND coalesce(scheduled_retry_at,scheduled_at)<=statement_timestamp()
           AND (NOT $2 OR ci_job_has_outdated_deployment(id))",
    )
    .bind(pipeline.id)
    .bind(allowed)
    .execute(&mut *tx)
    .await?;
    if changed != 0 {
        super::advance(&mut tx, pipeline.id).await?;
    }
    tx.commit().await?;
    Ok(())
}

async fn due(app: &App) -> sqlx::Result<Vec<DuePipeline>> {
    sqlx::query_as(
        "SELECT c.id,c.project_id,c.actor,c.branch,c.tag FROM ci_pipelines c JOIN (
            SELECT pipeline_id,min(coalesce(scheduled_retry_at,scheduled_at)) due FROM ci_jobs
            WHERE status='scheduled' AND NOT retried AND scheduled_denials<4
              AND coalesce(scheduled_retry_at,scheduled_at)<=statement_timestamp()
            GROUP BY pipeline_id
         ) j ON j.pipeline_id=c.id ORDER BY j.due,c.id LIMIT 32",
    )
    .fetch_all(&app.db)
    .await
}

pub(crate) async fn worker(app: App) {
    loop {
        let mut healthy = true;
        match due(&app).await {
            Ok(pipelines) => {
                for pipeline in pipelines {
                    if let Err(error) = enqueue(&app, pipeline).await {
                        healthy = false;
                        eprintln!("CI delayed job scheduling failed: {error}");
                    }
                }
            }
            Err(error) => {
                healthy = false;
                eprintln!("CI delayed job search failed: {error}");
            }
        }
        app.probe.workers.ci_delayed.record(healthy);
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}
