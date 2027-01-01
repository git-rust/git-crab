//! Runs the existing importers in dependency order against an offline target.
//! It never changes visibility, DNS or traffic.

mod checkpoint;
mod data;
mod grants;
mod proof;
mod source;
mod steps;

use crate::{
    Command, import_accounts, import_forks::ProjectMap, import_inventory, import_outcomes::Action,
    run_import,
};
use anyhow::{Context, Result, bail, ensure};
use checkpoint::Checkpoints;
use serde::Serialize;
use source::{ACCOUNTS, EXISTING_ACCOUNTS, Finding, Project, Source};
use sqlx::PgPool;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsString,
    fs,
    io::Write,
    path::PathBuf,
};
use steps::{Stage, Step, Subject};
use tempfile::TempDir;
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    /// Manifest written by plan-migration.
    #[arg(long)]
    manifest: PathBuf,
    /// SHA-256 of the manifest that you reviewed.
    #[arg(long)]
    approved_sha256: String,
    /// Snapshot directory that contains the files listed in the manifest.
    #[arg(long)]
    snapshot: PathBuf,
    /// Private frozen capture root for uploads prepared by prepare_migration_files.py.
    #[arg(long)]
    upload_metadata_root: Option<PathBuf>,
    /// Local account that owns imported top-level groups and applies their project imports.
    #[arg(long)]
    group_owner: Option<String>,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    /// Print the steps without opening the target.
    #[arg(long)]
    plan: bool,
    /// Check namespace IDs when importing all accounts before groups on an empty target.
    #[arg(long, requires = "plan")]
    check_namespace_ids: bool,
    /// Recheck a finished run without creating any checkpoints or importing missing data.
    #[arg(long, conflicts_with = "plan")]
    pub(crate) verify_only: bool,
    /// Finding of the plan or run that you resolved or accept, as CODE:SUBJECT. Repeat for each one.
    #[arg(long = "accept-finding", value_name = "CODE:SUBJECT")]
    accepted: Vec<String>,
    /// New private JSON file with the result of each step and the remaining work.
    #[arg(long, required_unless_present = "plan")]
    report: Option<PathBuf>,
}

impl Options {
    pub(crate) fn plan_only(&self) -> bool {
        self.plan
    }

    pub(crate) fn print_plan(&self, source: &Source) -> Result<()> {
        if self.check_namespace_ids {
            let report = source.namespace_ids()?;
            println!("{}", serde_json::to_string_pretty(&report)?);
            ensure!(report.compatible(), "namespace ID check did not pass");
        } else {
            println!("{}", serde_json::to_string_pretty(&steps::plan(source)?)?);
        }
        Ok(())
    }

    /// Check everything that needs no database, so that a mistake leaves the target untouched.
    pub(crate) async fn approve(&self) -> Result<Source> {
        let source = Source::read(&self.manifest, &self.approved_sha256, &self.snapshot).await?;
        if !self.plan && !self.verify_only {
            for project in source.projects.values() {
                let uploads = data::Data::Uploads;
                if uploads.planned(&source, project) {
                    let id = project.source_project;
                    let file = source.file(&format!("projects/{id}/{}", uploads.required()))?;
                    crate::v4::uploads::import::check_metadata(
                        id,
                        &file.path,
                        self.upload_metadata_root.as_deref(),
                    )?;
                }
            }
        }
        // Only the target knows which users of the snapshot it keeps blocked.
        self.check_member_decisions(&source, |_| true)?;
        if let Some(report) = &self.report {
            ensure!(
                !report.try_exists()?,
                "the report file already exists; choose a new name"
            );
        }
        Ok(source)
    }

    /// Check decisions about group members against the accounts that the target keeps blocked.
    /// This runs before the schema is prepared, so that a mistake still leaves it untouched.
    pub(crate) async fn check_target(&self, db: &PgPool, source: &Source) -> Result<()> {
        if self.member_decisions(source).next().is_none() {
            return Ok(());
        }
        let active = import_accounts::active_ids(&source.file(ACCOUNTS)?.path)?;
        let mut conn = db.acquire().await?;
        let blocked = import_accounts::attribution_only_ids(&mut conn, &source.instance).await?;
        self.check_member_decisions(source, |user| {
            !active.contains(&user) || blocked.contains(&user)
        })
    }

    /// Accepted findings that the plan does not list. Only a skipped group member can be one.
    fn member_decisions<'a>(&'a self, source: &'a Source) -> impl Iterator<Item = &'a String> {
        self.accepted
            .iter()
            .filter(|name| !source.findings.iter().any(|finding| finding.is(name)))
    }

    fn check_member_decisions(
        &self,
        source: &Source,
        excluded: impl Fn(i64) -> bool,
    ) -> Result<()> {
        let mut decisions = self.member_decisions(source).peekable();
        if decisions.peek().is_none() {
            return Ok(());
        }
        let members = grants::source_findings(source, excluded)?;
        for accepted in decisions {
            ensure!(
                members.iter().any(|finding| finding.is(accepted)),
                "the approved manifest has no finding {accepted}"
            );
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Progress {
    /// Completed by an earlier run and unchanged since.
    Resumed,
    Completed,
    Failed,
    Pending,
}

#[derive(Serialize)]
struct StepReport {
    #[serde(flatten)]
    step: Step,
    progress: Progress,
}

#[derive(Serialize)]
struct ProjectReport {
    source_project: i64,
    source_path: String,
    target_path: String,
    verified: bool,
    remaining: Vec<steps::Remaining>,
}

#[derive(Serialize)]
struct FindingReport {
    #[serde(flatten)]
    finding: Finding,
    accepted: bool,
}

#[derive(Serialize)]
struct Report {
    format_version: u32,
    manifest_sha256: String,
    /// An import may be verified but only a separate verification can authorize rehearsal.
    status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    ready_for_rehearsal: bool,
    steps: Vec<StepReport>,
    projects: Vec<ProjectReport>,
    findings: Vec<FindingReport>,
}

/// Run or resume the migration of a source that `Options::approve` returned.
pub(crate) async fn run(db: &PgPool, options: Options, source: Source) -> Result<()> {
    let report_path = options
        .report
        .as_deref()
        .context("name a new report file")?;
    if options.verify_only {
        ensure!(options.repos.is_dir(), "no migration storage to verify");
    } else {
        fs::create_dir_all(&options.repos)?;
    }
    let storage = options.repos.canonicalize()?;
    let scratch = tempfile::tempdir()?;
    let manifest = scratch.path().join("manifest.json");
    fs::write(&manifest, &source.manifest)?;
    let mut run = Run {
        verify_only: options.verify_only,
        checkpoints: Checkpoints::open(
            db,
            &source.instance,
            &source.manifest_sha256,
            &storage,
            options.verify_only,
        )
        .await?,
        db,
        source: &source,
        storage,
        manifest,
        group_owner: options.group_owner.as_deref(),
        upload_metadata_root: options.upload_metadata_root.as_deref(),
        accepted: &options.accepted,
        scratch,
        progress: steps::order(&source)
            .into_iter()
            .map(|step| StepReport {
                step,
                progress: Progress::Pending,
            })
            .collect(),
        verified: BTreeSet::new(),
        group_findings: Vec::new(),
    };
    let result = run.execute().await;
    let report = run.report(result.as_ref().err());
    let mut content = serde_json::to_vec_pretty(&report)?;
    content.push(b'\n');
    crate::migration_plan::write_private(report_path, &content)?;
    println!("Migration status: {}", report.status);
    result?;
    ensure!(
        !options.verify_only || report.ready_for_rehearsal,
        "migration still has unresolved findings or remaining work"
    );
    Ok(())
}

struct Run<'a> {
    verify_only: bool,
    db: &'a PgPool,
    source: &'a Source,
    checkpoints: Checkpoints<'a>,
    storage: PathBuf,
    manifest: PathBuf,
    group_owner: Option<&'a str>,
    upload_metadata_root: Option<&'a std::path::Path>,
    accepted: &'a [String],
    /// The approved manifest and identity maps generated from it.
    scratch: TempDir,
    progress: Vec<StepReport>,
    verified: BTreeSet<i64>,
    group_findings: Vec<Finding>,
}

/// Command-line arguments of an importer. Reusing its interface keeps its validation.
struct Arguments(Vec<OsString>);

impl Arguments {
    fn new(command: &str) -> Self {
        Self(vec!["gitcrab".into(), command.into()])
    }

    fn option(mut self, name: &str, value: impl Into<OsString>) -> Self {
        self.0.push(name.into());
        self.0.push(value.into());
        self
    }

    fn flag(mut self, name: &str) -> Self {
        self.0.push(name.into());
        self
    }

    fn parse(self) -> Result<Command> {
        Command::from_arguments(self.0)
    }
}

/// What a finished stage leaves for its checkpoint.
struct Finished {
    input_sha256: String,
    result_sha256: Option<String>,
}

impl Run<'_> {
    async fn execute(&mut self) -> Result<()> {
        self.check_resume().await?;
        self.check_routes().await?;
        // Never start writing a partially validated batch. Each importer also
        // rechecks its inputs immediately before consuming them.
        for report in &self.progress {
            if self.checkpoints.get(report.step).is_none() {
                ensure!(
                    !self.verify_only,
                    "missing checkpoint for {} {}",
                    report.step.subject.key(),
                    report.step.stage.name()
                );
                self.input(report.step)?;
            }
        }
        for index in 0..self.progress.len() {
            let step = self.progress[index].step;
            if self.checkpoints.get(step).is_some() {
                self.progress[index].progress = Progress::Resumed;
                continue;
            }
            let name = format!("{} {}", step.subject.key(), step.stage.name());
            println!("Running {name}");
            match self.stage(step).await {
                Ok(done) => {
                    self.checkpoints
                        .complete(step, done.input_sha256, done.result_sha256)
                        .await?;
                    self.progress[index].progress = Progress::Completed;
                }
                Err(error) => {
                    self.progress[index].progress = Progress::Failed;
                    return Err(error.context(format!("{name} failed; fix the cause and resume")));
                }
            }
        }
        for project in self.source.projects.values() {
            self.alias(project, false).await?;
            self.verify(project).await.with_context(|| {
                format!("verification of project {} failed", project.source_project)
            })?;
            self.verified.insert(project.source_project);
        }
        if self
            .progress
            .iter()
            .any(|row| matches!(row.progress, Progress::Completed))
        {
            self.check_results().await?;
            self.check_grants().await?;
        }
        Ok(())
    }

    /// Refuse to build on files or rows that changed after their stage finished.
    async fn check_resume(&mut self) -> Result<()> {
        for report in &self.progress {
            let Some(done) = self.checkpoints.get(report.step) else {
                continue;
            };
            let input = self.input(report.step)?;
            ensure!(
                done.input_sha256 == input,
                "the input of {} {} changed since it was imported",
                report.step.subject.key(),
                report.step.stage.name()
            );
        }
        for project in self.source.projects.values() {
            let step = Step {
                subject: Subject::Project(project.source_project),
                stage: Stage::Repository,
            };
            if let Some(done) = self.checkpoints.get(step) {
                let snapshot = done
                    .result_sha256
                    .as_deref()
                    .context("repository checkpoint has no snapshot digest")?;
                self.check_repository(project, snapshot).await?;
                self.alias(project, false).await?;
                self.check_drift(project).await?;
            }
            let step = Step {
                stage: Stage::Fork,
                ..step
            };
            if self.checkpoints.get(step).is_some() {
                self.check_fork(project).await?;
            }
        }
        self.check_results().await?;
        self.check_grants().await
    }

    async fn check_results(&self) -> Result<()> {
        for report in &self.progress {
            let step = report.step;
            let Some(done) = self.checkpoints.get(step) else {
                continue;
            };
            let current = match (step.subject, step.stage) {
                (Subject::Instance, Stage::Accounts) => self.accounts_digest().await?,
                (Subject::Project(id), Stage::Data(data)) => {
                    self.data_result(self.project(id)?, data).await?
                }
                _ => continue,
            };
            ensure!(
                done.result_sha256.as_ref() == Some(&current),
                "{} {} changed since import",
                step.subject.key(),
                step.stage.name()
            );
        }
        Ok(())
    }

    async fn accounts_digest(&self) -> Result<String> {
        let users = (self.account_map().await?, self.attribution_only().await?);
        Ok(crate::migration_plan::sha256(&serde_json::to_vec(&users)?))
    }

    async fn check_grants(&mut self) -> Result<()> {
        let check = grants::Check {
            db: self.db,
            source: self.source,
            users: &self.access_map().await?,
            group_owner: self.group_owner,
        };
        self.group_findings = check
            .run(|step| self.checkpoints.get(step).is_some())
            .await?;
        Ok(())
    }

    /// Compare the live link and its receipt with the manifest.
    async fn check_fork(&self, project: &Project) -> Result<()> {
        let linked: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM gitlab_fork_imports i
                JOIN project_forks f USING (project_id,parent_id)
                JOIN forge_projects c ON c.id=f.project_id JOIN forge_projects p ON p.id=f.parent_id
             WHERE i.source_child=$1 AND i.source_parent=$2 AND c.api_id=$1 AND p.api_id=$2)",
        )
        .bind(project.source_project)
        .bind(project.forked_from)
        .fetch_one(self.db)
        .await?;
        ensure!(
            linked,
            "the fork link of project {} was changed or removed on the target since the import; \
             restore it or start again on a clean target",
            project.source_project
        );
        Ok(())
    }

    async fn check_repository(&self, project: &Project, snapshot: &str) -> Result<()> {
        let command = self
            .repository(project)?
            .flag("--verify-target")
            .option("--expect-snapshot", snapshot)
            .parse()?;
        run_import(self.db, command).await.with_context(|| {
            format!(
                "the repository of project {} changed since it was imported",
                project.source_project
            )
        })
    }

    /// Records may still be absent. Edited or deleted ones mean that somebody used the target.
    async fn check_drift(&self, project: &Project) -> Result<()> {
        let id = project.source_project;
        let users = self.users().await?;
        let projects = ProjectMap::read(&self.project_map()?)?;
        let source = import_inventory::strict::Source {
            directory: &self.project_tree(id)?.path,
            project: id,
            users: &users,
            projects: Some(&projects),
            external_diffs: None,
            version_inventory: project.version_inventory().is_some(),
        };
        let mut conn = self.db.acquire().await?;
        let target: Uuid =
            sqlx::query_scalar("SELECT id FROM forge_projects WHERE api_id=$1 AND ready")
                .bind(id)
                .fetch_optional(&mut *conn)
                .await?
                .with_context(|| format!("imported project {id} is gone"))?;
        let ledger = source.reconcile(&mut conn, target).await?;
        for (object, summary) in ledger.summaries() {
            for action in [Action::Changed, Action::LocallyDeleted] {
                let count: usize = summary
                    .outcomes
                    .get(&action)
                    .map_or(0, |reasons| reasons.values().sum());
                ensure!(
                    count == 0,
                    "{count} {object:?} records of project {id} are {action:?} on the target since \
                     the import; restore them or start again on a clean target"
                );
            }
        }
        Ok(())
    }

    fn project(&self, id: i64) -> Result<&Project> {
        self.source
            .projects
            .get(&id)
            .with_context(|| format!("project {id} is not in the manifest"))
    }

    /// Digest of everything a step reads from the snapshot, verified against the manifest.
    fn input(&self, step: Step) -> Result<String> {
        let input = match (step.subject, step.stage) {
            (Subject::Instance, _) => return self.source.accounts(),
            (Subject::Group(id), _) => self.source.directory(&format!("groups/{id}"))?,
            (Subject::Project(id), Stage::Repository) => {
                let project = self.project(id)?;
                let bundle = self.source.file(&format!("projects/{id}/project.bundle"))?;
                let mut digests = vec![bundle.sha256];
                for (_, input) in self.protection(project)? {
                    digests.push(input.sha256);
                }
                return Ok(crate::migration_plan::sha256(digests.concat().as_bytes()));
            }
            // The manifest itself describes the fork network.
            (Subject::Project(_), Stage::Fork) => return Ok(self.source.manifest_sha256.clone()),
            (Subject::Project(id), Stage::Data(data)) => return self.data_digest(id, data),
            (Subject::Project(id), stage) => self.source.file(&steps::relation(id, stage))?,
        };
        Ok(input.sha256)
    }

    async fn stage(&self, step: Step) -> Result<Finished> {
        let input_sha256 = self.input(step)?;
        let result_sha256 = match step.subject {
            Subject::Instance => {
                self.accounts().await?;
                Some(self.accounts_digest().await?)
            }
            Subject::Group(id) => {
                self.groups(id).await?;
                None
            }
            Subject::Project(id) if step.stage == Stage::Repository => {
                let project = self.project(id)?;
                let digest = self.import_repository(project).await?;
                self.alias(project, true).await?;
                Some(digest)
            }
            Subject::Project(id) => {
                let project = self.project(id)?;
                let command = match step.stage {
                    Stage::Fork => self.fork(project)?,
                    Stage::Data(data) => {
                        self.private_target(project).await?;
                        self.import_data(project, data).await?;
                        return Ok(Finished {
                            input_sha256,
                            result_sha256: Some(self.data_result(project, data).await?),
                        });
                    }
                    stage => self.relation(project, stage).await?,
                };
                run_import(self.db, command.parse()?).await?;
                None
            }
        };
        Ok(Finished {
            input_sha256,
            result_sha256,
        })
    }

    async fn accounts(&self) -> Result<()> {
        let mut command = Arguments::new("import-accounts")
            .option("--source-instance", &self.source.instance)
            .option("--source", self.source.file(ACCOUNTS)?.path);
        if self.source.has(EXISTING_ACCOUNTS) {
            let existing = self.source.file(EXISTING_ACCOUNTS)?;
            command = command.option("--existing", existing.path);
        }
        run_import(self.db, command.parse()?).await?;
        // A restricted author cannot own a namespace.
        let accounts = self.access_map().await?;
        for row in self.source.namespaces.values() {
            let Some(owner) = row.owner_id else { continue };
            let local = accounts.get(&owner);
            ensure!(
                local.is_some() && local == row.target_path.as_ref(),
                "the personal namespace of source user {owner} is not mapped to that user's active account; \
                 set its target_path in the inventory or transfer its projects before the freeze"
            );
        }
        Ok(())
    }

    async fn groups(&self, root: i64) -> Result<()> {
        let path = self
            .source
            .namespaces
            .get(&root)
            .and_then(|row| row.target_path.clone())
            .context("group has no target path")?;
        let owner = self
            .group_owner
            .context("the manifest contains groups; name their owner with --group-owner")?;
        let source = self.source.directory(&format!("groups/{root}"))?;
        let command = Arguments::new("import-groups")
            .option("--owner", owner)
            .option("--source", source.path)
            .option("--source-root", root.to_string())
            .option("--path", path)
            .option("--users", self.users().await?);
        run_import(self.db, command.parse()?).await?;
        self.check_group_paths().await
    }

    /// The group importer can rename only the root, so compare every nested path with the manifest.
    async fn check_group_paths(&self) -> Result<()> {
        let imported: Vec<(i64, String)> = sqlx::query_as(
            "SELECT g.source_group,n.full_path FROM gitlab_group_nodes g
             JOIN namespaces n ON n.id=g.namespace_id",
        )
        .fetch_all(self.db)
        .await?;
        for (id, path) in imported {
            if let Some(row) = self.source.namespaces.get(&id) {
                ensure!(
                    row.target_path.as_ref() == Some(&path),
                    "group {id} was imported as {path}, which differs from its target_path"
                );
            }
        }
        Ok(())
    }

    fn protection(&self, project: &Project) -> Result<Vec<(&'static str, source::Input)>> {
        let mut files = Vec::new();
        for (kind, file) in steps::PROTECTION {
            let path = format!("projects/{}/{file}", project.source_project);
            if self.source.has(&path) {
                let input = self.source.file(&path)?;
                self.source.check_rows(project, kind, &input.path)?;
                files.push((kind, input));
            }
        }
        Ok(files)
    }

    fn repository(&self, project: &Project) -> Result<Arguments> {
        let (owner, name) = project.route()?;
        let mut args = Arguments::new("import-repository")
            .option("--owner", owner)
            .option("--name", name)
            .option("--repos", &self.storage)
            .option("--preserve-source-instance", &self.source.instance)
            .option(
                "--preserve-source-project-id",
                project.source_project.to_string(),
            );
        let files = self.protection(project)?;
        if !files.is_empty() {
            args = args.option("--source-project", project.source_project.to_string());
            for (kind, input) in files {
                args = args.option(&format!("--{}", kind.replace('_', "-")), input.path);
            }
        }
        Ok(args)
    }

    /// Preview first, so that the real import is pinned to the refs that were checked.
    async fn import_repository(&self, project: &Project) -> Result<String> {
        let bundle = format!("projects/{}/project.bundle", project.source_project);
        let bundle = self.source.file(&bundle)?.path;
        let command =
            || Ok::<_, anyhow::Error>(self.repository(project)?.option("--source", &bundle));
        let Command::ImportRepository(preview) = command()?.flag("--dry-run").parse()? else {
            bail!("unexpected repository import command");
        };
        let snapshot = crate::import::preview(self.db, preview).await?;
        let import = command()?.option("--expect-snapshot", &snapshot).parse()?;
        run_import(self.db, import).await?;
        Ok(snapshot)
    }

    fn fork(&self, project: &Project) -> Result<Arguments> {
        let parent = project.forked_from.context("project is not a fork")?;
        let path = self.scratch.path().join("forks.ndjson");
        let row = serde_json::json!({
            "id": project.source_project, "forked_from_project": {"id": parent},
        });
        fs::write(&path, format!("{row}\n"))?;
        Ok(Arguments::new("import-forks")
            .option("--actor", self.owner(project)?)
            .option("--source", path)
            .option("--projects", self.project_map()?))
    }

    async fn relation(&self, project: &Project, stage: Stage) -> Result<Arguments> {
        let name = format!("import-{}", stage.name().replace('_', "-"));
        let (owner, project_name) = project.route()?;
        let id = project.source_project;
        let mut command = Arguments::new(&name)
            .option("--owner", owner)
            .option("--name", project_name)
            .option("--source-project", id.to_string())
            .option(
                "--source",
                self.source.file(&steps::relation(id, stage))?.path,
            );
        if !matches!(stage, Stage::Labels | Stage::Milestones) {
            command = command.option("--users", self.users().await?);
        }
        if matches!(stage, Stage::Releases | Stage::MergeRequests) {
            command = command.option("--repos", &self.storage);
        }
        if stage == Stage::Issues {
            command = command.flag("--include-confidential");
        }
        if stage == Stage::MergeRequests {
            command = command
                .option("--actor", self.owner(project)?)
                .option("--projects", self.project_map()?);
        }
        Ok(command)
    }

    /// Compare the project with the manifest record by record and require private visibility.
    async fn verify(&self, project: &Project) -> Result<()> {
        let (owner, name) = project.route()?;
        if self.source.planned_parent(project).is_some() {
            self.check_fork(project).await?;
        }
        let tree = self.project_tree(project.source_project)?;
        let mut command = Arguments::new("audit-project-export")
            .option("--owner", owner)
            .option("--name", name)
            .option("--source-project", project.source_project.to_string())
            .option("--source", tree.path)
            .option("--users", self.users().await?)
            .option("--projects", self.project_map()?)
            .option("--manifest", &self.manifest);
        if let Some(api) = self.project_api(project.source_project)? {
            command = command.option("--project-api", api);
        }
        run_import(self.db, command.parse()?).await
    }

    fn owner<'b>(&'b self, project: &'b Project) -> Result<&'b str> {
        steps::owner(self.source, project, self.group_owner)
    }

    /// The local account of each source user, including those who receive no access.
    async fn account_map(&self) -> Result<BTreeMap<i64, String>> {
        let rows: Vec<(i64, String)> = sqlx::query_as(
            "SELECT source_user,username FROM gitlab_account_imports
             WHERE source_instance=$1 ORDER BY source_user",
        )
        .bind(&self.source.instance)
        .fetch_all(self.db)
        .await?;
        Ok(rows.into_iter().collect())
    }

    async fn attribution_only(&self) -> Result<BTreeSet<i64>> {
        let mut conn = self.db.acquire().await?;
        import_accounts::attribution_only_ids(&mut conn, &self.source.instance).await
    }

    /// Accounts that may receive access.
    async fn access_map(&self) -> Result<BTreeMap<i64, String>> {
        let blocked = self.attribution_only().await?;
        let mut accounts = self.account_map().await?;
        accounts.retain(|id, _| !blocked.contains(id));
        Ok(accounts)
    }

    /// All authors. The importers that grant access leave the restricted ones out.
    async fn users(&self) -> Result<PathBuf> {
        self.write_map("users.tsv", self.account_map().await?.into_iter())
    }

    fn project_map(&self) -> Result<PathBuf> {
        let rows = self.source.projects.values();
        self.write_map(
            "projects.tsv",
            rows.map(|row| (row.source_project, row.target_path.clone())),
        )
    }

    fn write_map(&self, name: &str, rows: impl Iterator<Item = (i64, String)>) -> Result<PathBuf> {
        let path = self.scratch.path().join(name);
        let mut file = fs::File::create(&path)?;
        for (id, local) in rows {
            writeln!(file, "{id}\t{local}")?;
        }
        Ok(path)
    }

    fn report(&mut self, error: Option<&anyhow::Error>) -> Report {
        let projects: Vec<_> = self
            .source
            .projects
            .values()
            .map(|project| ProjectReport {
                source_project: project.source_project,
                source_path: project.path.clone(),
                target_path: project.target_path.clone(),
                verified: self.verified.contains(&project.source_project),
                remaining: steps::remaining(self.source, project),
            })
            .collect();
        let findings: Vec<_> = self
            .source
            .findings
            .iter()
            .chain(&self.group_findings)
            .map(|finding| FindingReport {
                finding: finding.clone(),
                accepted: self.accepted.iter().any(|accepted| finding.is(accepted)),
            })
            .collect();
        let status = if error.is_some() {
            "incomplete"
        } else if projects.iter().all(|project| project.remaining.is_empty())
            && findings.iter().all(|finding| finding.accepted)
        {
            "verified"
        } else {
            "verified_with_remaining_work"
        };
        Report {
            format_version: 1,
            manifest_sha256: self.source.manifest_sha256.clone(),
            status,
            ready_for_rehearsal: self.verify_only && status == "verified",
            error: error.map(|error| format!("{error:#}")),
            steps: std::mem::take(&mut self.progress),
            projects,
            findings,
        }
    }
}
