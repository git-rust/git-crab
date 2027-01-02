use super::{
    Configuration, ExpansionVariable, ParentBridge, PipelineSource, Revision, RuleContext, advance,
    composition::{IncludeContext, include_variables},
    config::{BridgeTarget, ProjectTarget},
    configuration, insert, trigger_revision,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    repository::Repo,
    v4::{
        ci_downstream_repository,
        ci_variables::{ExpansionContext, for_expansion},
        pipeline_create, pipeline_schedules, pipeline_variables,
    },
};
use anyhow::Result;
use axum::http::StatusCode;
use sqlx::{FromRow, PgConnection, types::Json};
use std::{
    collections::BTreeMap,
    fs::{File, TryLockError},
    sync::LazyLock,
    time::Duration,
};
use uuid::Uuid;

#[derive(FromRow)]
struct Candidate {
    project_id: Uuid,
    pipeline_id: i64,
    job_id: i64,
    actor: String,
}

#[derive(FromRow)]
struct Parent {
    resource_group_id: Option<i64>,
    branch: String,
    sha: String,
    before_sha: Option<String>,
    tag: bool,
    source: PipelineSource,
    protected_ref: bool,
    child_depth: i16,
    schedule_id: Option<i64>,
    bridge_includes: Json<BridgeTarget>,
    bridge_waits: bool,
    yaml_variables: Json<BTreeMap<String, String>>,
    bridge_forward_yaml: bool,
    bridge_forward_pipeline: bool,
}

static REFERENCE: LazyLock<regex::Regex> = LazyLock::new(|| {
    regex::Regex::new(
        r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|%([A-Za-z_][A-Za-z0-9_]*)%",
    )
    .unwrap()
});

fn expand_references<'a>(
    value: &str,
    limit: usize,
    mut lookup: impl FnMut(&str) -> Option<&'a str>,
) -> Option<String> {
    let mut expanded = String::with_capacity(value.len().min(limit));
    let mut offset = 0;
    for reference in REFERENCE.captures_iter(value) {
        let matched = reference.get(0).unwrap();
        let key = reference.iter().skip(1).flatten().next().unwrap().as_str();
        let literal = &value[offset..matched.start()];
        let replacement = lookup(key)?;
        if expanded
            .len()
            .saturating_add(literal.len())
            .saturating_add(replacement.len())
            > limit
        {
            return None;
        }
        expanded.push_str(literal);
        expanded.push_str(replacement);
        offset = matched.end();
    }
    let tail = &value[offset..];
    if expanded.len().saturating_add(tail.len()) > limit {
        return None;
    }
    expanded.push_str(tail);
    Some(expanded)
}

impl Parent {
    fn revision<'a>(&'a self, actor: &'a str) -> Revision<'a> {
        Revision {
            name: &self.branch,
            sha: &self.sha,
            before: None,
            actor,
            tag: self.tag,
            protected: self.protected_ref,
            push_receipt: None,
            merge_request: None,
            open_merge_requests: None,
        }
    }

    fn uses_dotenv(&self) -> bool {
        self.bridge_forward_pipeline
            || (self.bridge_forward_yaml
                && self
                    .yaml_variables
                    .values()
                    .any(|value| REFERENCE.is_match(value)))
            || matches!(&self.bridge_includes.0, BridgeTarget::Project(target) if dynamic_target(target))
    }

    async fn pipeline_inputs(
        &self,
        app: &App,
        db: &mut PgConnection,
        repo: &Repo,
        pipeline: i64,
    ) -> Result<Vec<pipeline_variables::Input>> {
        let mut inputs = pipeline_variables::for_execution(app, db, repo.id, pipeline)
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
        if let Some(schedule) = self.schedule_id {
            inputs.extend(
                pipeline_schedules::bridge_variables(app, db, repo.id, schedule)
                    .await
                    .map_err(|error| anyhow::anyhow!(error.1))?,
            );
        }
        Ok(inputs)
    }

    async fn scoped_variables(
        &self,
        app: &App,
        db: &mut PgConnection,
        repo: &Repo,
        revision: &Revision<'_>,
        inputs: Vec<pipeline_variables::Input>,
        reports: &BTreeMap<String, String>,
    ) -> Result<BTreeMap<String, ExpansionVariable>> {
        let inherited = for_expansion(
            app,
            db,
            repo,
            revision.actor,
            Some(revision),
            ExpansionContext::Bridge,
        )
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
        // Pipeline inputs participate in the bridge's context even with forwarding disabled.
        Ok(self
            .yaml_variables
            .iter()
            .map(|(key, value)| (key.clone(), ExpansionVariable::Plain(value.clone())))
            .chain(
                reports
                    .iter()
                    .map(|(key, value)| (key.clone(), ExpansionVariable::Plain(value.clone()))),
            )
            .chain(inherited)
            .chain(inputs.into_iter().map(|input| {
                let value = if input.variable_type.as_deref() == Some("file") {
                    ExpansionVariable::Masked
                } else {
                    ExpansionVariable::Plain(input.value.unwrap_or_default())
                };
                (input.key, value)
            }))
            .collect())
    }

    #[allow(clippy::too_many_arguments)]
    async fn destination_scope(
        &self,
        app: &App,
        db: &mut PgConnection,
        repo: &Repo,
        revision: &Revision<'_>,
        pipeline: i64,
        target: &ProjectTarget,
        reports: &BTreeMap<String, String>,
    ) -> Result<BTreeMap<String, ExpansionVariable>> {
        if !dynamic_target(target) {
            return Ok(BTreeMap::new());
        }
        let source_revision = Revision {
            before: self.before_sha.as_deref(),
            ..*revision
        };
        let mut context = IncludeContext {
            actor: revision.actor,
            pipeline: Some((&source_revision, self.source)),
            static_lint: false,
            db: Some(db),
            overrides: None,
            root_inputs: None,
        };
        let mut scope: BTreeMap<_, _> = include_variables(app, repo, &mut context)
            .await?
            .into_iter()
            .map(|(key, value)| (key.to_owned(), ExpansionVariable::Plain(value)))
            .collect();
        let inputs = self.pipeline_inputs(app, db, repo, pipeline).await?;
        scope.extend(
            self.scoped_variables(app, db, repo, revision, inputs, reports)
                .await?,
        );
        Ok(scope)
    }

    async fn forwarded(
        &self,
        app: &App,
        db: &mut PgConnection,
        repo: &Repo,
        revision: &Revision<'_>,
        pipeline: i64,
        reports: &BTreeMap<String, String>,
    ) -> Result<Option<Vec<pipeline_variables::Input>>> {
        let mut entries = BTreeMap::new();
        if self.bridge_forward_yaml {
            entries.extend(self.yaml_variables.iter().map(|(key, value)| {
                let input =
                    pipeline_variables::Input::downstream(key.clone(), Some(value.clone()), false);
                (key.clone(), (input, false))
            }));
        }
        let yaml_has_aliases = self.bridge_forward_yaml
            && self
                .yaml_variables
                .values()
                .any(|value| REFERENCE.is_match(value));
        let inputs = if self.bridge_forward_pipeline || yaml_has_aliases {
            self.pipeline_inputs(app, db, repo, pipeline).await?
        } else {
            Vec::new()
        };
        if self.bridge_forward_pipeline {
            entries.extend(reports.iter().map(|(key, value)| {
                (
                    key.clone(),
                    (
                        pipeline_variables::Input::downstream(
                            key.clone(),
                            Some(value.clone()),
                            false,
                        ),
                        true,
                    ),
                )
            }));
            // CE copies the value as an env var unless a reference adds a file dependency.
            entries.extend(inputs.iter().map(|input| {
                let forwarded = pipeline_variables::Input::downstream(
                    input.key.clone(),
                    input.value.clone(),
                    input.raw,
                );
                (input.key.clone(), (forwarded, false))
            }));
        }
        {
            let mut values = entries
                .values_mut()
                .filter_map(|(entry, from_report)| {
                    if entry.raw {
                        return None;
                    }
                    let value = entry
                        .value
                        .as_mut()
                        .filter(|value| REFERENCE.is_match(value))?;
                    Some((value, *from_report))
                })
                .peekable();
            if values.peek().is_some() {
                let scope = self
                    .scoped_variables(app, db, repo, revision, inputs, reports)
                    .await?;
                let parent_id = pipeline.to_string();
                const MAX_EXPANDED_BYTES: usize = 10 * 1024 * 1024;
                for (value, from_report) in values {
                    let expanded = expand_references(value, MAX_EXPANDED_BYTES, |key| {
                        if key == "CI_PIPELINE_ID" {
                            return Some(parent_id.as_str());
                        }
                        match scope.get(key) {
                            Some(ExpansionVariable::Plain(plain)) => Some(plain.as_str()),
                            None if from_report => Some(""),
                            Some(ExpansionVariable::Masked) | None => None,
                        }
                    });
                    let Some(expanded) = expanded.filter(|value| !REFERENCE.is_match(value)) else {
                        return Ok(None);
                    };
                    *value = expanded;
                }
            }
        }
        Ok(Some(
            entries.into_values().map(|(entry, _)| entry).collect(),
        ))
    }
}

fn dynamic_target(target: &ProjectTarget) -> bool {
    REFERENCE.is_match(&target.project)
        || target
            .branch
            .as_deref()
            .is_some_and(|branch| REFERENCE.is_match(branch))
}

pub(crate) async fn worker(app: App) {
    let mut tick = tokio::time::interval(Duration::from_secs(2));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tick.tick().await;
        let mut healthy = true;
        if let Err(error) = run_pending(&app).await {
            healthy = false;
            eprintln!("CI child pipeline: {error:#}");
        }
        if let Err(error) = sync_downstream_status(&app.db).await {
            healthy = false;
            eprintln!("CI downstream trigger status: {error:#}");
        }
        app.probe.workers.ci_child.record(healthy);
    }
}

async fn run_pending(app: &App) -> Result<()> {
    let candidates = sqlx::query_as::<_, Candidate>(
        "SELECT c.project_id,j.pipeline_id,j.id AS job_id,coalesce(j.retry_actor,c.actor) AS actor
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id JOIN forge_projects p ON p.id=c.project_id
         WHERE j.bridge_includes IS NOT NULL AND j.status='pending' AND NOT j.retried
         AND j.downstream_pipeline_id IS NULL AND ci_resource_available(j.resource_group_id,j.pipeline_id)
         AND p.ready AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
         ORDER BY j.id LIMIT 16",
    ).fetch_all(&app.db).await?;
    for candidate in candidates {
        let id = candidate.job_id;
        if let Err(error) = run_one(app, candidate).await {
            eprintln!("CI trigger job {id}: {error:#}");
        }
    }
    Ok(())
}

pub(super) async fn try_policy_lock(repo: &Repo) -> Result<Option<File>> {
    let path = repo.path.clone();
    Ok(tokio::task::spawn_blocking(move || {
        let handle = File::open(path)?;
        match handle.try_lock_shared() {
            Ok(()) => Ok(Some(handle)),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(error)) => Err(error),
        }
    })
    .await??)
}

const INVALID_CHILD: &str = "downstream_pipeline_creation_failed";
const MAX_HIERARCHY_SIZE: i64 = 1000;

async fn lock_hierarchy(db: &mut PgConnection, pipeline: i64) -> Result<Option<(bool, bool)>> {
    let (root, cyclic): (i64, bool) = sqlx::query_as(
        "WITH RECURSIVE ancestry(id,project_id,ref,source) AS (
            SELECT id,project_id,coalesce(merge_request_ref,branch),source FROM ci_pipelines WHERE id=$1
            UNION
            SELECT parent.id,parent.project_id,coalesce(parent.merge_request_ref,parent.branch),parent.source FROM ancestry
            JOIN ci_jobs bridge ON bridge.downstream_pipeline_id=ancestry.id
            JOIN ci_pipelines parent ON parent.id=bridge.pipeline_id
         ) SELECT root.id,EXISTS (
            SELECT FROM ancestry WHERE source<>'parent_pipeline'
            GROUP BY project_id,ref,source HAVING count(*)>2
         ) FROM ancestry root WHERE NOT EXISTS (
            SELECT FROM ci_jobs bridge WHERE bridge.downstream_pipeline_id=root.id
         )",
    )
    .bind(pipeline)
    .fetch_one(&mut *db)
    .await?;
    let acquired: bool = sqlx::query_scalar(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('ci-hierarchy:' || $1::bigint::text,0))",
    )
    .bind(root)
    .fetch_one(&mut *db)
    .await?;
    if !acquired {
        return Ok(None);
    }
    // Take a fresh snapshot after locking so a committed sibling counts against the same limit.
    let full = sqlx::query_scalar(
        "WITH RECURSIVE hierarchy(id) AS (
            SELECT $1::bigint
            UNION
            SELECT bridge.downstream_pipeline_id FROM hierarchy
            JOIN ci_jobs bridge ON bridge.pipeline_id=hierarchy.id
            WHERE bridge.downstream_pipeline_id IS NOT NULL
         ) SELECT EXISTS (SELECT FROM hierarchy OFFSET $2)",
    )
    .bind(root)
    .bind(MAX_HIERARCHY_SIZE - 1)
    .fetch_one(db)
    .await?;
    Ok(Some((cyclic, full)))
}

struct Launch<'a> {
    repo: &'a Repo,
    revision: &'a Revision<'a>,
    source: PipelineSource,
    includes: Option<(&'a [yaml_serde::Value], i64)>,
    inputs: Option<&'a yaml_serde::Mapping>,
    bridge: ParentBridge,
}

async fn launch(
    app: &App,
    db: &mut PgConnection,
    target: Launch<'_>,
    variables: Vec<pipeline_variables::Input>,
) -> Result<Option<&'static str>> {
    let overrides = pipeline_variables::for_rules(&variables);
    let config = configuration(
        app,
        target.repo,
        target.revision.sha,
        Some(RuleContext {
            app,
            db,
            revision: target.revision,
            source: target.source,
            overrides: &overrides,
            inputs: target.inputs,
        }),
        target.includes,
    )
    .await?;
    let ready = match config {
        Configuration::Ready(_) => true,
        Configuration::Invalid(_) => false,
        _ => return Ok(Some(INVALID_CHILD)),
    };
    let downstream = insert(
        db,
        target.repo,
        target.revision,
        config,
        target.source,
        Some(target.bridge),
    )
    .await?;
    if !ready {
        return Ok(Some(INVALID_CHILD));
    }
    pipeline_variables::save(&app.ci_key, db, target.repo.id, downstream, variables)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    Ok(None)
}

enum ProjectResolution<T> {
    Busy,
    Rejected(&'static str),
    Ready(T),
}

#[derive(Clone, Copy)]
enum DestinationMode {
    Inspect,
    Lock,
}

struct Destination {
    repo: Repo,
    name: String,
    sha: String,
    tag: bool,
    role: Permission,
    policy: Option<File>,
}

async fn destination_access(
    app: &App,
    db: &mut PgConnection,
    source: Uuid,
    actor: &str,
    target: &ProjectTarget,
    scope: &BTreeMap<String, ExpansionVariable>,
    mode: DestinationMode,
) -> Result<ProjectResolution<Destination>> {
    use ProjectResolution::{Busy, Ready, Rejected};
    let select = |expression: &str| {
        expand_references(expression, 1024, |key| match scope.get(key) {
            Some(ExpansionVariable::Plain(value)) => Some(value.as_str()),
            Some(ExpansionVariable::Masked) => None,
            None => Some(""),
        })
    };
    let Some(project) = select(&target.project) else {
        return Ok(Rejected("downstream_bridge_project_not_found"));
    };
    if project.trim().is_empty() {
        return Ok(Rejected("downstream_project_trigger_resolved_to_empty"));
    }
    let (repo, default_branch) =
        match ci_downstream_repository(app, db, actor, &project.to_ascii_lowercase()).await {
            Ok(target) => target,
            Err(error) if error.0.is_client_error() => {
                return Ok(Rejected("downstream_bridge_project_not_found"));
            }
            Err(error) => anyhow::bail!(error.1),
        };
    if repo.id == source {
        return Ok(Rejected("invalid_bridge_trigger"));
    }
    let (grant, policy) = match mode {
        DestinationMode::Inspect => {
            if repo.permission < Permission::Write
                || !sqlx::query_scalar::<_, bool>(
                    "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
                )
                .bind(repo.id)
                .fetch_optional(&mut *db)
                .await?
                .unwrap_or(false)
            {
                return Ok(Rejected("insufficient_bridge_permissions"));
            }
            (Ok(repo.permission), None)
        }
        DestinationMode::Lock => {
            let Some(policy) = try_policy_lock(&repo).await? else {
                return Ok(Busy);
            };
            (
                crate::push_access::lock_level(db, repo.id, &repo.actor, repo.permission).await,
                Some(policy),
            )
        }
    };
    let role = match grant {
        Ok(role) => role,
        Err(error) if error.0.is_client_error() => {
            return Ok(Rejected("insufficient_bridge_permissions"));
        }
        Err(error) => anyhow::bail!(error.1),
    };
    let reference = match target.branch.as_deref() {
        Some(branch) => match select(branch) {
            Some(branch) => branch,
            None => return Ok(Rejected(INVALID_CHILD)),
        },
        None => format!("refs/heads/{default_branch}"),
    };
    let (name, sha, tag) = match pipeline_create::resolve_ref(&repo, &reference).await {
        Ok(revision) => revision,
        Err(error) if error.0.is_client_error() => return Ok(Rejected(INVALID_CHILD)),
        Err(error) => anyhow::bail!(error.1),
    };
    if !pipeline_create::ref_allowed(&repo, name, tag, role)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?
    {
        return Ok(Rejected("insufficient_bridge_permissions"));
    }
    Ok(Ready(Destination {
        repo,
        name: name.to_owned(),
        sha,
        tag,
        role,
        policy,
    }))
}

async fn launch_project(
    app: &App,
    db: &mut PgConnection,
    candidate: &Candidate,
    target: &ProjectTarget,
    scope: &BTreeMap<String, ExpansionVariable>,
    mut variables: Vec<pipeline_variables::Input>,
    cyclic: bool,
) -> Result<ProjectResolution<(Option<&'static str>, Option<File>)>> {
    use ProjectResolution::{Busy, Ready, Rejected};
    let Destination {
        repo,
        name,
        sha,
        tag,
        role,
        policy,
    } = match destination_access(
        app,
        db,
        candidate.project_id,
        &candidate.actor,
        target,
        scope,
        DestinationMode::Lock,
    )
    .await?
    {
        Ready(destination) => destination,
        Busy => return Ok(Busy),
        Rejected(reason) => return Ok(Rejected(reason)),
    };
    if cyclic {
        return Ok(Rejected("pipeline_loop_detected"));
    }
    if let Err(error) = pipeline_variables::validate(db, repo.id, role, &mut variables).await {
        if error.0.is_client_error() {
            // With overrides disabled even for the project owner, CE reaches downstream creation
            // and then reports its failure. Role denials keep the bridge permission reason.
            let restricted_role = error.1 == pipeline_variables::POLICY_DENIAL
                && sqlx::query_scalar::<_, bool>(
                    "SELECT pipeline_variable_role<>'no_one_allowed' FROM forge_projects WHERE id=$1",
                )
                .bind(repo.id)
                .fetch_one(&mut *db)
                .await?;
            let failure = if restricted_role {
                "insufficient_bridge_permissions"
            } else {
                INVALID_CHILD
            };
            return Ok(Rejected(failure));
        }
        anyhow::bail!(error.1);
    }
    let revision = trigger_revision(&repo, &name, &sha, tag)?;
    let result = launch(
        app,
        db,
        Launch {
            repo: &repo,
            revision: &revision,
            source: PipelineSource::Pipeline,
            includes: None,
            inputs: target.inputs.as_ref(),
            bridge: ParentBridge {
                job_id: candidate.job_id,
                child_depth: 0,
            },
        },
        variables,
    )
    .await?;
    Ok(Ready((result, policy)))
}

async fn parent_bridge(
    db: &mut PgConnection,
    pipeline: i64,
    job: i64,
    status: &str,
    actor: Option<&str>,
    mode: DestinationMode,
) -> sqlx::Result<Option<Parent>> {
    let lock = if matches!(mode, DestinationMode::Lock) {
        "FOR UPDATE OF j"
    } else {
        ""
    };
    sqlx::query_as(&format!(
        "SELECT c.branch,c.sha,c.before_sha,c.tag,c.source,c.protected_ref,c.child_depth,c.schedule_id,
         j.resource_group_id,j.bridge_includes,j.bridge_strategy IS NOT NULL AS bridge_waits,
         j.yaml_variables,j.bridge_forward_yaml,j.bridge_forward_pipeline
         FROM ci_jobs j JOIN ci_pipelines c ON c.id=j.pipeline_id
         WHERE c.id=$1 AND j.id=$2 AND j.status=$3 AND NOT j.retried AND j.bridge_includes IS NOT NULL
         AND j.downstream_pipeline_id IS NULL AND ($4::text IS NULL OR coalesce(j.retry_actor,c.actor)=$4)
         {lock}",
    ))
    .bind(pipeline)
    .bind(job)
    .bind(status)
    .bind(actor)
    .fetch_optional(db)
    .await
}

async fn manual_bridge_destination(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    job: i64,
    actor: &str,
    mode: DestinationMode,
) -> WebResult<Option<ProjectResolution<Destination>>> {
    let Some(parent) = parent_bridge(db, pipeline, job, "manual", None, mode)
        .await
        .map_err(internal)?
    else {
        return Ok(None);
    };
    let BridgeTarget::Project(target) = &parent.bridge_includes.0 else {
        return Ok(None);
    };
    let repo = Repo::authorized(app, actor.to_owned(), project, Permission::Manage)?;
    let reports = if dynamic_target(target) {
        super::dotenv::dependency_values(app, db, job, project).await?
    } else {
        BTreeMap::new()
    };
    let scope = parent
        .destination_scope(
            app,
            db,
            &repo,
            &parent.revision(actor),
            pipeline,
            target,
            &reports,
        )
        .await
        .map_err(internal)?;
    destination_access(app, db, project, actor, target, &scope, mode)
        .await
        .map(Some)
        .map_err(internal)
}

pub(crate) async fn manual_bridge_access(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    job: i64,
    actor: &str,
) -> WebResult<Option<File>> {
    match manual_bridge_destination(
        app,
        db,
        project,
        pipeline,
        job,
        actor,
        DestinationMode::Lock,
    )
    .await?
    {
        None => Ok(None),
        Some(ProjectResolution::Ready(destination)) => Ok(destination.policy),
        Some(ProjectResolution::Busy) => Err(WebError(
            StatusCode::SERVICE_UNAVAILABLE,
            "Repository is busy",
        )),
        Some(ProjectResolution::Rejected(_)) => Err(WebError(StatusCode::FORBIDDEN, "Forbidden")),
    }
}

pub(crate) async fn manual_bridge_can_play(
    app: &App,
    db: &mut PgConnection,
    project: Uuid,
    pipeline: i64,
    job: i64,
    actor: &str,
) -> WebResult<bool> {
    Ok(matches!(
        manual_bridge_destination(
            app,
            db,
            project,
            pipeline,
            job,
            actor,
            DestinationMode::Inspect
        )
        .await?,
        None | Some(ProjectResolution::Ready(_))
    ))
}

async fn run_one(app: &App, candidate: Candidate) -> Result<()> {
    let Candidate {
        project_id,
        pipeline_id,
        job_id,
        ref actor,
    } = candidate;
    let repo = Repo::authorized(app, actor.clone(), project_id, Permission::Manage);
    let Ok(repo) = repo else { return Ok(()) };
    let Some(_policy) = try_policy_lock(&repo).await? else {
        return Ok(());
    };
    let mut tx = app.db.begin().await?;
    // Share the lock order with edits to permissions, job claims and cancellation.
    let access =
        crate::push_access::lock_level(&mut tx, project_id, &repo.actor, Permission::Manage).await;
    let locked: Option<i64> = sqlx::query_scalar(
        "SELECT id FROM ci_pipelines WHERE id=$1 AND project_id=$2 FOR UPDATE SKIP LOCKED",
    )
    .bind(pipeline_id)
    .bind(project_id)
    .fetch_optional(&mut *tx)
    .await?;
    if locked.is_none() {
        return Ok(());
    }
    let parent = parent_bridge(
        &mut tx,
        pipeline_id,
        job_id,
        "pending",
        Some(&repo.actor),
        DestinationMode::Lock,
    )
    .await?;
    let Some(parent) = parent else { return Ok(()) };
    if !super::lock_resource(&mut tx, parent.resource_group_id, pipeline_id).await? {
        return Ok(());
    }
    let allowed = match access {
        Ok(role) => {
            crate::v4::pipeline_create::ref_allowed(&repo, &parent.branch, parent.tag, role)
                .await
                .map_err(|error| anyhow::anyhow!(error.1))?
        }
        Err(error) if error.0.is_client_error() => false,
        Err(error) => anyhow::bail!(error.1),
    };
    let revision = parent.revision(&repo.actor);
    let Some((cyclic, hierarchy_full)) = lock_hierarchy(&mut tx, pipeline_id).await? else {
        return Ok(());
    };
    let reports = if allowed && parent.uses_dotenv() {
        super::dotenv::dependency_values(app, &mut tx, job_id, project_id)
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?
    } else {
        BTreeMap::new()
    };
    // Keep both ref-policy locks through publication of the bridge and its pipeline.
    let mut _target_policy = None;
    let failure = if !allowed {
        Some("insufficient_bridge_permissions")
    } else if matches!(&parent.bridge_includes.0, BridgeTarget::Child(_)) && parent.child_depth >= 2
    {
        Some("reached_max_descendant_pipelines_depth")
    } else if hierarchy_full {
        Some("reached_max_pipeline_hierarchy_size")
    } else if let Some(variables) = parent
        .forwarded(app, &mut tx, &repo, &revision, pipeline_id, &reports)
        .await?
    {
        match &parent.bridge_includes.0 {
            BridgeTarget::Child(includes) => {
                launch(
                    app,
                    &mut tx,
                    Launch {
                        repo: &repo,
                        revision: &revision,
                        source: PipelineSource::ParentPipeline,
                        includes: Some((includes, pipeline_id)),
                        inputs: None,
                        bridge: ParentBridge {
                            job_id,
                            child_depth: parent.child_depth + 1,
                        },
                    },
                    variables,
                )
                .await?
            }
            BridgeTarget::Project(target) => {
                let scope = parent
                    .destination_scope(
                        app,
                        &mut tx,
                        &repo,
                        &revision,
                        pipeline_id,
                        target,
                        &reports,
                    )
                    .await?;
                match launch_project(app, &mut tx, &candidate, target, &scope, variables, cyclic)
                    .await?
                {
                    ProjectResolution::Busy => return Ok(()),
                    ProjectResolution::Rejected(failure) => Some(failure),
                    ProjectResolution::Ready((failure, policy)) => {
                        _target_policy = policy;
                        failure
                    }
                }
            }
        }
    } else {
        Some(INVALID_CHILD)
    };
    let status = if failure.is_some() {
        "failed"
    } else if parent.bridge_waits {
        "running"
    } else {
        "success"
    };
    sqlx::query(
        "UPDATE ci_jobs SET status=$2,started_at=coalesce(started_at,clock_timestamp()),
         finished_at=CASE WHEN $2='running' THEN NULL ELSE clock_timestamp() END,
         failure_reason=$3 WHERE id=$1",
    )
    .bind(job_id)
    .bind(status)
    .bind(failure)
    .execute(&mut *tx)
    .await?;
    advance(&mut tx, pipeline_id).await?;
    tx.commit().await?;
    Ok(())
}

async fn sync_downstream_status(db: &sqlx::PgPool) -> Result<()> {
    const NEXT: &str = "CROSS JOIN LATERAL (SELECT CASE
        WHEN b.bridge_strategy='depend' AND child.status='skipped' THEN 'failed'
        ELSE child.status END AS status) target";
    // Canceling the source leaves a cross-project target independent. A later
    // completion of that target still updates its mirror bridge.
    const CHANGED: &str = "b.bridge_strategy IS NOT NULL AND NOT b.retried
        AND (NOT b.bridge_canceled OR (
             b.bridge_strategy='mirror' AND child.source='pipeline'
             AND child.status IN ('success','failed') AND child.updated_at>b.finished_at))
        AND (child.status IN ('success','failed','canceled','skipped')
             OR (b.bridge_strategy='mirror' AND child.status='manual'))
        AND b.status<>target.status";
    for _ in 0..16 {
        let mut tx = db.begin().await?;
        // The downstream foreign key identifies the pipeline even across project boundaries.
        // Lock only the parent so downstream updates can commit without reversing the lock order.
        let parent: Option<i64> = sqlx::query_scalar(&format!(
            "SELECT c.id FROM ci_pipelines c WHERE EXISTS (
                SELECT FROM ci_jobs b JOIN ci_pipelines child ON child.id=b.downstream_pipeline_id {NEXT}
                WHERE b.pipeline_id=c.id AND {CHANGED})
             ORDER BY c.id LIMIT 1 FOR UPDATE OF c SKIP LOCKED"
        ))
        .fetch_optional(&mut *tx)
        .await?;
        let Some(pipeline) = parent else {
            return Ok(());
        };
        let changed = sqlx::query(&format!(
            "WITH changes AS (
                SELECT b.id,target.status FROM ci_jobs b
                JOIN ci_pipelines child ON child.id=b.downstream_pipeline_id {NEXT}
                WHERE b.pipeline_id=$1 AND {CHANGED}
             ) UPDATE ci_jobs b SET status=changes.status,failure_reason=NULL,
                finished_at=CASE WHEN changes.status='manual' THEN NULL ELSE clock_timestamp() END
             FROM changes WHERE b.id=changes.id"
        ))
        .bind(pipeline)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        if changed > 0 {
            advance(&mut tx, pipeline).await?;
        }
        tx.commit().await?;
    }
    Ok(())
}
