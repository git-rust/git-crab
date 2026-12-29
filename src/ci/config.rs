use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use yaml_serde::{Mapping, Value};

use super::{cache, delayed, rule_paths, rules, valid_workspace_path};

#[derive(Deserialize)]
#[serde(untagged)]
enum Commands {
    Single(String),
    Many(Vec<String>),
}

impl Commands {
    fn lines(self) -> Result<Vec<String>> {
        let lines = match self {
            Self::Single(line) => vec![line],
            Self::Many(lines) => lines,
        };
        ensure!(
            lines.len() <= 256
                && lines
                    .iter()
                    .all(|s| !s.contains('\0') && !s.trim().is_empty()),
            "invalid script commands"
        );
        Ok(lines)
    }
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields, default)]
struct Defaults {
    image: Option<super::image::Config>,
    services: Option<Vec<super::image::Config>>,
    retry: Option<u8>,
    before_script: Option<Commands>,
    after_script: Option<Commands>,
    tags: Option<Vec<String>>,
    cache: Option<cache::Definition>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Artifacts {
    #[serde(default)]
    paths: Vec<String>,
    expire_in: Option<String>,
    access: Option<ArtifactAccess>,
    public: Option<bool>,
    when: ArtifactWhen,
    reports: Option<ArtifactReports>,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "snake_case")]
enum ArtifactWhen {
    #[default]
    OnSuccess,
    OnFailure,
    Always,
}

impl ArtifactWhen {
    fn name(&self) -> &'static str {
        match self {
            Self::OnSuccess => "on_success",
            Self::OnFailure => "on_failure",
            Self::Always => "always",
        }
    }
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct ArtifactReports {
    junit: Option<ReportPaths>,
    dotenv: Option<ReportPaths>,
    codequality: Option<ReportPaths>,
    coverage_report: Option<CoverageReport>,
    annotations: Option<ReportPaths>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct CoverageReport {
    pub(super) coverage_format: CoverageFormat,
    pub(super) path: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum CoverageFormat {
    Cobertura,
    Jacoco,
}

impl CoverageFormat {
    pub(super) fn name(&self) -> &'static str {
        match self {
            Self::Cobertura => "cobertura",
            Self::Jacoco => "jacoco",
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum ReportPaths {
    One(String),
    Many(Vec<String>),
}

impl ReportPaths {
    fn into_paths(self) -> Vec<String> {
        match self {
            Self::One(path) => vec![path],
            Self::Many(paths) => paths,
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
#[repr(i16)]
enum ArtifactAccess {
    #[default]
    All = 0,
    Developer = 30,
    Maintainer = 40,
    None = 100,
}

impl Artifacts {
    fn access(&self) -> Result<ArtifactAccess> {
        ensure!(
            self.access.is_none() || self.public.is_none(),
            "artifact access and public are mutually exclusive"
        );
        Ok(self.access.unwrap_or(if self.public == Some(false) {
            ArtifactAccess::Developer
        } else {
            ArtifactAccess::All
        }))
    }
}

#[derive(Deserialize, Default, PartialEq)]
#[serde(rename_all = "snake_case")]
enum When {
    #[default]
    OnSuccess,
    Always,
    OnFailure,
    Manual,
    Delayed,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum LegacyRef {
    Branches,
    Tags,
    Chat,
    MergeRequests,
}

impl LegacyRef {
    fn matches(&self, context: &RuleEnvironment<'_>) -> bool {
        match self {
            Self::Branches => context.builtin.contains_key("CI_COMMIT_BRANCH"),
            Self::Tags => context.builtin.contains_key("CI_COMMIT_TAG"),
            Self::Chat => context
                .builtin
                .get("CI_PIPELINE_SOURCE")
                .is_some_and(|source| source == "chat"),
            Self::MergeRequests => context.is_merge_request(),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct JobConfig {
    image: Option<super::image::Config>,
    services: Option<Vec<super::image::Config>>,
    retry: Option<u8>,
    #[serde(default)]
    when: When,
    #[serde(default, deserialize_with = "delayed::deserialize")]
    start_in: Option<Value>,
    #[serde(default, deserialize_with = "rules::deserialize_optional")]
    rules: Option<Vec<rules::Rule>>,
    only: Option<Vec<LegacyRef>>,
    except: Option<Vec<LegacyRef>>,
    allow_failure: Option<AllowFailure>,
    inherit: Option<Inherit>,
    variables: Option<BTreeMap<String, String>>,
    inputs: Option<Mapping>,
    script: Option<Commands>,
    trigger: Option<TriggerDefinition>,
    before_script: Option<Commands>,
    after_script: Option<Commands>,
    timeout: Option<String>,
    stage: Option<String>,
    tags: Option<Vec<String>>,
    cache: Option<cache::Definition>,
    artifacts: Option<Artifacts>,
    pages: Option<Pages>,
    publish: Option<String>,
    dependencies: Option<Vec<String>>,
    #[serde(default, deserialize_with = "super::needs::deserialize_optional")]
    needs: Option<Vec<super::needs::Need>>,
    resource_group: Option<String>,
    environment: Option<super::environment::Definition>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Pages {
    Flag(bool),
    Options(PagesOptions),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PagesOptions {
    publish: Option<String>,
    // CE accepts these two options, but only EE deploys parallel sites.
    #[serde(rename = "path_prefix")]
    _path_prefix: Option<String>,
    #[serde(rename = "expire_in")]
    _expire_in: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum AllowFailure {
    Boolean(bool),
    Conditional(AllowFailureCriteria),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AllowFailureCriteria {
    exit_codes: Option<ExitCodes>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum ExitCodes {
    One(i32),
    Many(Vec<i32>),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inherit {
    default: Option<Inheritance>,
    variables: Option<Inheritance>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Inheritance {
    All(bool),
    Only(Vec<String>),
}

impl Inheritance {
    fn includes(&self, key: &str) -> bool {
        match self {
            Self::All(inherit) => *inherit,
            Self::Only(keys) => keys.iter().any(|entry| entry == key),
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum TriggerDefinition {
    Project(String),
    Mapping(TriggerMapping),
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct TriggerMapping {
    include: Option<Value>,
    project: Option<String>,
    branch: Option<String>,
    inputs: Option<Mapping>,
    strategy: Option<ChildStrategy>,
    #[serde(default)]
    forward: TriggerForward,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged)]
pub(super) enum BridgeTarget {
    Child(Vec<Value>),
    Project(ProjectTarget),
}

#[derive(Deserialize, Serialize)]
pub(super) struct ProjectTarget {
    pub project: String,
    pub branch: Option<String>,
    pub inputs: Option<Mapping>,
}

impl TriggerDefinition {
    fn target(self) -> Result<(BridgeTarget, Option<&'static str>, TriggerForward)> {
        let mapping = match self {
            Self::Project(project) => TriggerMapping {
                project: Some(project),
                ..Default::default()
            },
            Self::Mapping(mapping) => mapping,
        };
        let target = match (
            mapping.include,
            mapping.project,
            mapping.branch,
            mapping.inputs,
        ) {
            (Some(include), None, None, None) => {
                BridgeTarget::Child(super::composition::child_includes(include)?)
            }
            (None, Some(project), branch, inputs) => {
                ensure!(
                    !project.is_empty()
                        && project.len() <= 1024
                        && !project.chars().any(char::is_control),
                    "invalid downstream project path"
                );
                ensure!(
                    inputs
                        .as_ref()
                        .is_none_or(|values| values.keys().all(|key| key.as_str().is_some())),
                    "downstream inputs must have string names"
                );
                BridgeTarget::Project(ProjectTarget {
                    project,
                    branch,
                    inputs,
                })
            }
            _ => bail!("trigger must specify either a child include or a downstream project"),
        };
        Ok((
            target,
            mapping.strategy.as_ref().map(ChildStrategy::name),
            mapping.forward,
        ))
    }
}

#[derive(Clone, Copy, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct TriggerForward {
    pub yaml_variables: bool,
    pub pipeline_variables: bool,
}

impl Default for TriggerForward {
    fn default() -> Self {
        Self {
            yaml_variables: true,
            pipeline_variables: false,
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum ChildStrategy {
    Mirror,
    Depend,
}

impl ChildStrategy {
    fn name(&self) -> &'static str {
        match self {
            Self::Mirror => "mirror",
            Self::Depend => "depend",
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum GlobalVariable {
    Scalar(String),
    Detailed(VariableDefinition),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VariableDefinition {
    value: Option<String>,
    description: Option<String>,
    options: Option<Vec<String>>,
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ConfigVariable {
    pub(crate) key: String,
    pub(crate) value: String,
    pub(crate) description: Option<String>,
    pub(crate) value_options: Option<Vec<String>>,
}

pub(super) struct PipelineConfig {
    pub jobs: Vec<Job>,
    pub config_variables: Vec<ConfigVariable>,
    pub rejected: Option<Rejection>,
}

pub(super) struct RuleEnvironment<'a> {
    pub app: &'a crate::App,
    pub actor: &'a str,
    pub repo: &'a crate::repository::Repo,
    pub sha: &'a str,
    pub builtin: BTreeMap<String, String>,
    pub project: BTreeMap<String, String>,
    pub overrides: &'a BTreeMap<String, String>,
    pub files: rule_paths::Files,
}

impl RuleEnvironment<'_> {
    fn is_merge_request(&self) -> bool {
        self.builtin
            .get("CI_PIPELINE_SOURCE")
            .is_some_and(|source| source == "merge_request_event")
    }
}

fn rule_values<'a>(
    yaml: &'a BTreeMap<String, String>,
    context: Option<&'a RuleEnvironment<'_>>,
) -> BTreeMap<&'a str, &'a str> {
    let entries = |map: &'a BTreeMap<String, String>| {
        map.iter()
            .map(|(key, value)| (key.as_str(), value.as_str()))
    };
    let mut values: BTreeMap<_, _> = entries(yaml).collect();
    if let Some(context) = context {
        values.extend(entries(&context.builtin));
        values.extend(entries(&context.project));
        values.extend(entries(context.overrides));
    }
    values
}

#[derive(Clone, Copy)]
pub(super) enum Rejection {
    Workflow,
    Empty,
    NoRunnableJobs,
}

impl Rejection {
    pub fn message(self) -> &'static str {
        match self {
            Self::Workflow => {
                "The pipeline did not run. Review the workflow:rules configuration for the pipeline."
            }
            Self::Empty => {
                "The resulting pipeline would have been empty. Review the rules configuration for the relevant jobs."
            }
            Self::NoRunnableJobs => {
                "The resulting pipeline would have been empty. Review the rules configuration."
            }
        }
    }
}

pub(super) fn has_rules(root: &Mapping) -> bool {
    root.contains_key("workflow") || root.values().any(|job| job.get("rules").is_some())
}

pub(super) fn needs_context(root: &Mapping) -> bool {
    has_rules(root)
        || root.values().any(|job| {
            ["environment", "resource_group", "only", "except"]
                .iter()
                .any(|key| job.get(*key).is_some())
        })
}

pub(super) struct Job {
    pub bridge_target: Option<BridgeTarget>,
    pub bridge_strategy: Option<&'static str>,
    pub bridge_forward: TriggerForward,
    pub image: Option<super::image::Image>,
    pub services: Vec<super::image::Image>,
    pub retry: u8,
    pub manual: bool,
    pub delayed_seconds: Option<f64>,
    pub run_when: &'static str,
    pub allow_failure: bool,
    pub allow_failure_exit_codes: Option<Vec<i32>>,
    pub rule_error: Option<String>,
    pub resource_group: Option<String>,
    pub environment: Option<super::environment::Environment>,
    pub variables: BTreeMap<String, String>,
    pub job_inputs: super::job_inputs::Specifications,
    pub name: String,
    pub parallel: Option<super::parallel::Node>,
    pub stage: String,
    pub index: i32,
    pub before_len: usize,
    pub script: Vec<String>,
    pub after: Vec<String>,
    pub timeout_seconds: Option<i32>,
    pub tags: Vec<String>,
    pub cache: Vec<cache::Cache>,
    pub artifact_paths: Vec<String>,
    pub pages_publish: Option<String>,
    pub artifact_junit_paths: Vec<String>,
    pub artifact_dotenv_paths: Vec<String>,
    pub artifact_codequality_paths: Vec<String>,
    pub artifact_coverage_report: Option<CoverageReport>,
    pub artifact_annotations_paths: Vec<String>,
    pub artifact_when: &'static str,
    pub artifact_expire_in: Option<String>,
    pub artifact_access: i16,
    pub dependencies: Option<Vec<String>>,
    pub(super) configured_needs: Option<Vec<super::needs::Need>>,
    pub needs: Option<Vec<String>>,
    pub cross_pipeline_needs: Vec<super::needs::CrossPipeline>,
}

fn extract<T: serde::de::DeserializeOwned>(map: &mut Mapping, key: &str) -> Result<Option<T>> {
    map.remove(Value::String(key.into()))
        .map(yaml_serde::from_value)
        .transpose()
        .map_err(Into::into)
}

#[cfg(test)]
pub(super) async fn parse(bytes: &[u8]) -> Result<Vec<Job>> {
    Ok(
        parse_mapping(yaml_serde::from_slice(bytes).context("expected a YAML job mapping")?)
            .await?
            .jobs,
    )
}

#[cfg(test)]
pub(super) async fn parse_mapping(root: Mapping) -> Result<PipelineConfig> {
    compile(root, None, None, false, None).await
}

pub(super) async fn compile(
    mut root: Mapping,
    context: Option<&RuleEnvironment<'_>>,
    mut db: Option<&mut sqlx::PgConnection>,
    includes_filtered: bool,
    cache_ref: Option<(&crate::repository::Repo, &str)>,
) -> Result<PipelineConfig> {
    super::composition::expand_jobs(&mut root)?;
    let mut stages: Vec<String> = extract(&mut root, "stages")?
        .unwrap_or_else(|| vec!["build".into(), "test".into(), "deploy".into()]);
    stages.retain(|stage| !matches!(stage.as_str(), ".pre" | ".post"));
    ensure!(
        stages.len() <= 128
            && stages
                .iter()
                .all(|s| !s.is_empty() && s.len() <= 255 && !s.contains('\0'))
            && stages
                .iter()
                .collect::<std::collections::HashSet<_>>()
                .len()
                == stages.len(),
        "invalid stage list"
    );
    stages.insert(0, ".pre".into());
    stages.push(".post".into());
    let mut defaults: Defaults = extract(&mut root, "default")?.unwrap_or_default();
    ensure!(
        defaults.retry.unwrap_or_default() <= 2,
        "retry must be between 0 and 2"
    );
    let legacy_image = extract::<super::image::Config>(&mut root, "image")?;
    ensure!(
        legacy_image.is_none() || defaults.image.is_none(),
        "image cannot be defined both globally and under default"
    );
    let default_image = defaults
        .image
        .take()
        .or(legacy_image)
        .map(super::image::Config::resolve)
        .transpose()?;
    let legacy_services = extract::<Vec<super::image::Config>>(&mut root, "services")?;
    ensure!(
        legacy_services.is_none() || defaults.services.is_none(),
        "services cannot be defined both globally and under default"
    );
    let default_services = defaults
        .services
        .take()
        .or(legacy_services)
        .map(super::image::services)
        .transpose()?
        .unwrap_or_default();
    let legacy_cache = extract::<cache::Definition>(&mut root, "cache")?;
    ensure!(
        legacy_cache.is_none() || defaults.cache.is_none(),
        "cache cannot be defined both globally and under default"
    );
    let default_cache = defaults
        .cache
        .take()
        .or(legacy_cache)
        .map(cache::Definition::entries)
        .transpose()?
        .unwrap_or_default();
    let before = extract::<Commands>(&mut root, "before_script")?
        .or(defaults.before_script.take())
        .map(Commands::lines)
        .transpose()?
        .unwrap_or_default();
    let after = extract::<Commands>(&mut root, "after_script")?
        .or(defaults.after_script.take())
        .map(Commands::lines)
        .transpose()?
        .unwrap_or_default();
    let definitions =
        extract::<indexmap::IndexMap<String, GlobalVariable>>(&mut root, "variables")?
            .unwrap_or_default();
    ensure!(definitions.len() <= 256, "too many global CI variables");
    let mut global_variables = BTreeMap::new();
    let mut config_variables = Vec::with_capacity(definitions.len());
    for (key, variable) in definitions {
        let (value, description, value_options) = match variable {
            GlobalVariable::Scalar(value) => (value, None, None),
            GlobalVariable::Detailed(definition) => {
                let value = definition.value.unwrap_or_default();
                if let Some(options) = &definition.options {
                    ensure!(
                        options.len() <= 256
                            && options
                                .iter()
                                .all(|s| s.len() <= 10_000 && !s.contains('\0'))
                            && (options.is_empty() || options.contains(&value)),
                        "invalid options for CI variable {key}"
                    );
                }
                (value, definition.description, definition.options)
            }
        };
        global_variables.insert(key.clone(), value.clone());
        config_variables.push(ConfigVariable {
            key,
            value,
            description,
            value_options,
        });
    }
    let mut rejected = None;
    let evaluation = context.map(|ctx| rules::Evaluation {
        app: ctx.app,
        actor: ctx.actor,
        repo: ctx.repo,
        sha: ctx.sha,
        files: &ctx.files,
    });
    let mut caches = rules::Caches::default();
    let workflow = extract::<rules::Workflow>(&mut root, "workflow")?;
    if let Some(workflow) = &workflow {
        for rule in &workflow.rules {
            rule.delay("workflow:rules:rule", true)?;
        }
        let available = rule_values(&global_variables, context);
        let rule = match rules::selected(
            &workflow.rules,
            &available,
            evaluation,
            &mut caches,
            db.as_deref_mut(),
            true,
        )
        .await
        {
            Ok(rule) => rule,
            Err(error) if error.is::<rule_paths::RuleError>() => None,
            Err(error) => return Err(error),
        };
        if context.is_some() {
            if let Some(rule) = rule.filter(|rule| rule.when != Some(rules::When::Never)) {
                global_variables.extend(rule.variables.clone());
            } else {
                rejected = Some(Rejection::Workflow);
            }
        }
    }
    ensure!(root.len() <= 256, "too many CI jobs");
    super::environment::validate_stop_jobs(&root)?;
    let (root, mut parallel_nodes) = super::parallel::expand(root, 256)?;
    ensure!(
        !root.is_empty() || includes_filtered,
        "jobs config should contain at least one visible job"
    );
    let mut jobs = Vec::new();
    let mut cache_keys = cache::Resolver::new(cache_ref);
    let mut declared_stages = BTreeMap::new();
    let mut artifact_dependencies = Vec::new();
    for (key, value) in root {
        let name = key.as_str().context("job name must be a string")?;
        ensure!(
            !name.starts_with('.')
                && !name.is_empty()
                && name.chars().count() <= 255
                && !name.contains('\0'),
            "unsupported job name"
        );
        if matches!(name, "include" | "workflow" | "spec" | "types") {
            bail!("unsupported CI configuration key {name}");
        }
        let mut job: JobConfig = yaml_serde::from_value(value)
            .with_context(|| format!("invalid or unsupported configuration for job {name}"))?;
        let job_delay = delayed::job_delay(
            name,
            job.when == When::Delayed,
            job.start_in.as_ref(),
            job.rules.is_some(),
            job.trigger.is_some(),
        )?;
        let rule_prefix = format!("jobs:{name}:rules:rule");
        if let Some(list) = &job.rules {
            for rule in list {
                rule.delay(&rule_prefix, false)?;
            }
        }
        ensure!(
            job.rules.is_none() || (job.only.is_none() && job.except.is_none()),
            "rules cannot be used with only or except in job {name}"
        );
        let (bridge_target, bridge_strategy, bridge_forward) = match job.trigger {
            Some(trigger) => {
                let (target, strategy, forward) = trigger.target()?;
                (Some(target), strategy, forward)
            }
            None => (None, None, TriggerForward::default()),
        };
        ensure!(
            job.script.is_some() != bridge_target.is_some(),
            "job {name} needs either a script or a trigger"
        );
        if bridge_target.is_some() {
            ensure!(
                job.image.is_none()
                    && job.services.is_none()
                    && job.retry.is_none()
                    && job.before_script.is_none()
                    && job.after_script.is_none()
                    && job.cache.is_none()
                    && job.artifacts.is_none()
                    && job.dependencies.is_none()
                    && job.environment.is_none()
                    && job.timeout.is_none()
                    && job.inputs.is_none()
                    && job.tags.is_none(),
                "unsupported runner configuration for trigger job {name}"
            );
        }
        let stage = job.stage.unwrap_or_else(|| "test".into());
        let inherits = |key| {
            job.inherit
                .as_ref()
                .and_then(|inherit| inherit.default.as_ref())
                .is_none_or(|inherit| inherit.includes(key))
        };
        let timeout_seconds = job
            .timeout
            .as_deref()
            .map(|duration| {
                // GitLab checks against Project::MAX_BUILD_TIMEOUT (1.month).
                super::artifact_expiry::seconds(duration)
                    .context("invalid job timeout")?
                    .filter(|seconds| (1.0..f64::from(super::MAX_JOB_TIMEOUT)).contains(seconds))
                    .map(|seconds| seconds as i32)
                    .context("job timeout must be positive and less than one month")
            })
            .transpose()?;
        let index = stages
            .iter()
            .position(|s| s == &stage)
            .with_context(|| format!("unknown stage {stage}"))?;
        declared_stages.insert(name.to_owned(), index);
        if let Some(BridgeTarget::Child(includes)) = &bridge_target {
            artifact_dependencies.extend(
                includes
                    .iter()
                    .filter_map(|include| include.get("job").and_then(Value::as_str))
                    .map(|producer| (name.to_owned(), producer.to_owned(), index)),
            );
        }
        let mut script = if bridge_target.is_some() {
            Vec::new()
        } else {
            job.before_script
                .map(Commands::lines)
                .transpose()?
                .or_else(|| inherits("before_script").then(|| before.clone()))
                .unwrap_or_default()
        };
        let before_len = script.len();
        if let Some(script_body) = job.script {
            let main = script_body.lines()?;
            ensure!(!main.is_empty(), "job {name} needs a script");
            script.extend(main);
        }
        let after = job
            .after_script
            .map(Commands::lines)
            .transpose()?
            .or_else(|| inherits("after_script").then(|| after.clone()))
            .unwrap_or_default();
        let tags = job
            .tags
            .or_else(|| defaults.tags.clone().filter(|_| inherits("tags")))
            .unwrap_or_default();
        let cache = job
            .cache
            .map(cache::Definition::entries)
            .transpose()?
            .or_else(|| {
                (bridge_target.is_none() && inherits("cache")).then(|| default_cache.clone())
            })
            .unwrap_or_default();
        ensure!(
            tags.len() <= 50
                && tags
                    .iter()
                    .all(|t| !t.trim().is_empty() && t.len() <= 255 && !t.contains('\0')),
            "invalid runner tags"
        );
        let artifacts = job.artifacts.unwrap_or_default();
        let artifact_access = artifacts.access()? as i16;
        let artifact_when = artifacts.when.name();
        let artifact_expire_in = artifacts.expire_in;
        let mut paths = artifacts.paths;
        let reports = artifacts.reports.unwrap_or_default();
        let junit_paths = reports
            .junit
            .map(ReportPaths::into_paths)
            .unwrap_or_default();
        let dotenv_paths = reports
            .dotenv
            .map(ReportPaths::into_paths)
            .unwrap_or_default();
        let codequality_paths = reports
            .codequality
            .map(ReportPaths::into_paths)
            .unwrap_or_default();
        let annotations_paths = reports
            .annotations
            .map(ReportPaths::into_paths)
            .unwrap_or_default();
        if let Some(duration) = &artifact_expire_in {
            super::artifact_expiry::seconds(duration)?;
        }
        ensure!(
            paths.len()
                + junit_paths.len()
                + codequality_paths.len()
                + annotations_paths.len()
                + usize::from(reports.coverage_report.is_some())
                <= 128
                && dotenv_paths.len() <= 128
                && paths
                    .iter()
                    .chain(&junit_paths)
                    .chain(&dotenv_paths)
                    .chain(&codequality_paths)
                    .chain(reports.coverage_report.iter().map(|report| &report.path))
                    .chain(&annotations_paths)
                    .all(|path| valid_workspace_path(path)),
            "invalid artifact paths"
        );
        let mut variables = global_variables.clone();
        if let Some(inherit) = job
            .inherit
            .as_ref()
            .and_then(|inherit| inherit.variables.as_ref())
        {
            variables.retain(|key, _| inherit.includes(key));
        }
        variables.extend(job.variables.unwrap_or_default());
        let mut rule = None;
        let mut rule_error = None;
        if let Some(list) = &job.rules {
            let available = rule_values(&variables, context);
            match rules::selected(
                list,
                &available,
                evaluation.filter(|_| rejected.is_none()),
                &mut caches,
                db.as_deref_mut(),
                false,
            )
            .await
            {
                Ok(matched) => rule = matched,
                Err(error) if error.is::<rule_paths::RuleError>() => {
                    rule_error = Some(error.to_string());
                }
                Err(error) if error.is::<rule_paths::RegexpSyntax>() => {
                    return Err(rule_paths::JobRegexpSyntax {
                        job: name.to_owned(),
                        syntax: error.downcast::<rule_paths::RegexpSyntax>()?,
                    }
                    .into());
                }
                Err(error) => return Err(error),
            }
        }
        let included = context.is_none_or(|context| {
            if job.rules.is_some() {
                rule.is_some_and(|rule| rule.when != Some(rules::When::Never))
            } else {
                job.only.as_ref().map_or_else(
                    || workflow.is_some() || !context.is_merge_request(),
                    |refs| refs.iter().any(|item| item.matches(context)),
                ) && !job
                    .except
                    .as_ref()
                    .is_some_and(|refs| refs.iter().any(|item| item.matches(context)))
            }
        });
        let rule = if context.is_some() { rule } else { None };
        if let Some(rule) = rule {
            variables.extend(rule.variables.clone());
        }
        ensure!(
            variables.len() <= 256
                && variables.iter().all(|(k, v)| super::valid_variable_key(k)
                    && v.len() <= 10_000
                    && !v.contains('\0')),
            "invalid job variables"
        );
        let scheduled = rule.and_then(|rule| rule.when);
        let manual = match scheduled {
            Some(rules::When::Manual) => true,
            Some(_) => false,
            None => job.when == When::Manual,
        };
        let run_when = match (scheduled, job.when) {
            (Some(rules::When::Always), _) | (None, When::Always) => "always",
            (Some(rules::When::OnFailure), _) | (None, When::OnFailure) => "on_failure",
            _ => "on_success",
        };
        let delayed_seconds = if bridge_target.is_some() || rule_error.is_some() {
            None
        } else if let Some(rule) = rule.filter(|rule| rule.when.is_some()) {
            rule.delay(&rule_prefix, false)?
        } else {
            job_delay
        };
        let (configured_allow_failure, allow_failure_exit_codes) = match job.allow_failure {
            Some(AllowFailure::Boolean(allowed)) => (Some(allowed), None),
            Some(AllowFailure::Conditional(criteria)) => (
                Some(false),
                criteria
                    .exit_codes
                    .map(|codes| match codes {
                        ExitCodes::One(code) => vec![code],
                        ExitCodes::Many(codes) => codes,
                    })
                    .filter(|codes| !codes.is_empty()),
            ),
            None => (None, None),
        };
        let allow_failure = rule_error.is_some()
            || rule
                .and_then(|rule| rule.allow_failure)
                .or(configured_allow_failure)
                .unwrap_or(manual && scheduled != Some(rules::When::Manual));
        let image = job
            .image
            .map(super::image::Config::resolve)
            .transpose()?
            .or_else(|| default_image.clone().filter(|_| inherits("image")));
        let retry = job
            .retry
            .or_else(|| {
                defaults
                    .retry
                    .filter(|_| bridge_target.is_none() && inherits("retry"))
            })
            .unwrap_or_default();
        ensure!(retry <= 2, "job {name} retry must be between 0 and 2");
        let services = match job.services {
            Some(config) => super::image::services(config)?,
            None if bridge_target.is_none() && inherits("services") => default_services.clone(),
            None => Vec::new(),
        };
        let environment = if job.environment.is_some() || job.resource_group.is_some() {
            let available = context
                .filter(|_| included && rejected.is_none())
                .map(|context| {
                    let mut available = variables.clone();
                    // Environment names are persisted and can be shown by CI Lint.
                    // Project secrets are available to rules, not interpolated here.
                    available.extend(context.builtin.clone());
                    available.extend(context.overrides.clone());
                    available
                });
            let environment = job
                .environment
                .map(|definition| definition.resolve(available.as_ref()))
                .transpose()?;
            if let Some(key) = &mut job.resource_group {
                super::environment::resolve_name(key, available.as_ref())
                    .context("invalid resource group")?;
            }
            environment
        } else {
            None
        };
        let publish = match job.pages {
            Some(Pages::Flag(false)) => None,
            Some(Pages::Options(options)) => {
                ensure!(
                    job.publish.is_none() || options.publish.is_none(),
                    "choose either publish or pages.publish"
                );
                Some(options.publish.or(job.publish))
            }
            Some(Pages::Flag(true)) => Some(job.publish),
            None => (name == "pages").then_some(job.publish),
        };
        let pages_publish = if let Some(publish) = publish {
            ensure!(bridge_target.is_none(), "pages requires a Runner job");
            let explicit = publish.is_some();
            let mut root = publish.unwrap_or_else(|| "public".to_owned());
            if root.contains('$') {
                let mut available = variables.clone();
                if let Some(ctx) = context {
                    available.extend(ctx.builtin.clone());
                    available.extend(ctx.overrides.clone());
                }
                root = super::expand_variables(&root, &available, false);
            }
            let root = root.trim_end_matches('/').trim_start_matches("./");
            ensure!(
                valid_workspace_path(root)
                    && !root.contains(['*', '?', '[', '\\'])
                    && !root.split('/').any(|p| p.is_empty() || p == "."),
                "invalid Pages publish directory"
            );
            if !paths.iter().any(|path| path.trim_end_matches('/') == root) {
                ensure!(paths.len() < 128, "too many artifact paths");
                paths.push(root.into());
            }
            Some(if explicit {
                root.to_owned()
            } else {
                String::new()
            })
        } else {
            None
        };
        let job_inputs = super::job_inputs::definitions(job.inputs.unwrap_or_default())
            .with_context(|| format!("invalid job inputs for {name}"))?;
        if !included && rule_error.is_none() {
            continue;
        }
        jobs.push(Job {
            bridge_target,
            bridge_strategy,
            bridge_forward,
            image,
            services,
            retry,
            manual: rule_error.is_none() && manual,
            delayed_seconds,
            run_when,
            allow_failure,
            allow_failure_exit_codes: allow_failure_exit_codes.filter(|_| !allow_failure),
            resource_group: job.resource_group,
            environment: environment.filter(|_| rule_error.is_none()),
            rule_error,
            variables,
            job_inputs,
            name: name.into(),
            parallel: parallel_nodes.remove(name),
            stage,
            index: index as i32,
            before_len,
            script,
            after,
            timeout_seconds,
            tags,
            cache: cache_keys.resolve(cache).await?,
            artifact_paths: paths,
            pages_publish,
            artifact_junit_paths: junit_paths,
            artifact_dotenv_paths: dotenv_paths,
            artifact_codequality_paths: codequality_paths,
            artifact_coverage_report: reports.coverage_report,
            artifact_annotations_paths: annotations_paths,
            artifact_when,
            artifact_expire_in,
            artifact_access,
            dependencies: job.dependencies,
            configured_needs: job.needs,
            needs: None,
            cross_pipeline_needs: Vec::new(),
        });
    }
    for (bridge, producer, stage) in artifact_dependencies {
        let producer_stage = declared_stages
            .get(&producer)
            .with_context(|| format!("{bridge} job: undefined dependency: {producer}"))?;
        ensure!(
            *producer_stage <= stage,
            "{bridge} job: dependency {producer} is not defined in current or prior stages"
        );
    }
    if rejected.is_none() && jobs.is_empty() {
        rejected = Some(Rejection::Empty);
    }
    if rejected.is_some() {
        return Ok(PipelineConfig {
            jobs: Vec::new(),
            config_variables,
            rejected,
        });
    }
    let runnable_stages: BTreeSet<_> = jobs
        .iter()
        .filter(|job| job.rule_error.is_none())
        .map(|job| job.index)
        .collect();
    if runnable_stages
        .iter()
        .all(|index| matches!(stages[*index as usize].as_str(), ".pre" | ".post"))
    {
        return Ok(PipelineConfig {
            jobs,
            config_variables,
            rejected: Some(Rejection::NoRunnableJobs),
        });
    }
    // CE preserves a failed job for an otherwise empty stage. With a valid
    // sibling in the same stage, it reports the rule error on the pipeline.
    let rule_errors: Vec<_> = jobs
        .iter()
        .filter(|job| runnable_stages.contains(&job.index))
        .filter_map(|job| {
            job.rule_error
                .as_ref()
                .map(|error| format!("Failed to parse rule for {}: {error}", job.name))
        })
        .collect();
    ensure!(rule_errors.is_empty(), "{}", rule_errors.join("\n"));
    super::needs::resolve(&mut jobs)?;
    for job in &jobs {
        if job.needs.is_some() || job.rule_error.is_some() {
            continue;
        }
        if let Some(names) = &job.dependencies {
            ensure!(
                names.len() <= 256
                    && names.iter().all(|name| jobs
                        .iter()
                        .any(|upstream| upstream.name == *name && upstream.index < job.index)),
                "dependencies must refer to earlier stages"
            );
        }
    }
    Ok(PipelineConfig {
        jobs,
        config_variables,
        rejected,
    })
}

#[cfg(test)]
mod tests {
    use super::{parse, parse_mapping};
    use std::collections::BTreeMap;

    #[tokio::test]
    async fn child_bridge_does_not_inherit_runner_commands() {
        let jobs = parse(
            b"default: {before_script: echo setup}\nbridge: {trigger: {include: /ci/child.yml}}\n",
        )
        .await
        .unwrap();
        let bridge = &jobs[0];
        assert!(
            matches!(&bridge.bridge_target, Some(super::BridgeTarget::Child(includes))
                         if includes == &[yaml_serde::Value::String("ci/child.yml".into())])
        );
        assert!(bridge.script.is_empty());
        assert_eq!(bridge.before_len, 0);
        assert!(
            parse(b"bridge: {script: echo setup, trigger: {include: ci/child.yml}}")
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn validates_and_resolves_same_pipeline_job_graphs() {
        let jobs=parse(b"a: {script: echo a}\nb: {script: echo b, needs: [{job: a, artifacts: false}, {job: absent, optional: true}]}\n").await.unwrap();
        let b = jobs.iter().find(|job| job.name == "b").unwrap();
        assert_eq!(b.needs.as_deref().unwrap(), ["a"]);
        assert!(b.dependencies.as_ref().unwrap().is_empty());
        let jobs =
            parse(b"a: {script: echo a}\nb: {script: echo b, needs: {job: a, artifacts: false}}")
                .await
                .unwrap();
        assert_eq!(jobs[1].needs.as_deref().unwrap(), ["a"]);
        assert!(jobs[1].dependencies.as_ref().unwrap().is_empty());
        for source in [
            "a: {script: echo a, needs: [a]}",
            "a: {script: echo a, needs: [b]}\nb: {script: echo b, needs: [a]}",
            "a: {script: echo a, needs: [absent]}",
            "a: {script: echo a}\nb: {script: echo b, needs: [a, a]}",
            "a: {stage: build, script: echo a, needs: [b]}\nb: {stage: test, script: echo b}",
            "a: {script: echo a}\nb: {script: echo b, needs: [], dependencies: [a]}",
            "a: {script: echo a, needs: [{job: upstream, project: other}]}",
            "a: {script: echo a, needs: a}",
        ] {
            assert!(parse(source.as_bytes()).await.is_err(), "{source}");
        }
    }

    #[tokio::test]
    async fn merges_default_commands_and_tags_with_job_overrides() {
        let jobs = parse(
            br#"
stages: [lint, publish]
default:
  before_script: echo setup
  after_script: [echo done]
  tags: [linux]
lint:
  stage: lint
  script: [echo one, echo two]
publish:
  stage: publish
  script: echo publish
  before_script: []
  after_script: echo finish
  tags: []
"#,
        )
        .await
        .unwrap();
        let lint = jobs.iter().find(|j| j.name == "lint").unwrap();
        let publish = jobs.iter().find(|j| j.name == "publish").unwrap();
        assert_eq!(lint.index + 1, publish.index);
        assert_eq!(lint.script, ["echo setup", "echo one", "echo two"]);
        assert_eq!(lint.after, ["echo done"]);
        assert_eq!(lint.tags, ["linux"]);
        assert_eq!(publish.script, ["echo publish"]);
        assert_eq!(publish.after, ["echo finish"]);
        assert!(publish.tags.is_empty());
    }

    #[tokio::test]
    async fn runner_caches_use_whole_defaults_and_separated_fallback_keys() {
        let jobs = parse(
            br#"
default:
  tags: [linux]
  cache: {paths: [build/], fallback_keys: [earlier]}
inherited: {script: echo inherited}
disabled: {script: echo disabled, cache: []}
excluded: {script: echo excluded, inherit: {default: [tags]}}
opt_out: {script: echo opt out, inherit: {default: false}}
override:
  script: echo override
  cache:
    - {key: '$CI_JOB_NAME', policy: '$CACHE_POLICY', untracked: true}
    - {key: local, paths: [target/], policy: pull, when: always, unprotect: true, fallback_keys: [base]}
"#,
        )
        .await
        .unwrap();
        let by_name = |name| jobs.iter().find(|job| job.name == name).unwrap();
        let inherited = &by_name("inherited").cache[0];
        assert_eq!(
            inherited.for_runner(None, Some(false)),
            serde_json::json!({
                "key":"default-non_protected","paths":["build/"],"policy":"pull-push",
                "when":"on_success","untracked":null,"fallback_keys":["earlier-non_protected"]
            })
        );
        assert_eq!(
            inherited.for_runner(None, Some(true))["key"],
            "default-protected"
        );
        assert!(by_name("disabled").cache.is_empty());
        assert!(by_name("excluded").cache.is_empty());
        assert_eq!(by_name("excluded").tags, ["linux"]);
        assert!(by_name("opt_out").tags.is_empty());
        let overrides = &by_name("override").cache;
        assert_eq!(
            overrides[0].for_runner(None, Some(true)),
            serde_json::json!({
                "key":"$CI_JOB_NAME-protected","paths":null,"policy":"$CACHE_POLICY",
                "when":"on_success","untracked":true,"fallback_keys":[]
            })
        );
        assert_eq!(
            overrides[1].for_runner(None, Some(true)),
            serde_json::json!({
                "key":"local-non_protected","paths":["target/"],"policy":"pull",
                "when":"always","untracked":null,"fallback_keys":["base-non_protected"]
            })
        );
        let legacy = parse(b"cache: {key: old, paths: [target/]}\none: {script: echo ok}")
            .await
            .unwrap();
        assert_eq!(
            legacy[0].cache[0].for_runner(None, Some(true))["key"],
            "old-protected"
        );
        for invalid in [
            "cache: {}\ndefault: {cache: {}}\none: {script: echo}",
            "one: {script: echo, cache: [{}, {}, {}, {}, {}]}",
            "one: {script: echo, cache: [not-a-map]}",
            "one: {script: echo, cache: {key: 'relative%2Fname'}}",
            "one: {script: echo, cache: {policy: anything}}",
            "one: {script: echo, cache: {when: manual}}",
            "one: {script: echo, cache: {fallback_keys: [a, b, c, d, e, f]}}",
            "one: {script: echo, cache: {key: {prefix: ignored}}}",
            "one: {script: echo, cache: {key: {files: [a], files_commits: [b]}}}",
            "one: {script: echo, cache: {key: {files: [a, b, c]}}}",
        ] {
            assert!(parse(invalid.as_bytes()).await.is_err(), "{invalid}");
        }
    }

    #[tokio::test]
    async fn resolves_service_images_and_honors_an_empty_override() {
        let jobs = parse(
            br#"
default:
  services: ["redis:7", {name: "postgres:16", pull_policy: always}]
first: {script: echo first}
second: {services: [], script: echo second}
"#,
        )
        .await
        .expect("service images");
        let first = jobs.iter().find(|job| job.name == "first").expect("first");
        let second = jobs
            .iter()
            .find(|job| job.name == "second")
            .expect("second");
        assert_eq!(
            serde_json::to_value(&first.services).expect("runner services"),
            serde_json::json!([{"name":"redis:7"},{"name":"postgres:16","pull_policy":["always"]}])
        );
        assert!(second.services.is_empty());
    }

    #[tokio::test]
    async fn resolves_runner_images_without_merging_job_overrides() {
        let jobs = parse(
            br#"
default:
  image: {name: curlimages/curl:latest, pull_policy: [always, if-not-present], entrypoint: [""]}
first: {script: echo first}
second: {image: "alpine:latest", script: echo second}
"#,
        )
        .await
        .unwrap();
        let first = jobs.iter().find(|job| job.name == "first").unwrap();
        let second = jobs.iter().find(|job| job.name == "second").unwrap();
        assert_eq!(
            serde_json::to_value(&first.image).unwrap(),
            serde_json::json!({"name":"curlimages/curl:latest","entrypoint":[""],"pull_policy":["always","if-not-present"]})
        );
        assert_eq!(
            serde_json::to_value(&second.image).unwrap(),
            serde_json::json!({"name":"alpine:latest"})
        );
        assert!(
            parse(b"image: a\ndefault: {image: b}\none: {script: echo one}")
                .await
                .is_err()
        );
        assert!(
            parse(b"one: {image: {name: a, pull_policy: sometimes}, script: echo one}")
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn sets_manual_and_failure_defaults_independently() {
        let jobs = parse(b"optional: {when: manual, script: echo x}\ngate: {when: manual, allow_failure: false, script: echo x}\nwarn: {allow_failure: true, script: echo x}").await.unwrap();
        let flags: BTreeMap<_, _> = jobs
            .iter()
            .map(|j| (j.name.as_str(), (j.manual, j.allow_failure)))
            .collect();
        assert_eq!(flags["optional"], (true, true));
        assert_eq!(flags["gate"], (true, false));
        assert_eq!(flags["warn"], (false, true));
    }

    #[tokio::test]
    async fn applies_exit_code_allow_failure_only_after_execution() {
        let jobs = parse(
            br#"
single: {script: echo, when: manual, allow_failure: {exit_codes: 3}}
several: {script: echo, allow_failure: {exit_codes: [3, 5]}}
empty: {script: echo, allow_failure: {exit_codes: []}}
unconditional: {script: echo, allow_failure: true}
"#,
        )
        .await
        .unwrap();
        let allowed: BTreeMap<_, _> = jobs
            .iter()
            .map(|job| {
                (
                    job.name.as_str(),
                    (job.allow_failure, job.allow_failure_exit_codes.as_deref()),
                )
            })
            .collect();
        assert_eq!(allowed["single"], (false, Some([3].as_slice())));
        assert_eq!(allowed["several"], (false, Some([3, 5].as_slice())));
        assert_eq!(allowed["empty"], (false, None));
        assert_eq!(allowed["unconditional"], (true, None));
        assert!(
            parse(b"test: {script: echo, allow_failure: {exit_codes: [yes]}}")
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn normalizes_edge_stages_and_job_conditions() {
        let jobs = parse(
            br#"
stages: [.post, build, .pre]
early: {stage: .pre, script: echo}
ordinary: {stage: build, script: echo, when: on_failure}
cleanup: {stage: .post, script: echo, when: always}
"#,
        )
        .await
        .unwrap();
        let stages: BTreeMap<_, _> = jobs
            .iter()
            .map(|job| (job.name.as_str(), (job.index, job.run_when)))
            .collect();
        assert_eq!(stages["early"], (0, "on_success"));
        assert_eq!(stages["ordinary"], (1, "on_failure"));
        assert_eq!(stages["cleanup"], (2, "always"));

        let config = parse_mapping(
            yaml_serde::from_str(
                "early: {stage: .pre, script: echo}\ncleanup: {stage: .post, script: echo}\n",
            )
            .unwrap(),
        )
        .await
        .unwrap();
        assert!(matches!(
            config.rejected,
            Some(super::Rejection::NoRunnableJobs)
        ));
    }

    #[tokio::test]
    async fn prefill_uses_documented_global_variables_while_jobs_keep_all_defaults() {
        let config = parse_mapping(
            yaml_serde::from_str(
                "variables:\n  SELECT: {value: first, description: Choose, options: [first, next]}\n  EMPTY: {description: Optional}\n  OTHER: hidden\ncheck: {script: echo}\n",
            )
            .unwrap(),
        ).await
        .unwrap();
        assert_eq!(config.jobs[0].variables["SELECT"], "first");
        assert_eq!(config.jobs[0].variables["EMPTY"], "");
        assert_eq!(config.jobs[0].variables["OTHER"], "hidden");
        assert_eq!(config.config_variables.len(), 3);
        let select = &config.config_variables[0];
        assert_eq!(select.key, "SELECT");
        assert_eq!(select.description.as_deref(), Some("Choose"));
        assert_eq!(select.value_options.as_deref().unwrap(), ["first", "next"]);
        assert_eq!(config.config_variables[2].key, "OTHER");
        assert_eq!(config.config_variables[2].description, None);
        assert!(
            parse(
                b"variables: {SELECT: {value: invalid, options: [first]}}\ncheck: {script: echo}"
            )
            .await
            .is_err()
        );
    }

    #[tokio::test]
    async fn rejects_configs_that_cannot_be_scheduled_faithfully() {
        for config in [
            "stages: []\ntest: {script: echo}",
            "stages: [build, build]\nbuild: {stage: build, script: echo}",
            "default: {tags: [linux]}",
            "test: {script: []}",
            "test: {script: echo, stage: absent}",
            "test: {script: echo, rules: [{when: delayed}]}",
            "include: [other.yml]\ntest: {script: echo}",
        ] {
            assert!(parse(config.as_bytes()).await.is_err(), "{config}");
        }
    }
}
