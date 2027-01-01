//! Execute only an existing manual deployment or a single named CI job.
//! Return a local progress link directly, never post logs to callback URLs.
use super::{ACCESS_DENIED, Context, ephemeral, private};
use crate::{
    App,
    access::{self, Permission, WebResult, internal},
    ci, push_access,
    repository::Repo,
    v4::{ci_visibility, job_play, pipeline_create, pipeline_variables},
};
use axum::response::Response;
use serde_json::json;
use sqlx::{PgConnection, Postgres, Transaction};
use std::fs::File;
use uuid::Uuid;

const NO_ACTION: &str = "Couldn't find a deployment manual action.";

pub(super) enum Action<'a> {
    Deploy(&'a str, &'a str),
    Run {
        name: &'a str,
        args: &'a str,
        channel: &'a str,
        user: &'a str,
    },
}

pub(super) fn parse<'a>(text: &'a str, channel: &'a str, user: &'a str) -> Option<Action<'a>> {
    if let Some(value) = text.strip_prefix("run ") {
        let value = value.trim_start();
        let (name, args) = value.split_once(char::is_whitespace).unwrap_or((value, ""));
        return (!name.is_empty()
            && name.len() <= 255
            && !args.contains('\0')
            && args.len() <= 10_000
            && !name.chars().any(char::is_control)
            && (channel.is_empty() || super::label(channel)))
        .then_some(Action::Run {
            name,
            args: args.trim_start(),
            channel,
            user,
        });
    }
    let (from, to) = text.strip_prefix("deploy ")?.rsplit_once(" to ")?;
    let (from, to) = (from.trim(), to.trim());
    (!from.is_empty()
        && !to.is_empty()
        && from.len() <= 255
        && to.len() <= 255
        && !from.chars().chain(to.chars()).any(char::is_control))
    .then_some(Action::Deploy(from, to))
}

async fn latest(db: &mut PgConnection, project: Uuid, from: &str) -> WebResult<Option<i64>> {
    sqlx::query_scalar(
        "SELECT j.pipeline_id FROM ci_deployment_details d
        JOIN ci_environments e ON e.id=d.environment_id AND e.project_id=d.project_id
        LEFT JOIN ci_jobs j ON j.id=d.job_id
        WHERE d.project_id=$1 AND e.name=$2 AND d.status='success'
        ORDER BY d.finished_at DESC NULLS LAST,d.id DESC LIMIT 1",
    )
    .bind(project)
    .bind(from)
    .fetch_optional(db)
    .await
    .map(Option::flatten)
    .map_err(internal)
}

pub(super) async fn start(
    app: &App,
    mut tx: Transaction<'_, Postgres>,
    ctx: &Context,
    action: Action<'_>,
) -> WebResult<Response> {
    if ctx.permission < Permission::Write || !ctx.project.code_visible() {
        return Ok(ephemeral(ACCESS_DENIED));
    }
    let project = ctx.project.id;
    let repo = Repo::authorized(app, ctx.actor.clone(), project, ctx.permission)?;
    // Normal CI writes acquire policy before membership. The trigger already holds
    // membership so never wait for an exclusive policy writer in the opposite order.
    let policy = File::open(&repo.path).map_err(internal)?;
    if policy.try_lock_shared().is_err() {
        return Ok(ephemeral("Repository is busy. Please try again."));
    }
    let level = push_access::lock_level(&mut tx, project, &ctx.actor, ctx.permission).await?;
    access::lock_git_repository(&mut tx, project).await?;
    access::require_git_code(&mut *tx, project, &ctx.actor, Permission::Write).await?;
    ci_visibility::existing_reader(&mut *tx, &ctx.project).await?;
    let (from, to) = match action {
        Action::Deploy(from, to) => (from, to),
        Action::Run {
            name,
            args,
            channel,
            user,
        } => {
            let vars = [
                ("CHAT_INPUT", args),
                ("CHAT_CHANNEL", channel),
                ("CHAT_USER_ID", user),
            ];
            let Some(job) = Box::pin(run(app, &mut tx, &repo, level, name, vars)).await? else {
                return Ok(ephemeral(&format!(
                    "The command could not be scheduled. Make sure that your project has a .gitlab-ci.yml that defines a job with the name {:?}",
                    super::issue::strip(name)
                )));
            };
            tx.commit().await.map_err(internal)?;
            let Scheduled::Job(job) = job else {
                // CE records a skipped ChatOps pipeline but has no build to link.
                return Ok(ephemeral(
                    "Sorry, this chat service is currently not supported by GitCrab ChatOps.",
                ));
            };
            let link = job_link(app, ctx, job);
            return Ok(ephemeral(&format!(
                "Your ChatOps job <{link}|#{job}> has been created!"
            )));
        }
    };
    let Some(pipeline) = latest(&mut tx, project, from).await? else {
        return Ok(ephemeral(NO_ACTION));
    };
    let row:Option<(String,bool)>=sqlx::query_as(
        "SELECT branch,tag FROM ci_pipelines WHERE id=$1 AND project_id=$2 AND NOT imported_history FOR UPDATE")
        .bind(pipeline).bind(project).fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some((branch, tag)) = row else {
        return Ok(ephemeral(NO_ACTION));
    };
    if !pipeline_create::ref_allowed(&repo, &branch, tag, level).await? {
        return Ok(ephemeral(ACCESS_DENIED));
    }
    sqlx::query("SELECT id FROM ci_environments WHERE project_id=$1 AND name IN ($2,$3) ORDER BY id FOR UPDATE")
        .bind(project).bind(from).bind(to).fetch_all(&mut *tx).await.map_err(internal)?;
    if latest(&mut tx, project, from).await? != Some(pipeline) {
        return Ok(ephemeral(NO_ACTION));
    }
    // With multiple actions CE only selects the one named after the target.
    let job: Option<i64> = sqlx::query_scalar(
        "SELECT id FROM (
        SELECT j.id,j.name,count(*) OVER () AS choices FROM ci_jobs j
        JOIN ci_environments e ON e.id=j.environment_id
        WHERE j.pipeline_id=$1 AND e.name=$2 AND e.project_id=$3 AND j.status='manual'
        AND j.manual_job AND NOT j.retried AND j.environment->>'action'='start'
        AND j.downstream_pipeline_id IS NULL AND j.bridge_includes IS NULL
    ) candidates WHERE (choices=1 OR name=$2) AND NOT ci_job_has_outdated_deployment(id)
    ORDER BY id LIMIT 1",
    )
    .bind(pipeline)
    .bind(to)
    .bind(project)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let Some(job) = job else {
        return Ok(ephemeral(NO_ACTION));
    };
    if !job_play::enqueue(&mut tx, pipeline, job, &ctx.actor)
        .await
        .map_err(internal)?
    {
        return Ok(ephemeral(NO_ACTION));
    }
    ci::advance(&mut tx, pipeline).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let link = job_link(app, ctx, job);
    let text = format!(
        "Deployment started from {} to {}. <{link}|Follow its progress>.",
        super::issue::strip(from),
        super::issue::strip(to)
    );
    Ok(private(
        json!({"status":200,"response_type":"in_channel","text":text}),
    ))
}

fn job_link(app: &App, ctx: &Context, job: i64) -> String {
    format!(
        "{}{}/{}/-/jobs/{job}",
        app.origin, ctx.project.owner, ctx.project.name
    )
}

enum Scheduled {
    Job(i64),
    Skipped,
}

async fn run(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    level: Permission,
    name: &str,
    vars: [(&str, &str); 3],
) -> WebResult<Option<Scheduled>> {
    let branch: String =
        sqlx::query_scalar("SELECT default_branch FROM forge_projects WHERE id=$1")
            .bind(repo.id)
            .fetch_one(&mut *db)
            .await
            .map_err(internal)?;
    if !pipeline_create::ref_allowed(repo, &branch, false, level).await? {
        return Err(crate::v4::issues::forbidden());
    }
    let Some(sha) = pipeline_create::ref_tip(repo, &format!("refs/heads/{branch}")).await? else {
        return Ok(None);
    };
    let mut variables = vars
        .into_iter()
        .map(|(key, value)| {
            pipeline_variables::Input::downstream(key.into(), Some(value.into()), true)
        })
        .collect::<Vec<_>>();
    if let Err(error) = pipeline_variables::validate(db, repo.id, level, &mut variables).await {
        if error.1 == pipeline_variables::POLICY_DENIAL {
            return Err(crate::v4::issues::forbidden());
        }
        return Err(error);
    }
    let overrides = pipeline_variables::for_rules(&variables);
    let request = ci::Trigger {
        name: &branch,
        sha: &sha,
        tag: false,
        source: ci::PipelineSource::Chat,
        overrides: &overrides,
        inputs: None,
    };
    let ci::TriggerResult::Started(id) = ci::from_chat(app, db, repo, request, name)
        .await
        .map_err(internal)?
    else {
        return Ok(None);
    };
    pipeline_variables::save(&app.ci_key, db, repo.id, id, variables).await?;
    let jobs: Vec<(i64, String)> =
        sqlx::query_as("SELECT id,name FROM ci_jobs WHERE pipeline_id=$1")
            .bind(id)
            .fetch_all(&mut *db)
            .await
            .map_err(internal)?;
    Ok(match jobs.as_slice() {
        [(job, found)] if found == name => Some(Scheduled::Job(*job)),
        [] if sqlx::query_scalar::<_, bool>(
            "SELECT status='skipped' FROM ci_pipelines WHERE id=$1",
        )
        .bind(id)
        .fetch_one(db)
        .await
        .map_err(internal)? =>
        {
            Some(Scheduled::Skipped)
        }
        _ => None,
    })
}
