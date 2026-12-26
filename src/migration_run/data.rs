//! Project inputs outside the ordinary project relation files. Paths and commands
//! are fixed here so a manifest cannot supply command-line arguments.
use super::{Arguments, Command, Project, Run, Source, run_import, source::Input};
use crate::migration_plan::Support;
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{fs, path::PathBuf};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Data {
    ProjectPolicies,
    DeployKeys,
    ProtectedBranches,
    Wiki,
    LfsObjects,
    Uploads,
    SecureFiles,
    GenericPackages,
    NpmPackages,
    Snippets,
    CiVariables,
    PipelineSchedules,
    Pipelines,
    ContainerRepositories,
}

impl Data {
    pub const BEFORE_DISCUSSIONS: &[Self] = &[
        Self::ProjectPolicies,
        Self::DeployKeys,
        Self::ProtectedBranches,
        Self::LfsObjects,
        Self::Uploads,
        Self::SecureFiles,
        Self::GenericPackages,
        Self::NpmPackages,
        Self::Wiki,
        Self::Snippets,
        Self::ContainerRepositories,
    ];
    pub const AFTER_DISCUSSIONS: &[Self] =
        &[Self::CiVariables, Self::PipelineSchedules, Self::Pipelines];
    pub fn all() -> impl Iterator<Item = Self> {
        Self::BEFORE_DISCUSSIONS
            .iter()
            .chain(Self::AFTER_DISCUSSIONS)
            .copied()
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::ProjectPolicies => "project_policies",
            Self::DeployKeys => "deploy_keys",
            Self::ProtectedBranches => "protected_branches",
            Self::Wiki => "wiki",
            Self::LfsObjects => "lfs_objects",
            Self::Uploads => "uploads",
            Self::SecureFiles => "secure_files",
            Self::GenericPackages => "generic_packages",
            Self::NpmPackages => "npm_packages",
            Self::Snippets => "snippets",
            Self::CiVariables => "ci_variables",
            Self::PipelineSchedules => "pipeline_schedules",
            Self::Pipelines => "pipelines",
            Self::ContainerRepositories => "container_repositories",
        }
    }

    // A trailing slash denotes an entire, exactly enumerated directory.
    pub fn required(self) -> &'static str {
        match self {
            Self::ProjectPolicies => "tree/",
            Self::DeployKeys => "deploy-keys.ndjson",
            Self::ProtectedBranches => "protected-branches-full.ndjson",
            Self::Wiki => "project.wiki.bundle",
            Self::LfsObjects => "lfs/",
            Self::Uploads => "uploads.ndjson",
            Self::SecureFiles => "secure-files.json",
            Self::GenericPackages => "generic.ndjson",
            Self::NpmPackages => "npm.ndjson",
            Self::Snippets => "snippets.ndjson",
            Self::CiVariables => "ci-variables.json",
            Self::PipelineSchedules => "schedules.ndjson",
            Self::Pipelines => "ci-history.ndjson",
            Self::ContainerRepositories => "registry-repositories.ndjson",
        }
    }
    fn companion(self) -> Option<&'static str> {
        match self {
            Self::Wiki => Some("tree/project_feature.ndjson"),
            Self::Uploads => Some("uploads/"),
            Self::SecureFiles => Some("secure/"),
            Self::GenericPackages => Some("generic-files/"),
            Self::NpmPackages => Some("npm-files/"),
            Self::Snippets => Some("snippets/"),
            Self::Pipelines => Some("ci-history-files/"),
            Self::ContainerRepositories => Some("tree/"),
            _ => None,
        }
    }
    fn optional(self) -> Option<&'static str> {
        match self {
            Self::ProjectPolicies => Some("project.json"),
            Self::Pipelines => Some("pipeline-variables.json"),
            _ => None,
        }
    }

    pub fn planned(self, source: &Source, project: &Project) -> bool {
        let id = project.source_project;
        let present = |name: &str| source.has(&format!("projects/{id}/{name}"));
        if !matches!(
            project.support.get(self.name()),
            Some(Support::Supported | Support::NeedsAction)
        ) {
            return false;
        }
        match self {
            Self::ProjectPolicies => true,
            Self::LfsObjects => source.has_directory(&format!("projects/{id}/lfs")),
            _ => present(self.required()),
        }
    }
}

struct Inputs {
    primary: Input,
    companion: Option<Input>,
    optional: Option<Input>,
}

impl Inputs {
    fn companion(&self) -> Result<&PathBuf> {
        Ok(&self
            .companion
            .as_ref()
            .context("missing companion input")?
            .path)
    }
    fn digest(&self) -> String {
        let mut hash = Sha256::new();
        for input in [
            Some(&self.primary),
            self.companion.as_ref(),
            self.optional.as_ref(),
        ] {
            if let Some(input) = input {
                hash.update(input.sha256.as_bytes())
            }
            hash.update([0]);
        }
        format!("{:x}", hash.finalize())
    }
}
impl Run<'_> {
    fn inputs(&self, id: i64, data: Data) -> Result<Inputs> {
        let read = |name: &str| {
            let path = format!("projects/{id}/{name}");
            if let Some(directory) = path.strip_suffix('/') {
                if name == "tree/" {
                    return self.project_tree(id);
                }
                // A history export with no artifacts still needs a directory. Never
                // point the importer at an unlisted directory in the snapshot.
                if name == "ci-history-files/" && !self.source.has_directory(directory) {
                    return self.empty_input();
                }
                self.source.directory(directory)
            } else {
                self.source.file(&path)
            }
        };
        Ok(Inputs {
            primary: read(data.required())?,
            companion: data.companion().map(read).transpose()?,
            optional: data
                .optional()
                .filter(|name| self.source.has(&format!("projects/{id}/{name}")))
                .map(read)
                .transpose()?,
        })
    }

    fn empty_input(&self) -> Result<Input> {
        let path = self.scratch.path().join("empty");
        fs::create_dir_all(&path)?;
        Ok(Input {
            path,
            sha256: crate::migration_plan::sha256(&[]),
        })
    }

    pub(super) fn project_tree(&self, id: i64) -> Result<Input> {
        let name = super::steps::tree(id);
        if self.source.has_directory(&name) {
            self.source.directory(&name)
        } else {
            self.empty_input()
        }
    }

    pub(super) fn data_digest(&self, id: i64, data: Data) -> Result<String> {
        let inputs = self.inputs(id, data)?;
        if data.required().ends_with(".ndjson") {
            self.source
                .check_rows(self.project(id)?, data.name(), &inputs.primary.path)?;
        }
        if data == Data::ProtectedBranches {
            ensure!(
                self.source
                    .has(&format!("projects/{id}/protected-branches.ndjson")),
                "branch exceptions require a role-only baseline"
            );
        }
        if matches!(data, Data::CiVariables | Data::PipelineSchedules) {
            use std::os::unix::fs::PermissionsExt;
            ensure!(
                fs::metadata(&inputs.primary.path)?.permissions().mode() & 0o077 == 0,
                "CI variables and schedules must be private"
            );
        }
        Ok(inputs.digest())
    }

    pub(super) fn project_api(&self, id: i64) -> Result<Option<PathBuf>> {
        let path = format!("projects/{id}/project.json");
        self.source
            .has(&path)
            .then(|| self.source.file(&path).map(|file| file.path))
            .transpose()
    }

    pub(super) async fn import_data(&self, project: &Project, data: Data) -> Result<()> {
        let id = project.source_project;
        let inputs = self.inputs(id, data)?;
        let (owner, name) = project.route()?;
        let command = |cmd: &str| {
            Arguments::new(cmd)
                .option("--owner", owner)
                .option("--name", name)
        };
        let source = &inputs.primary.path;
        let scoped = |cmd: &str| {
            command(cmd)
                .option("--source-instance", &self.source.instance)
                .option("--source-project", id.to_string())
        };
        let target = |cmd: &str| scoped(cmd).option("--repos", &self.storage);
        let args = match data {
            Data::ProjectPolicies => {
                let mut args = command("import-project-policies")
                    .option("--source-project", id.to_string())
                    .option("--source", source);
                if let Some(api) = inputs.optional {
                    args = args.option("--project-api", api.path);
                }
                args
            }
            Data::ContainerRepositories => command("import-project-policies")
                .option("--source-project", id.to_string())
                .option("--source", inputs.companion()?)
                .option("--registry-repositories", source),
            Data::DeployKeys => scoped("import-deploy-keys").option("--source", source),
            Data::ProtectedBranches => {
                target("import-protected-branches").option("--source", source)
            }
            Data::Wiki => command("import-wiki")
                .option("--repos", &self.storage)
                .option("--source", source)
                .option("--feature", inputs.companion()?),
            Data::LfsObjects => command("import-lfs")
                .option("--repos", &self.storage)
                .option("--source", source),
            Data::Uploads => {
                let mut args = command("import-uploads")
                    .option("--source-project", id.to_string())
                    .option("--metadata", source)
                    .option("--source", inputs.companion()?)
                    .option("--users", self.users().await?);
                if let Some(root) = self.upload_metadata_root {
                    args = args.option("--upload-metadata-root", root);
                }
                args
            }
            Data::SecureFiles => target("import-secure-files")
                .option("--source", source)
                .option("--files", inputs.companion()?),
            Data::GenericPackages | Data::NpmPackages => {
                let cmd = if data == Data::GenericPackages {
                    "import-generic-packages"
                } else {
                    "import-npm-packages"
                };
                target(cmd)
                    .option("--source", source)
                    .option("--files", inputs.companion()?)
                    .option("--users", self.users().await?)
            }
            Data::Snippets => return self.snippets(project, &inputs).await,
            Data::CiVariables => {
                let Command::ImportCiVariables(options) = target("import-ci-variables").parse()?
                else {
                    anyhow::bail!("expected CI variables")
                };
                use crate::v4::ci_variables::import;
                let file = fs::File::open(source)?;
                return import::import_from(self.db, options, file).await;
            }
            Data::PipelineSchedules => target("import-ci-schedules")
                .option("--source", source)
                .option("--users", self.users().await?)
                .flag("--preserve-source-ids"),
            Data::Pipelines => {
                let mut args = target("import-ci-history")
                    .option("--source", source)
                    .option("--files", inputs.companion()?)
                    .flag("--preserve-source-ids");
                if let Some(variables) = inputs.optional {
                    args = args.option("--variables-snapshot", variables.path);
                }
                args
            }
        };
        run_import(self.db, args.parse()?).await
    }

    async fn snippets(&self, project: &Project, inputs: &Inputs) -> Result<()> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Snippet {
            id: i64,
            project_id: i64,
            author_id: i64,
            title: String,
            description: Option<String>,
            visibility: String,
            created_at: String,
            updated_at: String,
        }
        let users = self.account_map().await?;
        let mut batch = std::collections::BTreeMap::new();
        crate::import_export::read_rows(&inputs.primary.path, |line, _| {
            let row: Snippet = serde_json::from_slice(line)?;
            ensure!(
                row.id > 0
                    && row.project_id == project.source_project
                    && row.visibility == "private",
                "expected a private snippet in this project"
            );
            let bundle = inputs.companion()?.join(format!("{}.bundle", row.id));
            ensure!(bundle.is_file(), "missing snippet bundle");
            let mut args = Arguments::new("import-snippet")
                .option("--id", row.id.to_string())
                .option("--project", &project.target_path)
                .option(
                    "--owner",
                    users
                        .get(&row.author_id)
                        .context("unmapped snippet author")?,
                )
                .option("--repos", &self.storage)
                .option("--source", bundle)
                .option("--title", row.title)
                .option("--visibility", row.visibility)
                .option("--created-at", row.created_at)
                .option("--updated-at", row.updated_at);
            if let Some(description) = row.description {
                args = args.option("--description", description);
            }
            ensure!(
                batch.insert(row.id, args.parse()?).is_none(),
                "duplicate snippet"
            );
            Ok(())
        })?;
        for command in batch.into_values() {
            run_import(self.db, command).await?;
        }
        Ok(())
    }
}
