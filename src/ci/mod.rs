pub(crate) mod annotations;
pub(crate) mod artifact_expiry;
pub(crate) mod cache;
pub(crate) mod children;
mod composition;
mod config;
pub(crate) mod delayed;
pub(crate) mod deployments;
pub(crate) mod dotenv;
pub(crate) mod environment;
mod image;
mod include_rules;
pub(crate) mod inputs;
pub(crate) use inputs::ExpansionVariable;
pub(crate) mod job_inputs;
pub(crate) mod lint;
pub(crate) mod needs;
pub(crate) mod parallel;
pub(crate) mod remote;
mod rule_expression;
mod rule_paths;
mod rules;
pub(crate) mod secrets;
mod templates;
pub(crate) use config::ConfigVariable;
pub(crate) use rule_expression::{InputCondition, input_condition_tree};

pub(crate) fn historical_child_include(path: &str) -> anyhow::Result<serde_json::Value> {
    let literal = composition::include_path(path)?;
    anyhow::ensure!(
        path == literal && !path.contains(['$', '*', '?', '[', ']', '\\']),
        "historical child include must be one literal relative path"
    );
    let target = config::BridgeTarget::Child(vec![yaml_serde::Value::String(literal)]);
    Ok(serde_json::to_value(target)?)
}

pub(crate) const DEFAULT_JOB_TIMEOUT: i32 = 3600;
pub(crate) const MAX_JOB_TIMEOUT: i32 = 2_629_746;

#[derive(Clone, Copy, Default, PartialEq, Eq, serde::Deserialize, serde::Serialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum OverrideRole {
    NoOneAllowed,
    #[default]
    Developer,
    Maintainer,
    Owner,
}

impl OverrideRole {
    pub(crate) fn allows(self, permission: crate::access::Permission) -> bool {
        use crate::access::Permission;
        match self {
            Self::NoOneAllowed => false,
            Self::Developer => permission >= Permission::Write,
            Self::Maintainer => permission >= Permission::Maintain,
            Self::Owner => permission == Permission::Manage,
        }
    }
}

pub(crate) fn valid_variable_key(key: &str) -> bool {
    !key.is_empty()
        && key.len() <= 255
        && key.bytes().all(|b| b == b'_' || b.is_ascii_alphanumeric())
}

fn valid_workspace_path(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= 1024
        && !path.starts_with('/')
        && !path.chars().any(char::is_control)
        && !path.split('/').any(|part| part == "..")
}

use crate::{App, repository::Repo};
use anyhow::Result;
use sqlx::PgConnection;
use std::{borrow::Borrow, collections::BTreeMap, sync::LazyLock};
use uuid::Uuid;

pub(crate) fn ref_slug(reference: &str) -> String {
    reference
        .to_lowercase()
        .chars()
        .take(63)
        .map(|ch| {
            if ch.is_ascii_lowercase() || ch.is_ascii_digit() {
                ch
            } else {
                '-'
            }
        })
        .collect::<String>()
        .trim_matches('-')
        .to_owned()
}

pub(crate) fn expand_variables<K: Borrow<str> + Ord, V: AsRef<str>>(
    text: &str,
    variables: &BTreeMap<K, V>,
    keep_unknown: bool,
) -> String {
    static VARIABLE: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"\$\{([A-Za-z0-9_]+)\}|\$([A-Za-z0-9_]+)").unwrap());
    VARIABLE
        .replace_all(text, |parts: &regex::Captures<'_>| {
            let name = parts.get(1).or_else(|| parts.get(2)).unwrap().as_str();
            variables
                .get(name)
                .map(|value| value.as_ref().to_owned())
                .unwrap_or_else(|| {
                    if keep_unknown {
                        parts[0].to_owned()
                    } else {
                        String::new()
                    }
                })
        })
        .into_owned()
}

/// The slash after the UUID keeps Git hideRefs exceptions scoped to one receipt.
pub(crate) fn pipeline_reference(receipt: Uuid) -> String {
    format!("refs/forge/ci/{receipt}/head")
}

pub(crate) async fn retain(repo: &Repo, receipt: Uuid, sha: &str) -> Result<()> {
    let reference = pipeline_reference(receipt);
    let (status, _) = repo
        .run(
            crate::projects::git(),
            &["update-ref", &reference, sha],
            1024,
        )
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    anyhow::ensure!(status.success(), "Git could not retain the pipeline commit");
    Ok(())
}

enum Configuration {
    Missing,
    Skipped,
    Filtered(config::Rejection, Vec<ConfigVariable>),
    Invalid(String),
    Ready(config::PipelineConfig),
}

struct RuleContext<'a, 'db> {
    app: &'a App,
    db: &'db mut PgConnection,
    revision: &'a Revision<'a>,
    source: PipelineSource,
    overrides: &'a BTreeMap<String, String>,
    inputs: Option<&'a yaml_serde::Mapping>,
}

async fn configuration(
    app: &App,
    repo: &Repo,
    sha: &str,
    mut context: Option<RuleContext<'_, '_>>,
    child_includes: Option<(&[yaml_serde::Value], i64)>,
) -> Result<Configuration> {
    let include_context = match context.as_mut() {
        Some(context) => composition::IncludeContext {
            actor: context.revision.actor,
            pipeline: Some((context.revision, context.source)),
            static_lint: false,
            db: Some(&mut *context.db),
            // Channel text is a raw pipeline variable, never a selector for CI files.
            overrides: (context.source != PipelineSource::Chat).then_some(context.overrides),
            root_inputs: context.inputs,
        },
        None => composition::IncludeContext {
            actor: &repo.actor,
            pipeline: None,
            static_lint: false,
            db: None,
            overrides: None,
            root_inputs: None,
        },
    };
    let doc = match child_includes {
        Some((includes, parent_pipeline)) => {
            composition::load_child(app, include_context, repo, sha, includes, parent_pipeline)
                .await
        }
        None => {
            composition::load(
                app,
                include_context,
                repo,
                Some(sha),
                Some(sha),
                None,
                composition::ROOT,
            )
            .await
        }
    };
    let conf = match doc {
        Ok(Some(doc)) => {
            let mut context = context.filter(|context| {
                context.source == PipelineSource::MergeRequestEvent
                    || config::needs_context(&doc.map)
            });
            let environment = match context.as_mut() {
                Some(context) => Some(rule_environment(repo, &doc.map, context).await?),
                None => None,
            };
            config::compile(
                doc.map,
                environment.as_ref(),
                context.map(|context| context.db),
                doc.includes_filtered,
                Some((repo, sha)),
            )
            .await
        }
        Ok(None) => return Ok(Configuration::Missing),
        Err(e) if e.is::<composition::ReadError>() => return Err(e),
        Err(e) => Err(e),
    };
    Ok(match conf {
        Ok(config) => match config.rejected {
            Some(reason) => Configuration::Filtered(reason, config.config_variables),
            None => Configuration::Ready(config),
        },
        Err(error) if error.is::<composition::ReadError>() => return Err(error),
        Err(error) => Configuration::Invalid(
            format!("{error:#}")
                .chars()
                .filter(|c| !c.is_control())
                .take(800)
                .collect(),
        ),
    })
}

pub(crate) async fn config_variables(
    app: &App,
    repo: &Repo,
    sha: &str,
) -> Result<Vec<ConfigVariable>> {
    match configuration(app, repo, sha, None, None).await? {
        Configuration::Ready(config) => Ok(config.config_variables),
        Configuration::Filtered(_, variables) => Ok(variables),
        _ => Ok(Vec::new()),
    }
}

pub(crate) async fn prefill(app: &App, repo: &Repo, sha: &str) -> Result<Vec<ConfigVariable>> {
    let Configuration::Ready(config) = configuration(app, repo, sha, None, None).await? else {
        return Ok(Vec::new());
    };
    let mut variables = config.config_variables;
    variables.retain(|variable| {
        variable
            .description
            .as_ref()
            .is_some_and(|text| !text.is_empty())
    });
    variables.sort_by(|left, right| left.key.cmp(&right.key));
    Ok(variables)
}

pub(crate) struct Revision<'a> {
    pub name: &'a str,
    pub before: Option<&'a str>,
    pub sha: &'a str,
    pub actor: &'a str,
    pub tag: bool,
    pub protected: bool,
    pub push_receipt: Option<Uuid>,
    pub merge_request: Option<&'a MergeRequestPipeline>,
    pub open_merge_requests: Option<&'a str>,
}

pub(crate) struct MergeRequestPipeline {
    pub automatic: bool,
    pub id: Uuid,
    pub reference: String,
    pub variables: BTreeMap<&'static str, String>,
}

#[derive(Clone, Copy, sqlx::Type, PartialEq, Eq)]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum PipelineSource {
    Push,
    Api,
    Chat,
    Web,
    Schedule,
    Trigger,
    ParentPipeline,
    Pipeline,
    MergeRequestEvent,
}

impl PipelineSource {
    fn name(self) -> &'static str {
        match self {
            Self::Push => "push",
            Self::Api => "api",
            Self::Chat => "chat",
            Self::Web => "web",
            Self::Schedule => "schedule",
            Self::Trigger => "trigger",
            Self::ParentPipeline => "parent_pipeline",
            Self::Pipeline => "pipeline",
            Self::MergeRequestEvent => "merge_request_event",
        }
    }
}

async fn rule_variables(
    repo: &Repo,
    revision: &Revision<'_>,
    source: PipelineSource,
) -> Result<BTreeMap<String, String>> {
    let mut values = BTreeMap::from([
        ("CI_PIPELINE_SOURCE".into(), source.name().into()),
        ("CI_COMMIT_SHA".into(), revision.sha.into()),
        ("CI_COMMIT_REF_NAME".into(), revision.name.into()),
        ("CI_COMMIT_REF_SLUG".into(), ref_slug(revision.name)),
        (
            "CI_COMMIT_REF_PROTECTED".into(),
            revision.protected.to_string(),
        ),
        (
            "CI_COMMIT_BEFORE_SHA".into(),
            revision
                .before
                .unwrap_or("0000000000000000000000000000000000000000")
                .into(),
        ),
    ]);
    if let Some(merge_request) = revision.merge_request {
        values.extend(
            merge_request
                .variables
                .iter()
                .map(|(key, value)| ((*key).to_owned(), value.clone())),
        );
    } else {
        let variable = if revision.tag {
            "CI_COMMIT_TAG"
        } else {
            "CI_COMMIT_BRANCH"
        };
        values.insert(variable.into(), revision.name.into());
    }
    if let Some(open) = revision.open_merge_requests {
        values.insert("CI_OPEN_MERGE_REQUESTS".into(), open.to_owned());
    }
    if source == PipelineSource::Trigger {
        values.insert("CI_PIPELINE_TRIGGERED".into(), "true".into());
    }
    if let Some(default_branch) = repo
        .output(&["symbolic-ref", "--short", "HEAD"], 2048)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?
    {
        values.insert(
            "CI_DEFAULT_BRANCH".into(),
            String::from_utf8_lossy(&default_branch).trim_end().into(),
        );
    }
    Ok(values)
}

async fn rule_environment<'a>(
    repo: &'a Repo,
    doc: &yaml_serde::Mapping,
    context: &mut RuleContext<'a, '_>,
) -> Result<config::RuleEnvironment<'a>> {
    let revision = context.revision;
    let builtin = rule_variables(repo, revision, context.source).await?;
    let project = if config::has_rules(doc) {
        crate::v4::ci_variables::for_rules(context.app, context.db, repo, revision)
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?
    } else {
        BTreeMap::new()
    };
    let before = if context.source == PipelineSource::Push && !revision.tag {
        revision.before
    } else {
        None
    };
    let files = rule_paths::Required::from_config(doc)
        .read(repo, revision.sha, before)
        .await?;
    Ok(config::RuleEnvironment {
        app: context.app,
        actor: revision.actor,
        repo,
        sha: revision.sha,
        builtin,
        project,
        overrides: context.overrides,
        files,
    })
}

pub(crate) async fn on_push(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    revision: Revision<'_>,
    skip_option: bool,
) -> Result<()> {
    let open_merge_requests = if revision.tag {
        None
    } else if let Some(receipt) = revision.push_receipt {
        let value: Option<String> = sqlx::query_scalar(
            "SELECT string_agg(reference,',' ORDER BY iid) FROM (
                SELECT p.owner||'/'||p.name||'!'||r.iid reference,r.iid
                FROM review_diff_versions d JOIN reviews r ON r.id=d.review_id
                JOIN forge_projects p ON p.id=r.project_id
                LEFT JOIN review_sources f ON f.review_id=r.id
                WHERE d.event_id=$1 AND coalesce(f.source_project_id,r.project_id)=$2 AND r.source_branch=$3
                AND NOT coalesce(f.detached,false) AND EXISTS(SELECT FROM forge_readable_projects($4) p WHERE p.id=r.project_id)
                ORDER BY r.iid LIMIT 4
             ) open",
        ).bind(receipt).bind(repo.id).bind(revision.name).bind(revision.actor).fetch_one(&mut *db).await?;
        value
    } else {
        None
    };
    if open_merge_requests.is_some()
        && sqlx::query_scalar::<_, bool>(
            "SELECT skip_branch_pipelines_for_mrs FROM forge_projects WHERE id=$1",
        )
        .bind(repo.id)
        .fetch_one(&mut *db)
        .await?
    {
        return Ok(());
    }
    let revision = Revision {
        open_merge_requests: open_merge_requests.as_deref(),
        ..revision
    };
    let config = if skip_option || skip_message(repo, revision.sha).await? {
        if composition::root_exists(repo, revision.sha).await? {
            Configuration::Skipped
        } else {
            Configuration::Missing
        }
    } else {
        configuration(
            app,
            repo,
            revision.sha,
            Some(RuleContext {
                app,
                db,
                revision: &revision,
                source: PipelineSource::Push,
                overrides: &BTreeMap::new(),
                inputs: None,
            }),
            None,
        )
        .await?
    };
    if !matches!(config, Configuration::Missing | Configuration::Filtered(..)) {
        insert(db, repo, &revision, config, PipelineSource::Push, None).await?;
    }
    Ok(())
}

// --no-walk limits the matching to the pushed tip. Git scans the message without
// transferring it back to the server, even if the pushed commit is very large.
async fn skip_message(repo: &Repo, sha: &str) -> Result<bool> {
    let matched = repo
        .read(
            &[
                "log",
                "--no-walk",
                "--no-notes",
                "--format=%H",
                "--fixed-strings",
                "--regexp-ignore-case",
                "--grep=[ci skip]",
                "--grep=[ci_skip]",
                "--grep=[ci-skip]",
                "--grep=[skip ci]",
                "--grep=[skip_ci]",
                "--grep=[skip-ci]",
                sha,
                "--",
            ],
            64,
        )
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
    Ok(!matched.is_empty())
}

pub(crate) enum TriggerResult {
    Started(i64),
    Rejected(&'static str),
    Invalid(String),
}

pub(crate) struct Trigger<'a> {
    pub name: &'a str,
    pub sha: &'a str,
    pub tag: bool,
    pub source: PipelineSource,
    pub overrides: &'a BTreeMap<String, String>,
    pub inputs: Option<&'a yaml_serde::Mapping>,
}

pub(crate) async fn from_trigger(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    trigger: Trigger<'_>,
) -> Result<TriggerResult> {
    submit(app, db, repo, trigger, None, None).await
}

pub(crate) async fn from_merge_request(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    trigger: Trigger<'_>,
    merge_request: &MergeRequestPipeline,
) -> Result<TriggerResult> {
    submit(app, db, repo, trigger, Some(merge_request), None).await
}

pub(crate) async fn from_chat(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    trigger: Trigger<'_>,
    command: &str,
) -> Result<TriggerResult> {
    if skip_message(repo, trigger.sha).await? && composition::root_exists(repo, trigger.sha).await?
    {
        let revision = trigger_revision(repo, trigger.name, trigger.sha, trigger.tag)?;
        let id = insert(
            db,
            repo,
            &revision,
            Configuration::Skipped,
            PipelineSource::Chat,
            None,
        )
        .await?;
        return Ok(TriggerResult::Started(id));
    }
    submit(app, db, repo, trigger, None, Some(command)).await
}

async fn submit(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    trigger: Trigger<'_>,
    merge_request: Option<&MergeRequestPipeline>,
    chat_job: Option<&str>,
) -> Result<TriggerResult> {
    anyhow::ensure!(
        (trigger.source == PipelineSource::Chat) == chat_job.is_some(),
        "chat requires a single named job"
    );
    let Trigger {
        name,
        sha,
        tag,
        source,
        overrides,
        inputs,
    } = trigger;
    let revision = if let Some(merge_request) = merge_request {
        Revision {
            name,
            sha,
            actor: &repo.actor,
            before: None,
            tag: false,
            protected: false,
            push_receipt: None,
            merge_request: Some(merge_request),
            open_merge_requests: None,
        }
    } else {
        trigger_revision(repo, name, sha, tag)?
    };
    let mut config = configuration(
        app,
        repo,
        sha,
        Some(RuleContext {
            app,
            db,
            revision: &revision,
            source,
            overrides,
            inputs,
        }),
        None,
    )
    .await?;
    // Match CE's RemoveUnwantedChatJobs before creating a pipeline, jobs,
    // deployments or hooks. A ChatOps command cannot launch a downstream pipeline.
    if let (Some(name), Configuration::Ready(plan)) = (chat_job, &mut config) {
        plan.jobs.retain(|job| job.name == name);
        if !matches!(plan.jobs.as_slice(),[job] if job.rule_error.is_none()
            && job.bridge_target.is_none() && job.parallel.is_none()
            && !job.manual && job.delayed_seconds.is_none() && job.run_when!="on_failure"
            && job.needs.as_ref().is_none_or(Vec::is_empty)
            && job.dependencies.as_ref().is_none_or(Vec::is_empty)
            && job.cross_pipeline_needs.is_empty())
        {
            return Ok(TriggerResult::Rejected(
                "No independent ChatOps job with this name",
            ));
        }
    }
    Ok(match (source, config) {
        (_, config @ Configuration::Ready(_)) => {
            TriggerResult::Started(insert(db, repo, &revision, config, source, None).await?)
        }
        // Automatic requests have no API caller to receive a validation error.
        // Persist it as the failed pipeline shown on the merge request.
        (_, config @ Configuration::Invalid(_))
            if source == PipelineSource::Schedule
                || merge_request.is_some_and(|mr| mr.automatic) =>
        {
            TriggerResult::Started(insert(db, repo, &revision, config, source, None).await?)
        }
        (
            PipelineSource::Api,
            Configuration::Filtered(reason @ config::Rejection::NoRunnableJobs, _),
        ) => TriggerResult::Invalid(reason.message().into()),
        (_, Configuration::Filtered(reason, _)) => TriggerResult::Rejected(reason.message()),
        (_, Configuration::Invalid(reason)) => TriggerResult::Invalid(reason),
        (PipelineSource::MergeRequestEvent, Configuration::Missing) => {
            TriggerResult::Rejected("Missing CI config file")
        }
        _ => TriggerResult::Rejected("No valid CI configuration on this ref"),
    })
}

fn trigger_revision<'a>(
    repo: &'a Repo,
    name: &'a str,
    sha: &'a str,
    tag: bool,
) -> Result<Revision<'a>> {
    Ok(Revision {
        name,
        sha,
        before: None,
        actor: &repo.actor,
        tag,
        protected: is_protected(repo, name, tag)?,
        push_receipt: None,
        merge_request: None,
        open_merge_requests: None,
    })
}

pub(crate) fn is_protected(repo: &Repo, name: &str, tag: bool) -> Result<bool> {
    Ok(if tag {
        crate::protection::tags::Policy::load(&repo.path)?.matches(name.as_bytes())
    } else {
        crate::protection::branches::Policy::load(&repo.path)?.matches(name.as_bytes())
    })
}

struct ParentBridge {
    job_id: i64,
    child_depth: i16,
}

pub(crate) async fn next_pipeline_iid(db: &mut PgConnection, project: Uuid) -> sqlx::Result<i64> {
    sqlx::query_scalar("INSERT INTO ci_pipeline_counters(project_id,last_iid) VALUES($1,1)
        ON CONFLICT(project_id) DO UPDATE SET last_iid=ci_pipeline_counters.last_iid+1 RETURNING last_iid")
        .bind(project).fetch_one(db).await
}

async fn insert(
    db: &mut PgConnection,
    repo: &Repo,
    revision: &Revision<'_>,
    config: Configuration,
    source: PipelineSource,
    parent: Option<ParentBridge>,
) -> Result<i64> {
    let checkout_id = revision.push_receipt.unwrap_or_else(Uuid::new_v4);
    let iid = next_pipeline_iid(db, repo.id).await?;
    let (status, error) = match &config {
        Configuration::Ready(_) => ("pending", None),
        Configuration::Skipped => ("skipped", None),
        Configuration::Invalid(message) => ("failed", Some(message.as_str())),
        Configuration::Missing | Configuration::Filtered(..) => {
            anyhow::bail!("no pipeline configuration")
        }
    };
    let child_depth = parent.as_ref().map_or(0, |bridge| bridge.child_depth);
    let id:i64=sqlx::query_scalar("INSERT INTO ci_pipelines(iid,project_id,push_receipt,checkout_id,source,tag,sha,before_sha,branch,actor,status,config_error,protected_ref,child_depth,
        merge_request_id,merge_request_ref,merge_request_variables,open_merge_requests,keep_latest_artifact)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
          (SELECT p.keep_latest_artifact AND s.keep_latest_artifact
           FROM forge_projects p CROSS JOIN ci_artifact_settings s WHERE p.id=$2)) RETURNING id").bind(iid).bind(repo.id).bind(revision.push_receipt)
        .bind(checkout_id).bind(source).bind(revision.tag)
        .bind(revision.sha).bind(revision.before).bind(revision.name).bind(revision.actor).bind(status).bind(error).bind(revision.protected).bind(child_depth)
        .bind(revision.merge_request.map(|merge_request| merge_request.id))
        .bind(revision.merge_request.map(|merge_request| merge_request.reference.as_str()))
        .bind(revision.merge_request.map(|merge_request| sqlx::types::Json(&merge_request.variables)))
        .bind(revision.open_merge_requests)
        .fetch_one(&mut *db).await?;
    if let Some(parent) = parent {
        // Job inserts snapshot their triggering bridge in the same transaction.
        let linked = sqlx::query(
            "UPDATE ci_jobs SET downstream_pipeline_id=$2 WHERE id=$1 AND downstream_pipeline_id IS NULL",
        )
        .bind(parent.job_id)
        .bind(id)
        .execute(&mut *db)
        .await?;
        anyhow::ensure!(
            linked.rows_affected() == 1,
            "could not link the child pipeline"
        );
    }
    if let Configuration::Ready(config) = config {
        let mut stages: Vec<_> = config
            .jobs
            .iter()
            .filter_map(|job| {
                job.environment
                    .as_ref()
                    .map(|environment| (job.index, environment))
            })
            .collect();
        stages.sort_by_key(|(stage, _)| *stage);
        let mut linked = BTreeMap::new();
        for (_, environment) in stages {
            if let std::collections::btree_map::Entry::Vacant(entry) =
                linked.entry(environment.name.clone())
            {
                entry.insert(environment.link(db, repo.id).await?);
            }
        }
        let groups: Vec<&str> = config
            .jobs
            .iter()
            .filter_map(|j| j.resource_group.as_deref())
            .collect();
        if !groups.is_empty() {
            sqlx::query(
                "INSERT INTO ci_resource_groups(project_id,key)
                SELECT DISTINCT $1::uuid,key FROM unnest($2::text[]) AS key ORDER BY key
                ON CONFLICT(project_id,key) DO NOTHING",
            )
            .bind(repo.id)
            .bind(&groups)
            .execute(&mut *db)
            .await?;
        }
        for j in config.jobs {
            let environment_id = j
                .environment
                .as_ref()
                .map(|environment| linked[&environment.name]);
            let auto_stop = j
                .environment
                .as_ref()
                .map(environment::Environment::stop_seconds)
                .transpose()?
                .flatten();
            sqlx::query("INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,
                artifact_paths,dependencies,yaml_variables,manual_job,allow_failure,image,needs,environment,bridge_includes,bridge_strategy,
                bridge_forward_yaml,bridge_forward_pipeline,cross_pipeline_needs,artifact_expire_in,artifact_access,
                environment_id,environment_auto_stop_seconds,failure_reason,finished_at,timeout_seconds,node_index,node_total,delayed_seconds,
                artifact_dotenv_paths,allow_failure_exit_codes,run_when,job_input_spec,artifact_junit_paths,artifact_when,cache,artifact_codequality_paths,artifact_coverage_format,artifact_coverage_path,artifact_annotations_paths,pages_publish,resource_group_id,services,retry_remaining)
                VALUES($1,$2,$3,$4,$5,$6,$7,CASE WHEN $25 THEN 'failed' ELSE 'created' END,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,
                       CASE WHEN $25 THEN 'rules_parse_failure' END,CASE WHEN $25 THEN clock_timestamp() END,$26,$27,$28,$29,$30,$31,$32,$33,$34,$35,$36,$37,$38,$39,$40,$41,
                       (SELECT id FROM ci_resource_groups WHERE project_id=$42 AND key=$43),$44,$45)")
                .bind(id).bind(j.name).bind(j.stage).bind(j.index).bind(j.script).bind(j.after).bind(j.tags)
                .bind(j.artifact_paths).bind(j.dependencies).bind(sqlx::types::Json(j.variables))
                .bind(j.manual).bind(j.allow_failure).bind(j.image.map(sqlx::types::Json)).bind(j.needs)
                .bind(j.environment.map(sqlx::types::Json)).bind(j.bridge_target.map(sqlx::types::Json)).bind(j.bridge_strategy)
                .bind(j.bridge_forward.yaml_variables).bind(j.bridge_forward.pipeline_variables)
                .bind(sqlx::types::Json(j.cross_pipeline_needs)).bind(j.artifact_expire_in).bind(j.artifact_access)
                .bind(environment_id)
                .bind(auto_stop)
                .bind(j.rule_error.is_some())
                .bind(j.timeout_seconds)
                .bind(j.parallel.as_ref().map(|node| node.index))
                .bind(j.parallel.as_ref().map_or(1, |node| node.total))
                .bind(j.delayed_seconds)
                .bind(j.artifact_dotenv_paths)
                .bind(j.allow_failure_exit_codes)
                .bind(j.run_when)
                .bind(sqlx::types::Json(j.job_inputs))
                .bind(j.artifact_junit_paths)
                .bind(j.artifact_when)
                .bind(sqlx::types::Json(j.cache))
                .bind(j.artifact_codequality_paths)
                .bind(j.artifact_coverage_report.as_ref().map(|report| report.coverage_format.name()))
                .bind(j.artifact_coverage_report.map(|report| report.path))
                .bind(j.artifact_annotations_paths)
                .bind(j.pages_publish)
                .bind(repo.id).bind(j.resource_group).bind(sqlx::types::Json(j.services)).bind(i16::from(j.retry))
                .execute(&mut *db).await?;
        }
        advance(db, id).await?;
    }
    retain(repo, checkout_id, revision.sha).await?;
    Ok(id)
}

/// Serialize runner and bridge claims across pipelines. A fresh statement after
/// taking the row lock observes any claim committed since candidate selection.
pub(crate) async fn lock_resource(
    db: &mut PgConnection,
    group: Option<i64>,
    pipeline: i64,
) -> sqlx::Result<bool> {
    let Some(group) = group else { return Ok(true) };
    if sqlx::query("SELECT id FROM ci_resource_groups WHERE id=$1 FOR NO KEY UPDATE SKIP LOCKED")
        .bind(group)
        .fetch_optional(&mut *db)
        .await?
        .is_none()
    {
        return Ok(false);
    }
    sqlx::query_scalar("SELECT ci_resource_available($1,$2)")
        .bind(group)
        .bind(pipeline)
        .fetch_one(db)
        .await
}

/// Call with the pipeline row locked, or while inserting it in this transaction.
/// Optional manual jobs become playable but do not hold up a later stage.
pub(crate) async fn advance(db: &mut PgConnection, pipeline: i64) -> sqlx::Result<()> {
    let (already_failed, canceled, canceling, dag, conditional, outdated): (bool, bool, bool, bool, bool, bool) =
        sqlx::query_as(
        "SELECT coalesce(bool_or(status='failed' AND NOT allow_failure),false),
                coalesce(bool_or(status='canceled' AND NOT allow_failure),false),
                coalesce(bool_or(status='canceling'),false),coalesce(bool_or(needs IS NOT NULL),false),
                coalesce(bool_or(run_when<>'on_success'),false),
                coalesce(bool_or(CASE WHEN status='created' AND environment_id IS NOT NULL
                    THEN ci_job_has_outdated_deployment(id) END),false)
         FROM ci_jobs WHERE pipeline_id=$1 AND NOT retried",
    )
    .bind(pipeline)
    .fetch_one(&mut *db)
    .await?;
    if dag || conditional || outdated {
        needs::advance(db, pipeline, conditional).await?;
    } else if already_failed || canceled || canceling {
        sqlx::query("UPDATE ci_jobs SET status='skipped' WHERE pipeline_id=$1 AND NOT retried AND status='created'")
            .bind(pipeline).execute(&mut *db).await?;
    } else {
        sqlx::query(
            "WITH barrier AS (
                SELECT min(stage_index) stage FROM ci_jobs WHERE pipeline_id=$1 AND NOT retried
                AND (status IN ('pending','running','scheduled') OR (status='manual' AND NOT allow_failure)
                     OR (status='created' AND (NOT manual_job OR NOT allow_failure OR retry_actor IS NOT NULL)))
             )
             UPDATE ci_jobs j SET
                status=CASE WHEN manual_job AND retry_actor IS NULL THEN 'manual'
                            WHEN delayed_seconds IS NOT NULL AND retry_actor IS NULL THEN 'scheduled' ELSE 'pending' END,
                pending_at=CASE WHEN retry_actor IS NOT NULL OR (NOT manual_job AND delayed_seconds IS NULL) THEN clock_timestamp() END,
                scheduled_at=CASE WHEN delayed_seconds IS NOT NULL AND retry_actor IS NULL
                    THEN clock_timestamp() + delayed_seconds * interval '1 second' END
             FROM barrier WHERE j.pipeline_id=$1 AND NOT j.retried AND j.status='created'
             AND (barrier.stage IS NULL OR j.stage_index<=barrier.stage)"
        ).bind(pipeline).execute(&mut *db).await?;
    }
    deployments::record_eligible(db, pipeline).await?;
    // Generic statuses are part of the final result, but never participate in scheduling.
    let (running,pending,required_manual,finished,scheduled,failed,any_canceled): (bool,bool,bool,bool,bool,bool,bool) = sqlx::query_as(
        "SELECT coalesce(bool_or(status='running' OR
                    (status='pending' AND bridge_strategy='mirror' AND downstream_pipeline_id IS NOT NULL)),false),
                coalesce(bool_or(status='pending'),false),
                coalesce(bool_or(status='manual' AND NOT allow_failure),false),
                coalesce(bool_or(status IN ('failed','canceled','success')),false),
                coalesce(bool_or(status='scheduled'),false),
                coalesce(bool_or(status='failed' AND NOT allow_failure),false),
                coalesce(bool_or(status='canceled' AND NOT allow_failure),false)
         FROM ci_commit_statuses WHERE pipeline_id=$1 AND NOT retried"
    ).bind(pipeline).fetch_one(&mut *db).await?;
    let status = if running || pending && scheduled {
        "running"
    } else if pending {
        "pending"
    } else if scheduled {
        if required_manual {
            "manual"
        } else {
            "scheduled"
        }
    } else if canceling {
        "canceling"
    } else if failed {
        "failed"
    } else if any_canceled {
        "canceled"
    } else if required_manual {
        "manual"
    } else if finished {
        "success"
    } else {
        "skipped"
    };
    sqlx::query(
        "UPDATE ci_pipelines SET status=CASE
            WHEN $2='pending' AND status IN ('running','failed','success','canceling','canceled') THEN 'running'
            ELSE $2 END,updated_at=clock_timestamp() WHERE id=$1",
    )
    .bind(pipeline)
    .bind(status)
    .execute(&mut *db)
    .await?;
    if matches!(
        status,
        "success" | "failed" | "canceled" | "skipped" | "manual"
    ) {
        sqlx::query(
            "INSERT INTO ci_junit_history_queue(pipeline_id)
             SELECT c.id FROM ci_pipelines c JOIN forge_projects p ON p.id=c.project_id
             WHERE c.id=$1 AND NOT c.tag AND c.branch=p.default_branch
               AND EXISTS(SELECT FROM ci_jobs j JOIN ci_job_artifacts a
                    ON a.job_id=j.id AND a.file_type='junit'
                    WHERE j.pipeline_id=c.id AND j.status='failed' AND NOT j.retried)
             ON CONFLICT(pipeline_id) DO NOTHING",
        )
        .bind(pipeline)
        .execute(db)
        .await?;
    }
    Ok(())
}
