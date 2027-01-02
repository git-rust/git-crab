mod resolver;

use super::{PipelineSource, Revision, inputs};
use crate::{
    App,
    repository::Repo,
    v4::ci_catalog::{ComponentRelease, component_release},
};
use anyhow::{Context, Result, ensure};
use regex::Regex;
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    io::{Cursor, Read},
    sync::{Arc, LazyLock},
};
use tokio::time::Instant;
use yaml_serde::{Mapping, Value};

pub(super) const ROOT: &str = ".gitlab-ci.yml";
const GENERATED_CHILD_PATH: &str = "/.forge-child.yml";
pub(super) const FILE_LIMIT: usize = 256 * 1024;
const TOTAL_LIMIT: usize = 2 * 1024 * 1024;
const MAX_INCLUDES: usize = 150;
const MAX_CONFIG_ARCHIVE: i32 = 5 * 1024 * 1024;

#[derive(Debug)]
pub(super) struct ReadError(pub(super) &'static str);
impl std::fmt::Display for ReadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for ReadError {}

pub(super) async fn read(repo: &Repo, args: &[&str], limit: usize) -> Result<Vec<u8>> {
    repo.read(args, limit as u64).await.map_err(|e| {
        if e.0 == axum::http::StatusCode::PAYLOAD_TOO_LARGE {
            anyhow::anyhow!("CI configuration exceeds the repository read limit")
        } else {
            ReadError(e.1).into()
        }
    })
}

pub(super) async fn root_exists(repo: &Repo, sha: &str) -> Result<bool> {
    let entry = read(
        repo,
        &["--literal-pathspecs", "ls-tree", "-z", sha, "--", ROOT],
        8192,
    )
    .await?;
    Ok(regular(&entry))
}

pub(super) async fn document(
    repo: &Repo,
    sha: &str,
    path: &str,
    total: &mut usize,
) -> Result<Option<Vec<u8>>> {
    let entry = read(
        repo,
        &["--literal-pathspecs", "ls-tree", "-z", sha, "--", path],
        8192,
    )
    .await?;
    if entry.is_empty() {
        return Ok(None);
    }
    ensure!(
        regular(&entry),
        "CI configuration {path} must be a regular file"
    );
    let object = format!("{sha}:{path}");
    let raw = read(repo, &["cat-file", "-s", &object], 64).await?;
    let size: usize = std::str::from_utf8(&raw)?.trim().parse()?;
    ensure!(
        size <= FILE_LIMIT,
        "CI configuration {path} exceeds 256 KiB"
    );
    *total += size;
    ensure!(
        *total <= TOTAL_LIMIT,
        "combined CI configuration exceeds 2 MiB"
    );
    Ok(Some(
        read(repo, &["cat-file", "blob", &object], FILE_LIMIT).await?,
    ))
}

fn regular(entry: &[u8]) -> bool {
    entry.starts_with(b"100644 blob ") || entry.starts_with(b"100755 blob ")
}

enum Include {
    Local(String),
    Remote(super::remote::Source),
    Template(String),
    Component(String),
    Artifact {
        path: String,
        job: String,
    },
    Project {
        project: String,
        reference: Option<String>,
        files: Vec<String>,
    },
}

#[derive(Debug)]
struct EmptyProjectRef(String);

impl std::fmt::Display for EmptyProjectRef {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("invalid project include ref")
    }
}

impl std::error::Error for EmptyProjectRef {}

struct Declaration {
    source: Include,
    inputs: Option<Arc<Mapping>>,
}

pub(super) fn include_path(raw: &str) -> Result<String> {
    let path = raw.trim_start_matches('/');
    ensure!(
        !raw.contains("://")
            && path.len() <= 1024
            && !path.chars().any(char::is_control)
            && !path.split('/').any(|s| matches!(s, "" | "." | "..")),
        "invalid CI include path"
    );
    Ok(path.to_owned())
}

fn include_entries(value: Value) -> Result<Vec<Value>> {
    let entries = match value {
        Value::Sequence(entries) => entries,
        value => vec![value],
    };
    ensure!(entries.len() <= MAX_INCLUDES, "too many CI includes");
    Ok(entries)
}

fn patterns(value: Value) -> Result<Vec<Declaration>> {
    include_entries(value)?
        .into_iter()
        .map(|mut value| {
            let inputs = match value
                .as_mapping_mut()
                .and_then(|entry| entry.remove("inputs"))
            {
                None | Some(Value::Null) => None,
                Some(Value::Mapping(inputs)) => Some(Arc::new(inputs)),
                Some(_) => anyhow::bail!("Given inputs must be a hash"),
            };
            Ok(Declaration {
                source: include_source(value)?,
                inputs,
            })
        })
        .collect()
}

fn include_source(mut value: Value) -> Result<Include> {
    let cache = if let Some(map) = value.as_mapping_mut() {
        let remote = map
            .get("remote")
            .and_then(Value::as_str)
            .is_some_and(|url| !url.trim().is_empty());
        super::remote::cache_ttl(map.remove("cache"), remote)?
    } else {
        None
    };
    match value {
        Value::String(raw) if raw.contains("://") => Ok(Include::Remote(
            super::remote::Source::parse(&raw, None, None)?,
        )),
        Value::String(raw) => Ok(Include::Local(include_path(&raw)?)),
        Value::Mapping(mut map) if map.contains_key("remote") => {
            let raw = map
                .remove("remote")
                .and_then(|url| url.as_str().map(str::to_owned))
                .context("remote include requires a URL")?;
            let integrity = map
                .remove("integrity")
                .map(|value| {
                    value
                        .as_str()
                        .map(str::to_owned)
                        .context("remote include integrity must be a string")
                })
                .transpose()?;
            ensure!(map.is_empty(), "unsupported remote include option");
            Ok(Include::Remote(super::remote::Source::parse(
                &raw,
                integrity.as_deref(),
                cache,
            )?))
        }
        Value::Mapping(mut map) if map.contains_key("project") => {
            let project = map
                .remove("project")
                .and_then(|value| value.as_str().map(str::to_owned))
                .context("project include requires a project path")?;
            ensure!(
                project.contains('/')
                    && !project.starts_with('/')
                    && project.len() <= 1024
                    && !project
                        .split('/')
                        .any(|part| matches!(part, "" | "." | ".."))
                    && !project.chars().any(char::is_control),
                "invalid project include path"
            );
            let reference = map
                .remove("ref")
                // GitLab's project include defaults a nil or false ref to HEAD.
                .filter(|value| !matches!(value, Value::Null | Value::Bool(false)))
                .map(|value| {
                    let reference = value.as_str().context("invalid project include ref")?;
                    if reference.is_empty() {
                        return Err(EmptyProjectRef(project.clone()).into());
                    }
                    ensure!(
                        reference.len() <= 1024 && !reference.chars().any(char::is_control),
                        "invalid project include ref"
                    );
                    Ok(reference.to_owned())
                })
                .transpose()?;
            let files = match map.remove("file") {
                Some(Value::Sequence(files)) => files,
                Some(file) => vec![file],
                None => anyhow::bail!("project include requires a file"),
            };
            ensure!(map.is_empty(), "unsupported project include option");
            ensure!(
                !files.is_empty() && files.len() <= MAX_INCLUDES,
                "invalid number of project include files"
            );
            let files = files
                .into_iter()
                .map(|file| {
                    let file =
                        include_path(file.as_str().context("invalid project include file")?)?;
                    ensure!(
                        !file.contains('*'),
                        "project include file must be an exact path"
                    );
                    Ok(file)
                })
                .collect::<Result<Vec<_>>>()?;
            Ok(Include::Project {
                project,
                reference,
                files,
            })
        }
        Value::Mapping(map) if map.len() == 2 && map.contains_key("artifact") => {
            let raw = map
                .get("artifact")
                .and_then(Value::as_str)
                .context("artifact include requires a file")?;
            let path = include_path(raw)?;
            ensure!(
                path == raw && !path.contains(['*', '\\']),
                "artifact include requires an exact relative ZIP path"
            );
            let job = map
                .get("job")
                .and_then(Value::as_str)
                .filter(|job| {
                    !job.is_empty() && job.len() <= 255 && !job.chars().any(char::is_control)
                })
                .context("artifact include requires a producer job")?;
            Ok(Include::Artifact {
                path,
                job: job.to_owned(),
            })
        }
        Value::Mapping(map) if map.len() == 1 => {
            if let Some(address) = map.get("component") {
                let address = address
                    .as_str()
                    .context("component include requires a string address")?;
                return Ok(Include::Component(address.to_owned()));
            }
            if let Some(template) = map.get("template") {
                let name = template
                    .as_str()
                    .context("CI template name must be a string")?;
                ensure!(
                    name.ends_with(super::templates::SUFFIX)
                        && !name.starts_with('/')
                        && !name.contains('*'),
                    "Template file `{name}` is not a valid location!"
                );
                return Ok(Include::Template(include_path(name)?));
            }
            let local = map
                .get("local")
                .and_then(Value::as_str)
                .context("invalid CI include source")?;
            Ok(Include::Local(include_path(local)?))
        }
        _ => anyhow::bail!("invalid CI include"),
    }
}

fn include_strings(
    value: &mut Value,
    fields_to_visit: Option<&[&str]>,
    mut visit: impl FnMut(&mut String),
) {
    let visit_entry = |entry: &mut Value, visit: &mut dyn FnMut(&mut String)| match entry {
        Value::String(value) if fields_to_visit.is_none() => visit(value),
        Value::Mapping(fields) => {
            for (key, field) in fields.iter_mut() {
                if fields_to_visit
                    .is_some_and(|allowed| !key.as_str().is_some_and(|key| allowed.contains(&key)))
                {
                    continue;
                }
                match field {
                    Value::String(value) => visit(value),
                    Value::Sequence(values) => {
                        for value in values {
                            if let Value::String(value) = value {
                                visit(value);
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
        _ => {}
    };
    match value {
        Value::Sequence(entries) => {
            for entry in entries {
                visit_entry(entry, &mut visit);
            }
        }
        entry => visit_entry(entry, &mut visit),
    }
}

// Expand once, before classifying a shorthand as local or remote. GitLab's
// mapper expands strings and arrays of strings, leaving nested maps alone.
fn expand_include_variables(
    value: &mut Value,
    variables: &BTreeMap<String, inputs::ExpansionVariable>,
) -> Result<()> {
    static VARIABLE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|%([A-Za-z_][A-Za-z0-9_]*)%",
        )
        .unwrap()
    });
    let mut expanded_bytes = 0;
    let mut masked = false;
    include_strings(value, None, |value| {
        let expanded = VARIABLE.replace_all(value, |parts: &regex::Captures<'_>| {
            let name = parts.iter().skip(1).flatten().next().unwrap().as_str();
            let replacement = match variables.get(name) {
                Some(inputs::ExpansionVariable::Plain(value)) => value,
                Some(inputs::ExpansionVariable::Masked) => {
                    masked = true;
                    ""
                }
                None => "",
            };
            expanded_bytes += replacement.len();
            if expanded_bytes <= TOTAL_LIMIT {
                replacement
            } else {
                ""
            }
        });
        if let std::borrow::Cow::Owned(expanded) = expanded {
            *value = expanded;
        }
    });
    ensure!(
        !masked,
        "masked variables cannot be expanded in CI includes"
    );
    ensure!(
        expanded_bytes <= TOTAL_LIMIT,
        "expanded CI includes exceed 2 MiB"
    );
    Ok(())
}

fn server_fqdn(origin: &url::Url) -> &str {
    &origin[url::Position::BeforeHost..url::Position::AfterPort]
}

pub(super) struct IncludeContext<'a, 'db> {
    pub actor: &'a str,
    pub pipeline: Option<(&'a Revision<'a>, PipelineSource)>,
    pub static_lint: bool,
    pub db: Option<&'db mut PgConnection>,
    pub overrides: Option<&'a BTreeMap<String, String>>,
    pub root_inputs: Option<&'a Mapping>,
}

impl IncludeContext<'_, '_> {
    fn allow_remote(&self) -> Result<()> {
        ensure!(
            !matches!(self.pipeline, Some((_, PipelineSource::Chat))),
            "Remote includes are not available to ChatOps jobs"
        );
        Ok(())
    }
}

pub(super) async fn include_variables(
    app: &App,
    repo: &Repo,
    context: &mut IncludeContext<'_, '_>,
) -> Result<BTreeMap<&'static str, String>> {
    let query = sqlx::query_as::<_, (i64, String, String, String, String, String, i64)>(
        "SELECT api_id,owner,name,display_name,visibility,default_branch,namespace_id
         FROM forge_projects WHERE id=$1",
    )
    .bind(repo.id);
    let (id, namespace, name, title, visibility, default_branch, namespace_id) =
        match context.db.as_deref_mut() {
            Some(db) => query.fetch_one(db).await,
            None => query.fetch_one(&app.db).await,
        }
        .map_err(|_| ReadError("read CI include project"))?;
    let project_path = format!("{namespace}/{name}");
    let project_url = app.origin.join(&project_path)?;
    let origin = &app.origin;
    let mut variables = BTreeMap::from([
        ("CI", "true".into()),
        ("GITLAB_CI", "true".into()),
        ("CI_PROJECT_ID", id.to_string()),
        ("CI_PROJECT_NAME", name),
        ("CI_PROJECT_TITLE", title),
        ("CI_PROJECT_VISIBILITY", visibility),
        ("CI_PROJECT_PATH_SLUG", super::ref_slug(&project_path)),
        ("CI_PROJECT_PATH", project_path),
        ("CI_PROJECT_URL", project_url.to_string()),
        ("CI_PROJECT_NAMESPACE_ID", namespace_id.to_string()),
        ("CI_PROJECT_NAMESPACE_SLUG", super::ref_slug(&namespace)),
        (
            "CI_PROJECT_ROOT_NAMESPACE",
            namespace.split('/').next().unwrap_or("").into(),
        ),
        ("CI_PROJECT_NAMESPACE", namespace),
        ("CI_DEFAULT_BRANCH_SLUG", super::ref_slug(&default_branch)),
        ("CI_DEFAULT_BRANCH", default_branch),
        (
            "CI_SERVER_URL",
            origin.as_str().trim_end_matches('/').into(),
        ),
        ("CI_SERVER_PROTOCOL", origin.scheme().into()),
        ("CI_SERVER_HOST", origin.host_str().unwrap_or("").into()),
        ("CI_SERVER_FQDN", server_fqdn(origin).into()),
        (
            "CI_SERVER_PORT",
            origin
                .port_or_known_default()
                .map_or_else(String::new, |p| p.to_string()),
        ),
        ("CI_API_V4_URL", origin.join("api/v4")?.to_string()),
        ("CI_CONFIG_PATH", ROOT.into()),
    ]);
    if let Some((revision, source)) = context.pipeline {
        if let Some(merge_request) = revision.merge_request {
            variables.extend(
                merge_request
                    .variables
                    .iter()
                    .map(|(&key, value)| (key, value.clone())),
            );
        } else {
            let ref_variable = if revision.tag {
                "CI_COMMIT_TAG"
            } else {
                "CI_COMMIT_BRANCH"
            };
            variables.insert(ref_variable, revision.name.into());
        }
        if let Some(open) = revision.open_merge_requests {
            variables.insert("CI_OPEN_MERGE_REQUESTS", open.to_owned());
        }
        const ZERO: &str = "0000000000000000000000000000000000000000";
        variables.extend([
            ("CI_PIPELINE_SOURCE", source.name().into()),
            ("CI_COMMIT_SHA", revision.sha.into()),
            (
                "CI_COMMIT_SHORT_SHA",
                revision.sha.chars().take(8).collect(),
            ),
            ("CI_COMMIT_REF_NAME", revision.name.into()),
            ("CI_COMMIT_REF_SLUG", super::ref_slug(revision.name)),
            ("CI_COMMIT_REF_PROTECTED", revision.protected.to_string()),
            (
                "CI_COMMIT_BEFORE_SHA",
                revision.before.unwrap_or(ZERO).into(),
            ),
        ]);
    }
    Ok(variables)
}

async fn interpolation_variables(
    app: &App,
    repo: &Repo,
    context: &mut IncludeContext<'_, '_>,
) -> Result<BTreeMap<String, inputs::ExpansionVariable>> {
    use inputs::ExpansionVariable::Plain;
    let builtin = include_variables(app, repo, context).await?;
    let mut values: BTreeMap<_, _> = builtin
        .into_iter()
        .map(|(key, value)| (key.to_owned(), Plain(value)))
        .collect();
    let revision = context.pipeline.map(|(revision, _)| revision);
    let mut pooled;
    let db = match context.db.as_deref_mut() {
        Some(db) => db,
        None => {
            pooled = app
                .db
                .acquire()
                .await
                .map_err(|_| ReadError("open CI variable database connection"))?;
            &mut *pooled
        }
    };
    use crate::v4::ci_variables::{ExpansionContext, for_expansion};
    let project = for_expansion(
        app,
        db,
        repo,
        context.actor,
        revision,
        ExpansionContext::Include,
    )
    .await
    .map_err(|_| ReadError("read CI variables for input expansion"))?;
    values.extend(project);
    if let Some(overrides) = context.overrides {
        values.extend(
            overrides
                .iter()
                .map(|(key, value)| (key.clone(), Plain(value.clone()))),
        );
    }
    Ok(values)
}

// Mirrors Repository#search_files_by_wildcard_path in GitLab CE 19.6.2.
pub(super) fn wildcard(path: &str) -> Result<Regex> {
    let pattern = regex::escape(path)
        .replace(r"\*\*/", "(?:.*/)?")
        .replace(r"\*\*", ".*")
        .replace(r"\*", "[^/]*");
    Ok(Regex::new(&format!("^{pattern}$"))?)
}

async fn paths(repo: &Repo, sha: &str) -> Result<Vec<String>> {
    let entries = read(
        repo,
        &["ls-tree", "-rz", "--full-tree", sha],
        16 * 1024 * 1024,
    )
    .await?;
    let mut files: Vec<_> = entries
        .split(|b| *b == 0)
        .filter(|e| regular(e))
        .filter_map(|entry| {
            let tab = entry.iter().position(|&b| b == b'\t')?;
            std::str::from_utf8(&entry[tab + 1..])
                .ok()
                .map(str::to_owned)
        })
        .collect();
    files.sort_unstable();
    Ok(files)
}

#[derive(Clone, Debug, Hash, PartialEq, Eq)]
pub(super) struct ExternalSource {
    pub project: String,
    pub sha: String,
    pub url: url::Url,
    id: uuid::Uuid,
}

#[derive(Clone, Debug, Hash, PartialEq, Eq)]
pub(super) struct Location {
    pub path: String,
    pub external: Option<ExternalSource>,
    pub template: bool,
    pub remote: Option<super::remote::Source>,
    pub anonymous: bool,
    artifact_job: Option<String>,
}

#[derive(Clone)]
pub(super) struct ProjectDeclaration {
    pub display_parent: Option<Box<ExternalSource>>,
    pub display_anonymous: bool,
    pub reference: String,
    pub component: Option<ComponentDeclaration>,
}

#[derive(Clone)]
pub(super) struct ComponentDeclaration {
    pub address: String,
    name: String,
    version: Option<String>,
}

struct ComponentRevision {
    sha: String,
    release: ComponentRelease,
}

type ComponentRevisions = HashMap<(uuid::Uuid, String), ComponentRevision>;
type ProjectSources = HashMap<(String, String, bool), ExternalSource>;

pub(super) struct IncludedFile {
    pub location: Location,
    pub project: Option<ProjectDeclaration>,
    inputs: Option<Arc<Mapping>>,
}

enum Step {
    Load {
        file: IncludedFile,
        caller: Option<Arc<Location>>,
        literal_arguments: bool,
    },
    Merge(Location, Mapping),
}

pub(super) struct Document {
    pub map: Mapping,
    pub included: Vec<IncludedFile>,
    pub includes_filtered: bool,
}

async fn project_repo(app: &App, actor: &str, project: &str) -> Result<Repo> {
    crate::v4::ci_template_repository(app, actor, project)
        .await
        .map_err(|error| {
            if matches!(
                error.0,
                axum::http::StatusCode::NOT_FOUND | axum::http::StatusCode::FORBIDDEN
            ) {
                    anyhow::anyhow!("Project `{project}` not found or access denied! Make sure any includes in the pipeline configuration are correctly defined.")
            } else {
                ReadError(error.1).into()
            }
        })
}

async fn project_source(
    app: &App,
    actor: &str,
    project: &str,
    reference: &str,
    anonymous: bool,
    sources: &mut ProjectSources,
) -> Result<ExternalSource> {
    let project = project.to_ascii_lowercase();
    let entry = sources.entry((project.clone(), reference.to_owned(), anonymous));
    Ok(match entry {
        std::collections::hash_map::Entry::Occupied(entry) => entry.get().clone(),
        std::collections::hash_map::Entry::Vacant(entry) => {
            let repository = project_repo(app, actor, &project).await?;
            let sha = find_template_sha(&repository, reference)
                .await?
                .with_context(|| {
                    format!("Project `{project}` reference `{reference}` does not exist!")
                })?;
            let url = repository
                .project_url
                .context("missing project include URL")?;
            entry
                .insert(ExternalSource {
                    project,
                    sha,
                    url,
                    id: repository.id,
                })
                .clone()
        }
    })
}

struct LoadLimits {
    count: usize,
    total: usize,
    deadline: Instant,
}

impl LoadLimits {
    fn add_bytes(&mut self, bytes: usize) -> Result<()> {
        self.total += bytes;
        ensure!(
            self.total <= TOTAL_LIMIT,
            "combined CI configuration exceeds 2 MiB"
        );
        Ok(())
    }

    fn header_file(&mut self, path: &str, label: &str) -> Result<()> {
        self.count += 1;
        ensure!(self.count <= MAX_INCLUDES, "too many CI includes");
        ensure!(
            path.ends_with(".yml") || path.ends_with(".yaml"),
            "Included file `{label}` does not have YAML extension!"
        );
        Ok(())
    }
}

struct HeaderCaller<'a> {
    location: &'a Location,
    remote_parent: Option<&'a Location>,
    root: &'a Repo,
    root_sha: Option<&'a str>,
    expand_variables: bool,
}

pub(super) async fn root_header_inputs(
    app: &App,
    repo: &Repo,
    sha: &str,
    include: Value,
    total: usize,
) -> Result<Vec<Mapping>> {
    let mut context = IncludeContext {
        actor: &repo.actor,
        pipeline: None,
        static_lint: true,
        db: None,
        overrides: None,
        root_inputs: None,
    };
    let location = Location {
        path: ROOT.to_owned(),
        external: None,
        template: false,
        remote: None,
        anonymous: false,
        artifact_job: None,
    };
    let mut limits = LoadLimits {
        count: 0,
        total,
        deadline: Instant::now() + std::time::Duration::from_secs(30),
    };
    let (definitions, _) = header_inputs(
        app,
        &mut context,
        HeaderCaller {
            location: &location,
            remote_parent: None,
            root: repo,
            root_sha: Some(sha),
            // The CE preview resolves input headers without pipeline variables.
            expand_variables: false,
        },
        include,
        &mut limits,
        &mut HashMap::new(),
    )
    .await?;
    Ok(definitions)
}

async fn header_inputs(
    app: &App,
    context: &mut IncludeContext<'_, '_>,
    caller: HeaderCaller<'_>,
    mut include: Value,
    limits: &mut LoadLimits,
    sources: &mut ProjectSources,
) -> Result<(Vec<Mapping>, Vec<IncludedFile>)> {
    if include.is_null() {
        return Ok((Vec::new(), Vec::new()));
    }
    ensure!(
        matches!(&include, Value::Sequence(_) | Value::String(_)),
        "header:spec:include config should be an array or a string"
    );
    // With ci_spec_include_own_context disabled, GitLab uses the caller of the declaring file.
    let has_project = caller.location.remote.is_none()
        && !caller.location.template
        && (!caller.location.anonymous || caller.location.external.is_some());
    let anonymous = caller.location.anonymous || !has_project;
    let source = if has_project {
        caller.location.external.as_ref()
    } else {
        None
    };
    let actor = if anonymous { "" } else { context.actor };
    let remote_local_parent = caller.remote_parent.filter(|parent| {
        parent.remote.is_none()
            && !parent.template
            && parent.artifact_job.is_none()
            && parent.path != GENERATED_CHILD_PATH
    });
    // Lint provenance describes the declaring file independently of repository access.
    let (display_parent, display_anonymous) = if caller.location.remote.is_some() {
        (caller.location.external.as_ref(), caller.location.anonymous)
    } else {
        (source, anonymous)
    };
    if caller.expand_variables {
        let mut needs_expansion = false;
        include_strings(&mut include, None, |value| {
            needs_expansion |= value.contains(['$', '%'])
        });
        if needs_expansion {
            let variables = if anonymous {
                BTreeMap::new()
            } else {
                interpolation_variables(app, caller.root, context).await?
            };
            expand_include_variables(&mut include, &variables)?;
        }
    }
    let mut inputs = Vec::new();
    let mut included = Vec::new();
    let mut caller_repo = None;
    for location in include_entries(include)? {
        let include = include_source(location)?;
        ensure!(
            caller.location.remote.is_none()
                || matches!(
                    &include,
                    Include::Remote(_) | Include::Project { .. } | Include::Local(_)
                ),
            "Remote spec:include supports only remote or public project files"
        );
        match include {
            Include::Local(pattern) => {
                if caller.location.remote.is_some() {
                    ensure!(
                        remote_local_parent.is_some(),
                        "Local file `{pattern}` does not have a public project context"
                    );
                } else {
                    ensure!(has_project, "Local file `{pattern}` does not have project!");
                }
                let local_source = remote_local_parent
                    .and_then(|parent| parent.external.as_ref())
                    .or(source);
                let (repo, sha) = if remote_local_parent.is_some() || local_source.is_some() {
                    if caller_repo.is_none() {
                        let root_project;
                        let project = if let Some(source) = local_source {
                            source.project.as_str()
                        } else {
                            root_project = sqlx::query_scalar::<_, String>(
                                "SELECT owner || '/' || name FROM forge_readable_projects('')
                                 WHERE id=$1 AND visibility='public'",
                            )
                            .bind(caller.root.id)
                            .fetch_optional(&app.db)
                            .await
                            .map_err(|_| ReadError("read anonymous CI header project"))?
                            .with_context(|| {
                                format!(
                                    "Local file `{pattern}` does not have a public project context"
                                )
                            })?;
                            &root_project
                        };
                        let repo = project_repo(app, actor, project).await?;
                        let expected = local_source.map_or(caller.root.id, |source| source.id);
                        ensure!(repo.id == expected, "project include repository changed");
                        caller_repo = Some(repo);
                    }
                    let sha = local_source
                        .map(|source| source.sha.as_str())
                        .or(caller.root_sha);
                    (caller_repo.as_ref().unwrap(), sha)
                } else {
                    (caller.root, caller.root_sha)
                };
                let sha = sha.with_context(|| format!("Local file `{pattern}` does not exist!"))?;
                let files = if pattern.contains('*') {
                    let matcher = wildcard(&pattern)?;
                    paths(repo, sha)
                        .await?
                        .into_iter()
                        .filter(|path| matcher.is_match(path))
                        .take(MAX_INCLUDES.saturating_sub(limits.count) + 1)
                        .collect()
                } else {
                    vec![pattern]
                };
                for path in files {
                    limits.header_file(&path, &path)?;
                    let body = document(repo, sha, &path, &mut limits.total)
                        .await?
                        .with_context(|| format!("Local file `{path}` does not exist!"))?;
                    inputs.push(header_mapping(&body, &path)?);
                    included.push(IncludedFile {
                        location: Location {
                            path,
                            external: local_source.cloned(),
                            template: false,
                            remote: None,
                            anonymous: remote_local_parent
                                .map_or(anonymous, |parent| parent.anonymous),
                            artifact_job: None,
                        },
                        project: None,
                        inputs: None,
                    });
                }
            }
            Include::Project {
                project,
                reference,
                files,
            } => {
                let reference = reference.unwrap_or_else(|| "HEAD".into());
                let origin =
                    project_source(app, actor, &project, &reference, anonymous, sources).await?;
                let repository = project_repo(app, actor, &origin.project).await?;
                ensure!(
                    repository.id == origin.id,
                    "project include repository changed"
                );
                for path in files {
                    limits.header_file(&path, &path)?;
                    let body = document(&repository, &origin.sha, &path, &mut limits.total)
                        .await?
                        .with_context(|| {
                            format!("Project `{project}` file `{path}` does not exist!")
                        })?;
                    inputs.push(header_mapping(&body, &path)?);
                    included.push(IncludedFile {
                        location: Location {
                            path,
                            external: Some(origin.clone()),
                            template: false,
                            remote: None,
                            anonymous,
                            artifact_job: None,
                        },
                        project: Some(ProjectDeclaration {
                            display_parent: display_parent.cloned().map(Box::new),
                            display_anonymous,
                            reference: reference.clone(),
                            component: None,
                        }),
                        inputs: None,
                    });
                }
            }
            Include::Remote(remote) => {
                let label = remote.label().to_string();
                limits.header_file(remote.url.path(), &label)?;
                context.allow_remote()?;
                let body = app.ci_remote.download(&remote, limits.deadline).await?;
                limits.add_bytes(body.len())?;
                inputs.push(header_mapping(&body, &label)?);
                included.push(IncludedFile {
                    location: Location {
                        path: label,
                        external: display_parent.cloned(),
                        template: false,
                        remote: Some(remote),
                        anonymous: display_anonymous,
                        artifact_job: None,
                    },
                    project: None,
                    inputs: None,
                });
            }
            _ => anyhow::bail!("spec:include supports local, remote and project includes"),
        }
    }
    Ok((inputs, included))
}

fn header_mapping(bytes: &[u8], location: &str) -> Result<Mapping> {
    ensure!(
        bytes.iter().any(|byte| !byte.is_ascii_whitespace()),
        "Included file `{location}` is empty or does not exist!"
    );
    let mut file: Mapping =
        yaml_serde::from_slice(bytes).with_context(|| format!("`{location}`"))?;
    let inputs = file.remove("inputs");
    if !file.is_empty() {
        let keys = file
            .keys()
            .map(|key| format!(":{}", key.as_str().unwrap_or("(invalid key)")))
            .collect::<Vec<_>>()
            .join(", ");
        anyhow::bail!("Header include file `{location}` contains unknown keys: [{keys}]");
    }
    match inputs {
        None | Some(Value::Null) => Ok(Mapping::new()),
        Some(Value::Mapping(inputs)) => Ok(inputs),
        Some(_) => anyhow::bail!("Header include file `{location}` inputs must be a hash"),
    }
}

async fn component_file(
    app: &App,
    context: &mut IncludeContext<'_, '_>,
    revisions: &mut ComponentRevisions,
    parent: &Location,
    address: String,
    inputs: Option<Arc<Mapping>>,
) -> Result<IncludedFile> {
    ensure!(
        parent.remote.is_none() && (!parent.anonymous || parent.external.is_some()),
        "Unable to use components outside of a project context"
    );
    let error = |description: &str| anyhow::anyhow!("Component '{address}' - {description}");
    let (path, reference) = address
        .strip_prefix(server_fqdn(&app.origin))
        .and_then(|path| path.strip_prefix('/'))
        .and_then(|path| path.split_once('@'))
        .ok_or_else(|| error("the component path is not supported"))?;
    let (project, name) = path
        .rsplit_once('/')
        .filter(|(project, _)| project.contains('/'))
        .filter(|_| {
            path.len() <= 1024
                && !path.contains(['*', '\\', ':'])
                && !path.chars().any(char::is_control)
                && !path.split('/').any(|part| matches!(part, "" | "." | ".."))
                && !reference.is_empty()
                && reference.len() <= 1024
                && !reference.chars().any(char::is_control)
        })
        .ok_or_else(|| error("content not found"))?;
    // A public project can restore repository context after a remote include,
    // while the caller remains anonymous.
    let actor = if parent.anonymous { "" } else { context.actor };
    let repository =
        crate::v4::ci_exists_repository(app, context.db.as_deref_mut(), actor, project)
            .await
            .map_err(|e| match e.0 {
                axum::http::StatusCode::NOT_FOUND | axum::http::StatusCode::FORBIDDEN => {
                    error("project does not exist or you don't have sufficient permissions")
                }
                _ => ReadError(e.1).into(),
            })?;
    let missing_content = |release: &ComponentRelease| {
        if !release.catalog_enabled && reference == "~latest" {
            error(
                "The ~latest version reference is not supported for non-catalog resources. Use a tag, branch, or commit SHA instead.",
            )
        } else if !release.catalog_enabled && release.range {
            error(
                "The partial semantic version reference is not supported for non-catalog resources. Use a tag, branch, or commit SHA instead.",
            )
        } else {
            error("content not found")
        }
    };
    // Check repository access above each time. Only the resolved revision is shared by components.
    let revision = match revisions.entry((repository.id, reference.to_owned())) {
        std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
        std::collections::hash_map::Entry::Vacant(entry) => {
            let release = match context.db.as_deref_mut() {
                Some(db) => component_release(db, repository.id, reference).await,
                None => component_release(&app.db, repository.id, reference).await,
            }
            .map_err(|_| ReadError("read CI component release"))?;
            let sha = match &release.sha {
                Some(sha) => sha.clone(),
                None => find_template_sha(&repository, reference)
                    .await
                    .map_err(|error| {
                        if error.is::<ReadError>() {
                            error
                        } else {
                            missing_content(&release)
                        }
                    })?
                    .ok_or_else(|| missing_content(&release))?,
            };
            entry.insert(ComponentRevision { sha, release })
        }
    };
    let mut inspected_bytes = 0;
    for path in [
        format!("templates/{name}.yml"),
        format!("templates/{name}/template.yml"),
    ] {
        let content = document(&repository, &revision.sha, &path, &mut inspected_bytes).await?;
        if content.is_none_or(|bytes| String::from_utf8_lossy(&bytes).trim().is_empty()) {
            continue;
        }
        return Ok(IncludedFile {
            location: Location {
                path,
                external: Some(ExternalSource {
                    project: project.to_owned(),
                    sha: revision.sha.clone(),
                    url: repository
                        .project_url
                        .context("missing component project URL")?,
                    id: repository.id,
                }),
                template: false,
                remote: None,
                anonymous: parent.anonymous,
                artifact_job: None,
            },
            project: Some(ProjectDeclaration {
                display_parent: parent.external.clone().map(Box::new),
                display_anonymous: parent.anonymous,
                reference: reference.to_owned(),
                component: Some(ComponentDeclaration {
                    name: name.to_owned(),
                    version: revision.release.version.clone(),
                    address,
                }),
            }),
            inputs,
        });
    }
    Err(missing_content(&revision.release))
}

pub(super) async fn template_sha(repo: &Repo, reference: Option<&str>) -> Result<String> {
    find_template_sha(repo, reference.unwrap_or("HEAD"))
        .await?
        .context("project include ref could not be resolved")
}

async fn find_template_sha(repo: &Repo, reference: &str) -> Result<Option<String>> {
    let exact = reference == "HEAD"
        || reference.starts_with("refs/")
        || (reference.len() == 40 && reference.bytes().all(|byte| byte.is_ascii_hexdigit()));
    let choices = if exact {
        vec![reference.to_owned()]
    } else {
        vec![
            format!("refs/tags/{reference}"),
            format!("refs/heads/{reference}"),
        ]
    };
    for choice in choices {
        match repo.commit(Some(&choice)).await {
            Ok(Some(sha)) => return Ok(Some(sha)),
            Ok(None) => {}
            Err(error) if error.0 == axum::http::StatusCode::NOT_FOUND => {}
            Err(error) if error.0 == axum::http::StatusCode::BAD_REQUEST => {
                anyhow::bail!("invalid project include ref");
            }
            Err(error) => return Err(ReadError(error.1).into()),
        }
    }
    if (4..40).contains(&reference.len()) && reference.bytes().all(|byte| byte.is_ascii_hexdigit())
    {
        let revision = format!("{reference}^{{commit}}");
        if let Some(bytes) = repo
            .output(
                &["rev-parse", "--verify", "--end-of-options", &revision],
                128,
            )
            .await
            .map_err(|error| ReadError(error.1))?
        {
            return Ok(Some(String::from_utf8_lossy(&bytes).trim().to_owned()));
        }
    }
    Ok(None)
}

pub(super) fn child_includes(value: Value) -> Result<Vec<Value>> {
    let mut entries = match value {
        Value::Sequence(entries) => entries,
        other => vec![other],
    };
    ensure!(
        (1..=3).contains(&entries.len()),
        "a child trigger needs one to three includes"
    );
    let declarations = patterns(Value::Sequence(entries.clone()))?;
    for (entry, declaration) in entries.iter_mut().zip(declarations) {
        ensure!(
            !matches!(
                declaration.source,
                Include::Remote(_) | Include::Component(_)
            ),
            "use a local, project, template or artifact child include"
        );
        if let Include::Local(path) = declaration.source {
            ensure!(
                !path.contains('*'),
                "child trigger include must be an exact path"
            );
            if declaration.inputs.is_none() {
                *entry = Value::String(path);
            }
        }
    }
    Ok(entries)
}

async fn artifact_document(
    db: &mut PgConnection,
    pipeline: i64,
    repo: &Repo,
    job: &str,
    path: &str,
    total: &mut usize,
) -> Result<Vec<u8>> {
    let row: Option<(Option<Vec<u8>>,)> = sqlx::query_as(
        "SELECT CASE WHEN octet_length(a.data)<=$4 THEN a.data END
         FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
         JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='archive'
         WHERE p.id=$1 AND p.project_id=$2 AND j.name=$3 AND NOT j.retried AND j.bridge_includes IS NULL
         ORDER BY j.id DESC LIMIT 1",
    ).bind(pipeline).bind(repo.id).bind(job).bind(MAX_CONFIG_ARCHIVE)
      .fetch_optional(db).await.map_err(|_| ReadError("read parent pipeline artifact"))?;
    let (archive,) = row.with_context(|| {
        format!("Job `{job}` not found in parent pipeline or does not have artifacts!")
    })?;
    let archive =
        archive.with_context(|| format!("Artifacts archive for job `{job}` exceeds 5 MiB"))?;
    let filename = path.to_owned();
    let available = FILE_LIMIT.min(TOTAL_LIMIT.saturating_sub(*total));
    let contents = tokio::task::spawn_blocking(move || -> Result<Vec<u8>> {
        let mut zip =
            zip::ZipArchive::new(Cursor::new(archive)).context("invalid parent artifact ZIP")?;
        let entry = zip.by_name(&filename).with_context(|| {
            format!("Path `{filename}` does not exist inside the artifacts archive!")
        })?;
        ensure!(
            entry.is_file() && !entry.is_symlink(),
            "Artifact `{filename}` must be a regular file"
        );
        ensure!(
            entry.size() <= available as u64,
            "Artifact `{filename}` exceeds the CI configuration limit"
        );
        let size = entry.size() as usize;
        let mut contents = Vec::with_capacity(size);
        entry
            .take(available as u64 + 1)
            .read_to_end(&mut contents)?;
        ensure!(
            contents.len() == size,
            "Artifact `{filename}` has an invalid ZIP size"
        );
        Ok(contents)
    })
    .await
    .map_err(|_| ReadError("read archived CI configuration"))??;
    ensure!(
        contents.iter().any(|byte| !byte.is_ascii_whitespace()),
        "File `{path}` is empty!"
    );
    *total += contents.len();
    Ok(contents)
}

pub(super) async fn load_child(
    app: &App,
    context: IncludeContext<'_, '_>,
    repo: &Repo,
    sha: &str,
    includes: &[Value],
    parent_pipeline: i64,
) -> Result<Option<Document>> {
    let config = yaml_serde::to_string(&std::collections::BTreeMap::from([("include", includes)]))?;
    // This path identifies the synthetic root. Local include paths have no leading slash.
    load_config(
        app,
        context,
        repo,
        Revisions {
            root: Some(sha),
            includes: Some(sha),
        },
        Some(ConfigurationText::GeneratedChild(&config)),
        GENERATED_CHILD_PATH,
        Some(parent_pipeline),
    )
    .await
}

struct Revisions<'a> {
    root: Option<&'a str>,
    includes: Option<&'a str>,
}

#[derive(Clone, Copy)]
enum ConfigurationText<'a> {
    SubmittedLint(&'a str),
    GeneratedChild(&'a str),
}

pub(super) async fn load(
    app: &App,
    context: IncludeContext<'_, '_>,
    repo: &Repo,
    root_sha: Option<&str>,
    include_sha: Option<&str>,
    supplied: Option<&str>,
    root_path: &str,
) -> Result<Option<Document>> {
    load_config(
        app,
        context,
        repo,
        Revisions {
            root: root_sha,
            includes: include_sha,
        },
        supplied.map(ConfigurationText::SubmittedLint),
        root_path,
        None,
    )
    .await
}

async fn load_config(
    app: &App,
    mut context: IncludeContext<'_, '_>,
    repo: &Repo,
    revisions: Revisions<'_>,
    mut supplied: Option<ConfigurationText<'_>>,
    root_path: &str,
    parent_pipeline: Option<i64>,
) -> Result<Option<Document>> {
    let mut included = Vec::new();
    let mut limits = LoadLimits {
        count: 0,
        total: 0,
        deadline: Instant::now() + std::time::Duration::from_secs(30),
    };
    let mut merged = Mapping::new();
    let mut resolver = resolver::Resolver::default();
    let mut interpolation = inputs::Budget::default();
    let isolated_input_variables = BTreeMap::new();
    let mut active = HashSet::new();
    let mut stack = vec![Step::Load {
        file: IncludedFile {
            location: Location {
                path: root_path.to_owned(),
                external: None,
                template: false,
                remote: None,
                anonymous: false,
                artifact_job: None,
            },
            project: None,
            inputs: None,
        },
        caller: None,
        literal_arguments: false,
    }];
    while let Some(step) = stack.pop() {
        match step {
            Step::Merge(location, map) => {
                active.remove(&location);
                merge(&mut merged, map);
            }
            Step::Load {
                file,
                caller,
                literal_arguments,
            } => {
                let root = caller.is_none();
                let location = &file.location;
                let path = &location.path;
                let source_path = location
                    .remote
                    .as_ref()
                    .map_or(path.as_str(), |remote| remote.url.path());
                let basename = source_path.rsplit('/').next().unwrap_or_default();
                let yaml = basename.rsplit_once('.').is_some_and(|(name, ext)| {
                    !name.is_empty()
                        && (ext.eq_ignore_ascii_case("yml") || ext.eq_ignore_ascii_case("yaml"))
                });
                ensure!(yaml, "included file {path} does not have a YAML extension");
                ensure!(
                    active.insert(location.clone()),
                    "circular include in {path}"
                );
                let include_actor = if location.anonymous {
                    ""
                } else {
                    context.actor
                };
                let external_repo = if let Some(source) = &location.external {
                    let repository = project_repo(app, include_actor, &source.project).await?;
                    ensure!(
                        repository.id == source.id,
                        "project include repository changed"
                    );
                    Some(repository)
                } else {
                    None
                };
                let source_repo = external_repo.as_ref().unwrap_or(repo);
                let child_sha = location
                    .external
                    .as_ref()
                    .map(|source| source.sha.as_str())
                    .or(revisions.includes);
                let source = if root { supplied.take() } else { None };
                let document = if let Some(remote) = &location.remote {
                    context.allow_remote()?;
                    let bytes = app.ci_remote.download(remote, limits.deadline).await?;
                    limits.add_bytes(bytes.len())?;
                    Some(bytes)
                } else if let Some(job) = &location.artifact_job {
                    let pipeline = parent_pipeline.context("Including configs from artifacts is only allowed when triggering child pipelines")?;
                    let db = context
                        .db
                        .as_deref_mut()
                        .context("missing parent pipeline database connection")?;
                    Some(artifact_document(db, pipeline, repo, job, path, &mut limits.total).await?)
                } else if location.template {
                    let bytes = super::templates::read(path, FILE_LIMIT)?
                        .with_context(|| format!("Template file `{path}` does not exist!"))?;
                    limits.add_bytes(bytes.len())?;
                    Some(bytes)
                } else {
                    match source {
                        Some(
                            ConfigurationText::SubmittedLint(text)
                            | ConfigurationText::GeneratedChild(text),
                        ) => {
                            ensure!(text.len() <= FILE_LIMIT, "CI configuration exceeds 256 KiB");
                            limits.add_bytes(text.len())?;
                            Some(text.as_bytes().to_vec())
                        }
                        None => match if root { revisions.root } else { child_sha } {
                            Some(sha) => {
                                document(source_repo, sha, path, &mut limits.total).await?
                            }
                            None => None,
                        },
                    }
                };
                let project_include = file
                    .project
                    .as_ref()
                    .filter(|declaration| declaration.component.is_none())
                    .and(location.external.as_ref())
                    .map(|source| source.project.as_str());
                let Some(contents) = document else {
                    if root {
                        return Ok(None);
                    }
                    if let Some(project) = project_include {
                        anyhow::bail!("Project `{project}` file `{path}` does not exist!");
                    }
                    anyhow::bail!("Local file `{path}` does not exist!");
                };
                // Headers can interpolate arguments, and YAML aliases can supply them indirectly.
                let submitted_literals = matches!(
                    source,
                    Some(ConfigurationText::SubmittedLint(text))
                        if !text.contains(['&', '*', '!'])
                            && yaml_serde::Deserializer::from_str(text).take(2).count() == 1
                );
                let local_include = !root
                    && file.project.is_none()
                    && !location.template
                    && location.remote.is_none()
                    && location.artifact_job.is_none();
                if (project_include.is_some() || local_include)
                    && std::str::from_utf8(&contents).is_ok_and(|text| text.trim().is_empty())
                {
                    if let Some(project) = project_include {
                        anyhow::bail!("Project `{project}` file `{path}` is empty!");
                    }
                    anyhow::bail!("Local file `{path}` is empty!");
                }
                let remote = location.remote.is_some();
                let anonymous = location.anonymous || remote;
                let isolated = anonymous || location.template;
                let header_supported = !location.template && location.artifact_job.is_none();
                let checkpoint = interpolation.clone();
                let component = file.project.as_ref().and_then(|project| {
                    let component = project.component.as_ref()?;
                    Some(inputs::Component {
                        address: &component.address,
                        name: &component.name,
                        sha: &location.external.as_ref()?.sha,
                        reference: &project.reference,
                        version: component.version.as_deref(),
                    })
                });
                let mut external_inputs = None;
                let mut map = loop {
                    let variables = if isolated {
                        Some(&isolated_input_variables)
                    } else {
                        resolver.input_variables.as_ref()
                    };
                    let arguments = if root {
                        context.root_inputs
                    } else {
                        file.inputs.as_deref()
                    };
                    match inputs::parse(
                        &contents,
                        arguments,
                        &mut interpolation,
                        variables,
                        component.as_ref(),
                        external_inputs.as_deref(),
                        literal_arguments,
                    ) {
                        Err(error)
                            if header_supported
                                && external_inputs.is_none()
                                && error.is::<inputs::ExternalInputsNeeded>() =>
                        {
                            let includes = error.downcast::<inputs::ExternalInputsNeeded>()?.0;
                            let (definitions, files) = header_inputs(
                                app,
                                &mut context,
                                HeaderCaller {
                                    // A remote header cannot inherit its caller's access or variables.
                                    location: if remote {
                                        location
                                    } else {
                                        caller.as_deref().unwrap_or(location)
                                    },
                                    remote_parent: caller.as_deref().filter(|_| remote),
                                    root: repo,
                                    root_sha: revisions.includes,
                                    expand_variables: !remote,
                                },
                                includes,
                                &mut limits,
                                &mut resolver.sources,
                            )
                            .await
                            .map_err(|error| {
                                if root {
                                    error
                                } else {
                                    error.context(format!("`{path}`"))
                                }
                            })?;
                            external_inputs = Some(definitions);
                            included.extend(files);
                        }
                        Err(error)
                            if !isolated
                                && resolver.input_variables.is_none()
                                && error.is::<inputs::VariablesNeeded>() =>
                        {
                            interpolation = checkpoint.clone();
                            resolver.input_variables =
                                Some(interpolation_variables(app, repo, &mut context).await?);
                        }
                        result => break result,
                    }
                }
                .map_err(|error| {
                    if error.is::<inputs::DuplicateInputs>()
                        || root && error.is::<inputs::InputErrors>()
                    {
                        if root {
                            error
                        } else {
                            error.context(format!("`{path}`"))
                        }
                    } else if error.is::<inputs::InputErrors>()
                        && (remote && external_inputs.is_some()
                            || local_include && !anonymous && location.external.is_none())
                    {
                        error.context(format!("`{path}`"))
                    } else {
                        error.context(format!("CI configuration {path}"))
                    }
                })?;
                let children = match map.remove("include") {
                    Some(include) => {
                        resolver
                            .resolve(
                                app,
                                &mut context,
                                resolver::Parent {
                                    root: repo,
                                    root_sha: revisions.root,
                                    source_repo,
                                    child_sha,
                                    location,
                                    anonymous,
                                    literal_project_refs: root && submitted_literals,
                                },
                                include,
                                &mut limits,
                            )
                            .await?
                    }
                    None => Vec::new(),
                };
                stack.push(Step::Merge(location.clone(), map));
                if !children.is_empty() {
                    // GitLab registers this group of includes before loading any child.
                    included.extend(children.iter().map(|file| IncludedFile {
                        location: file.location.clone(),
                        project: file.project.clone(),
                        inputs: None,
                    }));
                    let caller = Arc::new(location.clone());
                    stack.extend(children.into_iter().rev().map(|file| Step::Load {
                        // Location expansion skips the nested inputs mapping.
                        literal_arguments: submitted_literals && file.location.remote.is_some(),
                        file,
                        caller: Some(caller.clone()),
                    }));
                }
            }
        }
    }
    Ok(Some(Document {
        map: merged,
        included,
        includes_filtered: resolver.rules.filtered,
    }))
}

fn merge(base: &mut Mapping, overlay: Mapping) {
    for (key, value) in overlay {
        match (base.get_mut(&key), value) {
            (Some(Value::Mapping(previous)), Value::Mapping(next)) => merge(previous, next),
            (_, value) => {
                base.insert(key, value);
            }
        }
    }
}

pub(super) fn expand_jobs(root: &mut Mapping) -> Result<()> {
    expand(root, false)
}
pub(super) fn expand(root: &mut Mapping, keep_declarations: bool) -> Result<()> {
    let mut cache = HashMap::new();
    let mut expanded_bytes = 0;
    for (key, value) in root.iter() {
        if value
            .as_mapping()
            .is_some_and(|m| m.contains_key("extends"))
        {
            let name = key.as_str().context("job name must be a string")?;
            resolve(root, name, &mut Vec::new(), &mut cache, &mut expanded_bytes)?;
        }
    }
    for (name, mut value) in cache {
        if keep_declarations && let Some(key) = root[&name].get("extends") {
            value.insert(Value::String("extends".into()), key.clone());
        }
        root.insert(Value::String(name), Value::Mapping(value));
    }
    if !keep_declarations {
        root.retain(|key, _| !key.as_str().is_some_and(|name| name.starts_with('.')));
    }
    Ok(())
}

fn resolve(
    root: &Mapping,
    name: &str,
    ancestors: &mut Vec<String>,
    cache: &mut HashMap<String, Mapping>,
    bytes: &mut usize,
) -> Result<Mapping> {
    ensure!(
        ancestors.len() <= 11 && !ancestors.iter().any(|n| n == name),
        "circular or too deeply nested extends at {name}"
    );
    if let Some(prior) = cache.get(name) {
        return Ok(prior.clone());
    }
    let mut own = root
        .get(name)
        .and_then(Value::as_mapping)
        .with_context(|| format!("unknown or invalid extends entry {name}"))?
        .clone();
    let Some(parents) = own.remove("extends") else {
        return Ok(own);
    };
    ancestors.push(name.to_owned());
    let parents = match parents {
        Value::Sequence(keys) => keys,
        key => vec![key],
    };
    ensure!(parents.len() <= 256, "too many parents for {name}");
    let mut result = Mapping::new();
    for parent in parents {
        let key = parent.as_str().context("extends requires a job name")?;
        merge(&mut result, resolve(root, key, ancestors, cache, bytes)?);
    }
    ancestors.pop();
    merge(&mut result, own);
    *bytes += yaml_serde::to_string(&result)?.len();
    ensure!(*bytes <= TOTAL_LIMIT * 2, "expanded jobs exceed 4 MiB");
    cache.insert(name.to_owned(), result.clone());
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remote_cache_options_follow_ce_validation() {
        let remote = "remote: https://example.com/file.yml";
        for value in [
            "true",
            "'1 day'",
            "'1 minute'",
            "null",
            "false",
            "''",
            "[]",
            "{}",
        ] {
            let yaml = format!("{remote}\ncache: {value}");
            assert!(matches!(
                include_source(yaml_serde::from_str(&yaml).unwrap()),
                Ok(Include::Remote(_))
            ));
        }
        for (include, value, expected) in [
            (
                "local: file.yml",
                "true",
                "can only be specified for remote includes",
            ),
            (remote, "123", "must be a boolean or a duration string"),
            (remote, "invalid", "contains an invalid duration"),
            (remote, "30 seconds", "duration must be at least 1 minute"),
        ] {
            let yaml = format!("{include}\ncache: {value}");
            let error = include_source(yaml_serde::from_str(&yaml).unwrap())
                .err()
                .unwrap();
            assert_eq!(
                error.to_string(),
                format!("include config cache {expected}")
            );
        }
    }

    #[test]
    fn gitlab_globs_handle_directories_and_literal_punctuation() {
        let pattern = wildcard("ci/**/*.yml").unwrap();
        assert!(pattern.is_match("ci/a.yml") && pattern.is_match("ci/nested/.a.yml"));
        assert!(
            !pattern.is_match("ci/aXyml") && !wildcard("ci/*.yml").unwrap().is_match("ci/n/a.yml")
        );
    }
    #[test]
    fn multiple_parents_merge_maps_and_replace_lists() {
        let mut root: Mapping = yaml_serde::from_str(".a: {variables: {X: '1', Y: '2'}, tags: [a]}\n.b: {variables: {Y: '3'}, tags: [b]}\ntest: {extends: [.a,.b], script: echo}").unwrap();
        expand_jobs(&mut root).unwrap();
        assert_eq!(root.len(), 1);
        assert_eq!(root["test"]["variables"]["X"], "1");
        assert_eq!(root["test"]["variables"]["Y"], "3");
        assert_eq!(root["test"]["tags"][0], "b");
    }
    #[test]
    fn invalid_template_graph_is_rejected() {
        for yaml in [
            "x: {extends: missing}",
            ".a: {extends: .b}\n.b: {extends: .a}",
        ] {
            let mut root = yaml_serde::from_str(yaml).unwrap();
            assert!(expand_jobs(&mut root).is_err());
        }
    }
}
