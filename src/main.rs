mod access;
mod access_deploy;
mod backup;
mod ci;
mod commit_identity;
mod container_registry;
mod cutover;
mod default_branch;
mod diff_position;
mod discussion_policy;
mod git_http;
mod health;
mod help;
mod import;
mod import_accounts;
mod import_ci_history;
mod import_deploy_keys;
mod import_export;
mod import_forks;
mod import_groups;
mod import_identities;
mod import_inventory;
mod import_issues;
mod import_labels;
mod import_members;
mod import_merge_settings;
mod import_milestones;
mod import_outcomes;
mod import_project_policies;
mod import_reviews;
mod import_ssh_keys;
mod issue_closures;
mod lfs;
mod membership;
mod merge_method;
mod migration_plan;
mod migration_run;
mod namespaces;
mod navigation;
mod oauth;
mod package_policy;
mod preview;
mod profile_settings;
mod project_contribution;
mod projects;
mod protection;
mod push_access;
mod push_events;
mod repository;
mod review_sources;
mod reviews;
mod schema;
mod sessions;
mod squash;
mod ssh;
mod ssh_keys;
mod stock_ce_assets;
mod v4;
mod web;

use anyhow::{Context, Result};
use axum::{
    Router,
    routing::{get, post, put},
};
use clap::{Parser, Subcommand};
use sqlx::{PgPool, postgres::PgPoolOptions};
use std::{net::SocketAddr, path::PathBuf, sync::Arc};
use tokio::sync::Semaphore;

#[derive(Parser)]
#[command(version, about = "GitCrab - self-hosted Git server")]
struct Args {
    #[arg(long, env = "DATABASE_URL", hide_env_values = true)]
    database_url: Option<String>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Freeze, validate or explicitly resume an isolated instance.
    Cutover(cutover::Options),
    /// Inspect maintenance and durable freeze state, even during a restore.
    WorkerStatus,
    /// Create an account and print its new token once.
    CreateUser { username: String },
    /// Grant instance administration to an existing account. Requires operator database access.
    GrantInstanceAdmin { username: String },
    /// Revoke instance administration without changing group or project roles.
    RevokeInstanceAdmin { username: String },
    /// Set the browser password from standard input and revoke existing sessions.
    SetPassword { username: String },
    /// Show pending browser registrations and their email addresses.
    ListRegistrations,
    /// Activate a pending web registration after reviewing its real owner.
    ApproveRegistration { username: String },
    /// Remove a pending web registration.
    RejectRegistration { username: String },
    /// Bind the trusted primary email address used for browser sign-in.
    SetPrimaryEmail { username: String, email: String },
    /// Select the address recorded in new web and API commits for this account.
    SetCommitEmail {
        username: String,
        #[arg(value_enum)]
        email: commit_identity::Email,
    },
    /// Remove expired direct and group memberships in bounded transactions.
    ExpireMembers,
    /// Replace an account's token and print its new token once.
    RotateToken { username: String },
    /// Re-encrypt stored CI and webhook secrets with a fresh key while GitCrab is stopped.
    RotateCiVariableKey {
        #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
        repos: PathBuf,
        /// Continue a previous rotation without generating another key.
        #[arg(long)]
        resume: bool,
    },
    /// Copy branches, tags and history from a local bare repository or GitLab project.bundle.
    ImportRepository(import::RepositoryOptions),
    /// Provision local profiles and emit a reusable GitLab membership mapping.
    ImportAccounts(import_accounts::Options),
    /// Restore public GitLab account SSH keys with their original scope and expiry.
    ImportSshKeys(import_ssh_keys::Options),
    /// Restore the GitLab deploy-key attachments of a ready project.
    ImportDeployKeys(import_deploy_keys::DeployKeyOptions),
    /// Restore project webhooks from a mapped GitLab snapshot.
    ImportProjectWebhooks(v4::webhooks::import::Options),
    /// Import protected-branch deploy-key exceptions from a GitLab database snapshot.
    ImportProtectedBranches(protection::import_deploy_rules::ProtectedBranchOptions),
    /// Restore a project wiki bundle and its visibility from a GitLab CE project export.
    ImportWiki(v4::wiki::import::Options),
    /// Restore a GitLab CE snippet bundle and its metadata for a mapped author.
    ImportSnippet(v4::snippets::import::Options),
    /// Restore the uploads/ directory from an extracted CE project export.
    ImportUploads(v4::uploads::import::Options),
    /// Copy reachable LFS files from a project cache or a local GitLab object store.
    ImportLfs(lfs::import::Options),
    /// Import a GitLab group export's private namespace tree and creation policies.
    ImportGroups(import_groups::Options),
    /// Restore explicitly mapped fork relationships from GitLab v4 project records.
    ImportForks(import_forks::Options),
    /// Import directly assigned, explicitly mapped roles from a GitLab project export.
    ImportProjectMembers(import_members::ProjectOptions),
    /// Import squash and resolved-discussion settings from a local GitLab project JSON.
    ImportMergeSettings(import_merge_settings::MergeSettingsOptions),
    /// Import and audit the package registry and CI pipeline override settings from an extracted CE export.
    ImportProjectPolicies(import_project_policies::ProjectPolicyOptions),
    /// Restore scoped CI variable values from a GitLab project snapshot on stdin.
    ImportCiVariables(v4::ci_variables::import::Options),
    /// Restore verified, project-scoped GitLab secure files.
    ImportSecureFiles(v4::secure_files::import::Options),
    /// Restore completed GitLab API pipelines and verified job artifacts as history.
    ImportCiHistory(import_ci_history::CiHistoryOptions),
    /// Restore disabled CI schedules from NDJSON enriched with authorized GitLab schedule details.
    ImportCiSchedules(v4::pipeline_schedules::import::ScheduleOptions),
    /// Restore verified default Generic Package Registry files from a GitLab snapshot.
    ImportGenericPackages(v4::import_packages::PackageOptions),
    /// Restore verified npm release files, metadata and distribution tags from a GitLab snapshot.
    ImportNpmPackages(v4::import_packages::PackageOptions),
    /// Import scoped project labels from a GitLab CE project export.
    ImportLabels(import_export::Options),
    /// Compare exported relation counts against surviving import receipts in the target.
    AuditProjectExport(import_inventory::Options),
    /// Restore CE database IDs omitted from a portable project export.
    PrepareExportRelation(import_identities::Options),
    /// Check a frozen CE snapshot and write a migration manifest without opening a database.
    PlanMigration(migration_plan::Options),
    /// Import the projects of an approved manifest into an offline target, or resume after a stop.
    RunMigration(migration_run::Options),
    /// Import project milestones with original issue-tracker numbers and dates.
    ImportMilestones(import_export::Options),
    /// Import non-confidential project issues, comments and mapped metadata.
    ImportIssues(import_issues::IssueOptions),
    /// Import release metadata, asset links and mapped milestones from GitLab CE.
    ImportReleases(v4::import_releases::ReleaseImportOptions),
    /// Import merge requests, including explicitly mapped forks, with available historical diffs.
    ImportMergeRequests(import_reviews::ReviewOptions),
    /// Verify stored LFS files and reachable pointers for one project.
    CheckLfs {
        #[arg(long)]
        owner: String,
        #[arg(long)]
        name: String,
        #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
        repos: PathBuf,
    },
    /// Snapshot an offline instance into a new directory.
    Backup {
        #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
        repos: PathBuf,
        #[arg(long)]
        destination: PathBuf,
    },
    /// Verify a completed local snapshot without connecting to a database.
    VerifyBackup {
        #[arg(long)]
        source: PathBuf,
        /// Also check Git object integrity and reachability in each bare repository.
        #[arg(long)]
        git_fsck: bool,
    },
    /// Restore a trusted snapshot into an empty database and a new repository directory.
    Restore {
        /// Reuse an already published storage tree if it exactly matches this snapshot.
        #[arg(long)]
        resume: bool,
        #[arg(long)]
        source: PathBuf,
        #[arg(long)]
        repos: PathBuf,
    },
    /// Verify the complete, standalone CE browser package without opening a database.
    VerifyCeAssets { directory: PathBuf },
    /// Serve HTTP on loopback by default. Terminate public TLS at a reverse proxy.
    Serve {
        /// Local directory containing a pinned GitLab CE 19.6.2 browser asset package.
        #[arg(long, env = "FORGE_STOCK_ASSETS_DIR")]
        stock_assets_dir: Option<PathBuf>,
        /// Require the full repository, project and account package before listening.
        #[arg(long, env = "FORGE_REQUIRE_CE_ASSETS")]
        require_ce_assets: bool,
        /// Publish Gravatar URLs for commit authors. Disable for disconnected installations.
        #[arg(long, env = "FORGE_GRAVATAR_ENABLED", action = clap::ArgAction::Set, default_value_t = true)]
        gravatar_enabled: bool,
        #[arg(long, env = "FORGE_LISTEN", default_value = "127.0.0.1:3030")]
        listen: SocketAddr,
        /// Maximum wire bytes per Git smart HTTP POST, including chunked bodies.
        #[arg(long, env = "FORGE_MAX_GIT_REQUEST_BYTES", default_value_t = 128 * 1024 * 1024, value_parser=clap::value_parser!(u64).range(1..))]
        max_git_request_bytes: u64,
        #[command(flatten)]
        pages: v4::pages::Options,
        /// Optional SSH listener. The Ed25519 host key persists beside the bare repositories.
        #[arg(long, env = "FORGE_SSH_LISTEN")]
        ssh_listen: Option<SocketAddr>,
        /// External HTTP(S) origin used in clone URLs and pagination links.
        #[arg(long, env = "FORGE_PUBLIC_URL", value_parser = v4::public_origin)]
        public_url: Option<url::Url>,
        /// Advertised SSH port when a reverse proxy or container remaps the port.
        #[arg(long, env="FORGE_SSH_PUBLIC_PORT", requires="ssh_listen", value_parser=clap::value_parser!(u16).range(1..))]
        ssh_public_port: Option<u16>,
        /// Comma-separated CI include origins explicitly allowed to resolve to private addresses.
        #[arg(long, env = "FORGE_CI_REMOTE_INCLUDE_LOCAL_ORIGINS")]
        ci_remote_include_local_origins: Option<String>,
        /// An operator-supplied CA bundle for HTTPS CI includes.
        #[arg(long, env = "FORGE_CI_REMOTE_INCLUDE_CA_FILE")]
        ci_remote_include_ca_file: Option<PathBuf>,
        /// Comma-separated webhook origins explicitly allowed to resolve to private addresses.
        #[arg(long, env = "FORGE_WEBHOOK_LOCAL_ORIGINS")]
        webhook_local_origins: Option<String>,
        /// Default for redirecting missed npm requests to the public npm registry.
        #[arg(long, env = "FORGE_NPM_PACKAGE_REQUESTS_FORWARDING", action = clap::ArgAction::Set, default_value_t = true)]
        npm_package_requests_forwarding: bool,
        /// Restrict namespace owners to the instance npm forwarding policy.
        #[arg(long, env = "FORGE_LOCK_NPM_PACKAGE_REQUESTS_FORWARDING", action = clap::ArgAction::Set, default_value_t = false)]
        lock_npm_package_requests_forwarding: bool,
        /// Redirect missing Python distributions in the Simple API to PyPI.
        #[arg(long, env = "FORGE_PYPI_PACKAGE_REQUESTS_FORWARDING", action = clap::ArgAction::Set, default_value_t = true)]
        pypi_package_requests_forwarding: bool,
        /// Restrict namespace owners to the instance PyPI forwarding policy.
        #[arg(long, env = "FORGE_LOCK_PYPI_PACKAGE_REQUESTS_FORWARDING", action = clap::ArgAction::Set, default_value_t = false)]
        lock_pypi_package_requests_forwarding: bool,
        /// Include npm releases from several projects in one namespace registry.
        #[arg(long, env = "FORGE_NPM_ALLOW_PACKAGES_IN_MULTIPLE_PROJECTS", action = clap::ArgAction::Set, default_value_t = false)]
        npm_allow_packages_in_multiple_projects: bool,
        /// Apply package protection rules to deletion as well as publication.
        #[arg(long, env = "FORGE_PACKAGES_PROTECTED_PACKAGES_DELETE", action = clap::ArgAction::Set, default_value_t = false)]
        package_delete_protection: bool,
        /// PEM RSA key used to sign tokens for a separately deployed OCI registry.
        #[arg(long, env = "FORGE_REGISTRY_KEY_FILE", requires_all = ["registry_cert_file", "registry_issuer"], hide_env_values = true)]
        registry_key_file: Option<PathBuf>,
        /// Matching PEM certificate configured in the registry's rootcertbundle.
        #[arg(long, env = "FORGE_REGISTRY_CERT_FILE", requires = "registry_key_file")]
        registry_cert_file: Option<PathBuf>,
        /// Issuer name configured in the registry's token authentication settings.
        #[arg(long, env = "FORGE_REGISTRY_ISSUER", requires = "registry_key_file")]
        registry_issuer: Option<String>,
        /// External OCI registry HTTP(S) origin advertised to CI jobs.
        #[arg(long, env = "FORGE_REGISTRY_PUBLIC_URL", requires = "registry_key_file", value_parser = container_registry::public_origin)]
        registry_public_url: Option<Box<url::Url>>,
        /// Trusted HTTP(S) origin for server-to-server Registry requests.
        #[arg(long, env = "FORGE_REGISTRY_API_URL", requires = "registry_key_file", value_parser = container_registry::public_origin)]
        registry_api_url: Option<Box<url::Url>>,
        #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
        repos: PathBuf,
    },
}

impl Command {
    /// Parse a command that the coordinator builds, with the same validation as the command line.
    fn from_arguments(arguments: Vec<std::ffi::OsString>) -> Result<Self> {
        Ok(Args::try_parse_from(arguments)?.command)
    }

    /// Every command states here whether it may change the target schema.
    /// Keep the match exhaustive so that a new command cannot skip the decision.
    fn schema_access(&self) -> schema::Access {
        use schema::Access::{Migrate, RequireCurrent, Unmanaged};

        let unless = |read_only: bool| if read_only { RequireCurrent } else { Migrate };
        match self {
            Self::ImportRepository(options) => unless(options.read_only()),
            Self::RunMigration(options) => unless(options.verify_only),
            Self::ImportProtectedBranches(options) => unless(options.read_only()),
            Self::ImportForks(options) => unless(options.read_only()),
            Self::ImportMergeSettings(options) => unless(options.read_only()),
            Self::ImportProjectPolicies(options) => unless(options.read_only()),
            Self::ImportReleases(options) => unless(options.read_only()),
            Self::ImportMergeRequests(options) => unless(options.read_only()),
            Self::ImportCiHistory(options) => unless(options.preflight),
            Self::AuditProjectExport(_) | Self::CheckLfs { .. } | Self::Cutover(_) => {
                RequireCurrent
            }
            Self::WorkerStatus
            | Self::Backup { .. }
            | Self::Restore { .. }
            | Self::VerifyBackup { .. }
            | Self::VerifyCeAssets { .. }
            | Self::PlanMigration(_)
            | Self::PrepareExportRelation(_) => Unmanaged,
            Self::CreateUser { .. }
            | Self::GrantInstanceAdmin { .. }
            | Self::RevokeInstanceAdmin { .. }
            | Self::SetPassword { .. }
            | Self::ListRegistrations
            | Self::ApproveRegistration { .. }
            | Self::RejectRegistration { .. }
            | Self::SetPrimaryEmail { .. }
            | Self::SetCommitEmail { .. }
            | Self::ExpireMembers
            | Self::RotateToken { .. }
            | Self::RotateCiVariableKey { .. }
            | Self::ImportAccounts(_)
            | Self::ImportSshKeys(_)
            | Self::ImportDeployKeys(_)
            | Self::ImportProjectWebhooks(_)
            | Self::ImportWiki(_)
            | Self::ImportSnippet(_)
            | Self::ImportUploads(_)
            | Self::ImportLfs(_)
            | Self::ImportGroups(_)
            | Self::ImportProjectMembers(_)
            | Self::ImportCiVariables(_)
            | Self::ImportSecureFiles(_)
            | Self::ImportCiSchedules(_)
            | Self::ImportGenericPackages(_)
            | Self::ImportNpmPackages(_)
            | Self::ImportLabels(_)
            | Self::ImportMilestones(_)
            | Self::ImportIssues(_)
            | Self::Serve { .. } => Migrate,
        }
    }
}

#[derive(Clone)]
struct App {
    db: PgPool,
    repos: Arc<PathBuf>,
    transfers: Arc<Semaphore>,
    max_git_request_bytes: u64,
    ssh_info: Option<ssh::Info>,
    origin: url::Url,
    pages: Option<Arc<v4::pages::Config>>,
    probe: health::Probe,
    disk_probe: Arc<Semaphore>,
    passkeys: Arc<sessions::passkeys::Challenges>,
    lfs_signer: lfs::grants::Signer,
    ci_key: Arc<ci::secrets::Key>,
    ci_remote: ci::remote::Fetch,
    webhook_remote: ci::remote::Fetch,
    npm_package_requests_forwarding: bool,
    lock_npm_package_requests_forwarding: bool,
    pypi_package_requests_forwarding: bool,
    lock_pypi_package_requests_forwarding: bool,
    npm_allow_packages_in_multiple_projects: bool,
    package_delete_protection: bool,
    registry_signer: Option<Arc<container_registry::Signer>>,
    registry_public_url: Option<url::Url>,
    registry_api_url: Option<url::Url>,
    stock_ce_assets: Option<Arc<stock_ce_assets::Assets>>,
    gravatar_enabled: bool,
}

/// Run one importer or export audit. The caller has prepared the schema and holds the lease.
async fn run_import(db: &PgPool, command: Command) -> Result<()> {
    match command {
        Command::AuditProjectExport(options) => import_inventory::run(db, options).await,
        Command::ImportAccounts(options) => import_accounts::run(db, options).await,
        Command::ImportSshKeys(options) => import_ssh_keys::run(db, options).await,
        Command::ImportDeployKeys(options) => import_deploy_keys::run(db, options).await,
        Command::ImportProjectWebhooks(options) => v4::webhooks::import::run(db, options).await,
        Command::ImportProtectedBranches(options) => {
            protection::import_deploy_rules::run(db, options).await
        }
        Command::ImportUploads(options) => v4::uploads::import::run(db, options).await,
        Command::ImportWiki(options) => v4::wiki::import::run(db, options).await,
        Command::ImportSnippet(options) => v4::snippets::import::run(db, options).await,
        Command::ImportRepository(options) => import::run(db, options).await,
        Command::ImportProjectPolicies(options) => import_project_policies::run(db, options).await,
        Command::ImportCiVariables(options) => v4::ci_variables::import::run(db, options).await,
        Command::ImportSecureFiles(options) => v4::secure_files::import::run(db, options).await,
        Command::ImportCiHistory(options) => import_ci_history::run(db, options).await,
        Command::ImportCiSchedules(options) => {
            v4::pipeline_schedules::import::run(db, options).await
        }
        Command::ImportGenericPackages(options) => {
            v4::import_packages::run(db, options, "generic").await
        }
        Command::ImportNpmPackages(options) => v4::import_packages::run(db, options, "npm").await,
        Command::ImportMergeSettings(options) => import_merge_settings::run(db, options).await,
        Command::ImportProjectMembers(options) => import_members::project(db, options).await,
        Command::ImportForks(options) => import_forks::run(db, options).await,
        Command::ImportGroups(options) => import_groups::run(db, options).await,
        Command::ImportReleases(options) => v4::import_releases::run(db, options).await,
        Command::ImportMergeRequests(options) => import_reviews::run(db, options).await,
        Command::ImportIssues(options) => import_issues::run(db, options).await,
        Command::ImportMilestones(options) => import_milestones::run(db, options).await,
        Command::ImportLabels(options) => import_labels::run(db, options).await,
        Command::ImportLfs(options) => lfs::import::run(db, options).await,
        _ => anyhow::bail!("expected an import command"),
    }
}

fn main() -> Result<()> {
    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("internal-pre-receive")) {
        return protection::pre_receive();
    }
    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("internal-post-receive"))
    {
        return push_events::publication::after_receive();
    }
    if std::env::args_os().nth(1).as_deref()
        == Some(std::ffi::OsStr::new("internal-reference-transaction"))
    {
        if std::env::args_os().nth(2).as_deref() == Some(std::ffi::OsStr::new("prepared")) {
            return push_events::publication::prepare();
        }
        std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink())?;
        return Ok(());
    }
    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("internal-archive")) {
        return v4::archive::run_codec();
    }
    run()
}

#[tokio::main]
async fn run() -> Result<()> {
    let args = Args::parse();
    if let Command::VerifyBackup { source, git_fsck } = &args.command {
        return backup::verify(source, *git_fsck).await;
    }
    if let Command::PrepareExportRelation(options) = args.command {
        return import_identities::run(options);
    }
    if let Command::PlanMigration(options) = &args.command {
        return migration_plan::run(options).await;
    }
    let mut migration = None;
    if let Command::RunMigration(options) = &args.command {
        let source = options.approve().await?;
        if options.plan_only() {
            return options.print_plan(&source);
        }
        migration = Some(source);
    }
    let stock_ce_assets = match &args.command {
        Command::VerifyCeAssets { directory } => {
            stock_ce_assets::Assets::load(directory, true)?;
            println!("Verified GitLab CE 19.6.2 browser package");
            return Ok(());
        }
        Command::Serve {
            stock_assets_dir: Some(directory),
            require_ce_assets,
            ..
        } => Some(stock_ce_assets::Assets::load(
            directory,
            *require_ce_assets,
        )?),
        Command::Serve {
            require_ce_assets: true,
            ..
        } => {
            anyhow::bail!(
                "Set FORGE_STOCK_ASSETS_DIR or --stock-assets-dir to the unpacked CE browser package (docs/ce-assets.md)"
            );
        }
        _ => None,
    };
    if matches!(&args.command, Command::Serve { .. }) {
        web::brand::init()?;
    }
    let dsn = args
        .database_url
        .context("set DATABASE_URL or pass --database-url")?;
    let db = PgPoolOptions::new()
        .max_connections(10)
        .connect(&dsn)
        .await
        .context("connect to PostgreSQL")?;
    let schema_access = args.command.schema_access();
    if matches!(&args.command, Command::WorkerStatus) {
        return health::phase::report(&db).await;
    }
    if let Command::AuditProjectExport(options) = args.command {
        schema::prepare(&db, schema_access).await?;
        return import_inventory::run(&db, options).await;
    }
    let maintenance = matches!(
        args.command,
        Command::Backup { .. } | Command::Restore { .. } | Command::Cutover(_)
    );
    let offline_import = matches!(&args.command, Command::ImportRepository(options) if options.preserves_id())
        || matches!(&args.command, Command::ImportAccounts(options) if options.preserves_ids())
        || matches!(&args.command, Command::ImportCiSchedules(options) if options.preserves_ids())
        || matches!(&args.command, Command::ImportGroups(options) if options.preserves_ids())
        || matches!(&args.command, Command::ImportCiHistory(options) if !options.preflight)
        || matches!(
            &args.command,
            Command::ImportDeployKeys(_)
                | Command::ImportProtectedBranches(_)
                | Command::ImportProjectWebhooks(_)
                | Command::RunMigration(_)
        );
    let rotation = matches!(&args.command, Command::RotateCiVariableKey { .. });
    let mut lease = backup::lease(&db, maintenance || offline_import || rotation).await?;
    // Label only the dedicated connection, which closes with the lease.
    let phase = match &args.command {
        Command::Serve { .. } => Some("gitcrab:serve"),
        Command::Cutover(options) => Some(options.lease_name()),
        Command::Backup { .. } => Some("gitcrab:backup"),
        Command::Restore { .. } => Some("gitcrab:restore"),
        _ if offline_import => Some("gitcrab:import"),
        _ if rotation => Some("gitcrab:key-rotation"),
        _ => None,
    };
    if let Some(phase) = phase {
        sqlx::query("SELECT set_config('application_name',$1,false)")
            .bind(phase)
            .execute(&mut *lease)
            .await?;
    }
    // Check under the same lease as migration and startup. A frozen database
    // must not run even startup recovery, a pending migration or a CLI write.
    if schema_access == schema::Access::Migrate || matches!(&args.command, Command::Restore { .. })
    {
        cutover::require_writable(&mut lease).await?;
    }
    if let (Command::RunMigration(options), Some(source)) = (&args.command, &migration) {
        options.check_target(&db, source).await?;
    }
    schema::prepare(&db, schema_access).await?;
    match args.command {
        Command::Cutover(options) => cutover::run(&db, &mut lease, options).await?,
        Command::CreateUser { username } => access::issue_token(&db, &username, false).await?,
        Command::GrantInstanceAdmin { username } => access::set_admin(&db, &username, true).await?,
        Command::RevokeInstanceAdmin { username } => {
            access::set_admin(&db, &username, false).await?
        }
        Command::SetPassword { username } => sessions::set_password(&db, &username).await?,
        Command::ListRegistrations => sessions::registration::list(&db).await?,
        Command::ApproveRegistration { username } => {
            sessions::registration::approve(&db, &username).await?
        }
        Command::RejectRegistration { username } => {
            sessions::registration::reject(&db, &username).await?
        }
        Command::SetPrimaryEmail { username, email } => {
            sessions::set_primary_email(&db, &username, &email).await?
        }
        Command::SetCommitEmail { username, email } => {
            commit_identity::set_email(&db, &username, email).await?
        }
        Command::ExpireMembers => println!(
            "Removed {} expired memberships.",
            membership::prune(&db).await?
        ),
        Command::RotateToken { username } => access::issue_token(&db, &username, true).await?,
        Command::RotateCiVariableKey { repos, resume } => {
            ci::secrets::rotate::run(&db, &repos, resume).await?
        }
        Command::RunMigration(options) => {
            let source = migration.context("the manifest was not checked")?;
            migration_run::run(&db, options, source).await?
        }
        Command::PlanMigration(_) | Command::PrepareExportRelation(_) => unreachable!(),
        Command::CheckLfs { owner, name, repos } => {
            lfs::audit::run(&db, &repos, &owner, &name).await?;
        }
        Command::VerifyBackup { .. } | Command::VerifyCeAssets { .. } => unreachable!(),
        Command::Backup { repos, destination } => {
            backup::backup(&db, &dsn, &repos, &destination).await?
        }
        Command::Restore {
            source,
            repos,
            resume,
        } => backup::restore(&db, &dsn, &source, &repos, resume).await?,
        Command::Serve {
            stock_assets_dir: _,
            require_ce_assets: _,
            gravatar_enabled,
            listen,
            pages,
            ssh_listen,
            max_git_request_bytes,
            ssh_public_port,
            public_url,
            ci_remote_include_local_origins,
            ci_remote_include_ca_file,
            webhook_local_origins,
            npm_package_requests_forwarding,
            lock_npm_package_requests_forwarding,
            pypi_package_requests_forwarding,
            lock_pypi_package_requests_forwarding,
            npm_allow_packages_in_multiple_projects,
            package_delete_protection,
            registry_key_file,
            registry_cert_file,
            registry_issuer,
            registry_public_url,
            registry_api_url,
            repos,
        } => {
            let registry_signer = registry_key_file
                .zip(registry_cert_file)
                .zip(registry_issuer)
                .map(|((key, certificate), issuer)| {
                    container_registry::Signer::load(&key, &certificate, issuer)
                })
                .transpose()?
                .map(Arc::new);
            tokio::fs::create_dir_all(&repos).await?;
            let _storage = backup::lock_storage(&repos)?;
            protection::install_hooks(&repos)?;
            lfs::clean_staging(&repos)?;
            // An offline import can publish fork proposals while this process starts.
            // Keep cleanup and recovery exclusive with that CLI's staging work.
            let stage = std::path::Path::join(&repos, v4::forks::STAGING);
            std::fs::create_dir_all(&stage)?;
            let staging_guard = tokio::task::spawn_blocking(move || -> std::io::Result<_> {
                let dir = std::fs::File::open(stage)?;
                dir.lock()?;
                Ok(dir)
            })
            .await??;
            v4::forks::clean_staging(&db, &repos).await?;
            let endpoint = ssh::bind(&repos, ssh_listen, ssh_public_port).await?;
            let socket = tokio::net::TcpListener::bind(listen).await?;
            let mut address = socket.local_addr()?;
            if address.ip().is_unspecified() {
                address.set_ip(if address.is_ipv4() {
                    std::net::Ipv4Addr::LOCALHOST.into()
                } else {
                    std::net::Ipv6Addr::LOCALHOST.into()
                });
            }
            let origin = public_url.unwrap_or(url::Url::parse(&format!("http://{address}"))?);
            let (pages, pages_socket) = pages.configure(&origin).await?;
            let state = App {
                pages,
                passkeys: Default::default(),
                probe: health::Probe::default(),
                disk_probe: Arc::new(Semaphore::new(1)),
                lfs_signer: lfs::grants::Signer::new(),
                ci_key: Arc::new(ci::secrets::Key::load(&repos, &db).await?),
                ci_remote: ci::remote::Fetch::new(
                    ci_remote_include_local_origins
                        .as_deref()
                        .unwrap_or_default(),
                    ci_remote_include_ca_file,
                )?,
                webhook_remote: ci::remote::Fetch::new(
                    webhook_local_origins.as_deref().unwrap_or_default(),
                    None,
                )?,
                npm_package_requests_forwarding,
                lock_npm_package_requests_forwarding,
                pypi_package_requests_forwarding,
                lock_pypi_package_requests_forwarding,
                npm_allow_packages_in_multiple_projects,
                package_delete_protection,
                registry_signer,
                registry_public_url: registry_public_url.map(|url| *url),
                registry_api_url: registry_api_url.map(|url| *url),
                stock_ce_assets: Some(Arc::new(stock_ce_assets::Assets::bundled(stock_ce_assets)?)),
                gravatar_enabled,
                origin,
                ssh_info: endpoint.as_ref().map(|e| e.info.clone()),
                db,
                repos: Arc::new(repos.canonicalize()?),
                transfers: Arc::new(Semaphore::new(health::workers::TRANSFER_LIMIT)),
                max_git_request_bytes,
            };
            default_branch::recover(&state).await?;
            review_sources::recover(&state).await?;
            v4::recover_releases(&state).await?;
            drop(staging_guard);
            issue_closures::startup(&state).await?;
            let expirations = membership::worker(state.db.clone());
            let job_expirations = v4::ci_worker(state.clone());
            let delayed_jobs = ci::delayed::worker(state.clone());
            push_events::recover(&state).await?;
            let worker_health = state.probe.workers.clone();
            let pushes = push_events::worker(state.clone());
            let rebases = v4::rebase::worker(state.clone());
            let housekeeping = v4::housekeeping::worker(state.clone());
            let exports = v4::portable::worker(state.clone());
            let removals = v4::lifecycle::worker(state.clone());
            let package_cleanup = v4::package_cleanup_worker(state.clone());
            let schedules = v4::pipeline_schedules::worker(state.clone());
            let children = ci::children::worker(state.clone());
            let merge_request_pipelines = v4::merge_request_pipeline::worker(state.clone());
            let closures = issue_closures::worker(state.clone());
            let webhooks = v4::webhooks::worker(state.clone());
            let notification_mail = v4::notifications::worker(state.clone());
            let registry_cleanup = v4::registry_cleanup_worker(state.clone());
            let ssh = ssh::listen(state.clone(), endpoint);
            let pages = v4::pages::serve(state.clone(), pages_socket);
            let stock_routes = state
                .stock_ce_assets
                .as_ref()
                .map(|assets| assets.routes())
                .unwrap_or_default();
            let stock_compare_routes = v4::web_repository::stock_compare::routes(&state);
            let stock_compare = stock_compare_routes.is_some();
            let routes = Router::new()
                .merge(stock_routes)
                .merge(stock_compare_routes.unwrap_or_default())
                .nest("/api/v4", v4::routes(state.clone()))
                .route("/.well-known/terraform.json", axum::routing::get(|| async {
                    axum::Json(serde_json::json!({"modules.v1": "/api/v4/packages/terraform/modules/v1/"}))
                }))
                .merge(v4::webhooks::system::web_routes())
                .merge(v4::notifications::web_routes())
                .merge(v4::integrations::commands::browser_routes())
                .merge(oauth::routes())
                .merge(v4::graphql::routes())
                .route(
                    "/{owner}/{project}/-/jobs/{id}/unschedule",
                    post(v4::unschedule_job_web),
                )
                .route(
                    "/{owner}/{project}/-/jobs/{id}/play",
                    post(v4::play_job_web),
                )
                .route(
                    "/{owner}/{project}/-/pipelines/{id}/stages/{stage}/play_manual",
                    post(v4::play_stage_web),
                )
                .route("/jwt/auth", get(container_registry::auth))
                .route(
                    "/api/ui/projects/{id}/pipelines",
                    post(v4::pipeline_create::create_web).get(v4::pipeline_create::web_options),
                )
                .route(
                    "/api/ui/projects/{id}/pipeline-prefill",
                    get(v4::pipeline_create::web_prefill),
                )
                .route(
                    "/api/ui/projects/{id}/pipeline-list",
                    get(v4::pipeline_index::index),
                )
                .route(
                    "/api/ui/projects/{id}/pipeline-list/configuration",
                    get(v4::pipeline_index::configuration),
                )
                .route(
                    "/api/ui/projects/{id}/pipelines/{number}/stages",
                    get(v4::pipelines::stage_jobs),
                )
                .merge(v4::uploads::web_routes())
                .merge(v4::web_repository::stock_environment::routes())
                .merge(v4::web_repository::stock_job::routes())
                .route(
                    "/{owner}/{project}/-/artifacts",
                    get(v4::web_repository::stock_artifacts::page),
                )
                .merge(v4::web_repository::commit_action_routes())
                .merge(v4::web_repository::stock_merge_request::routes())
                .nest("/{owner}/{repo}/info/lfs", lfs::routes())
                .route("/api/account", get(ssh_keys::account))
                .route("/api/ssh-keys", get(ssh_keys::list).post(ssh_keys::add))
                .route(
                    "/api/ssh-keys/{id}",
                    axum::routing::delete(ssh_keys::remove),
                )
                .route(
                    "/api/projects/{owner}/{project}/protected-branches",
                    get(protection::settings)
                        .put(protection::add)
                        .delete(protection::remove),
                )
                .route(
                    "/api/projects/{owner}/{project}/reviews",
                    post(reviews::create).get(reviews::list),
                )
                .route(
                    "/api/projects/{owner}/{project}/reviews/{id}",
                    get(reviews::detail).put(reviews::edit),
                )
                .route(
                    "/api/projects/{owner}/{project}/reviews/{id}/comments",
                    post(reviews::comment).get(reviews::comments),
                )
                .route(
                    "/api/projects/{owner}/{project}/reviews/{id}/merge",
                    post(reviews::merge),
                )
                .route(
                    "/api/projects/{owner}/{project}/reviews/{id}/mergeability",
                    get(reviews::mergeability),
                )
                .merge(help::routes())
                .route("/assets/brand/{name}", get(web::brand::asset))
                .route("/assets/ci_favicons/{name}", get(web::pipeline_favicon))
                .route("/assets/login/{name}", get(sessions::asset))
                .route(
                    "/users/passkeys/sign_in",
                    post(sessions::passkeys::authenticate).get(sessions::passkeys::login_page),
                )
                .route("/-/profile/passkeys/new", get(sessions::passkeys::enroll))
                .route("/-/profile/passkeys", post(sessions::passkeys::create))
                .route(
                    "/-/profile/passkeys/{id}",
                    post(sessions::passkeys::delete).delete(sessions::passkeys::delete),
                )
                .merge(sessions::two_factor_settings::routes())
                .merge(sessions::group_mfa::routes())
                .merge(sessions::account_lock::routes())
                .route("/users/sign_up", get(sessions::registration::new))
                .route("/users/{username}/exists", get(sessions::registration::exists))
                .route(
                    "/-/invites/{token}",
                    get(v4::invitations::accept)
                        .head(|| async { axum::http::StatusCode::METHOD_NOT_ALLOWED }),
                )
                .route("/users", post(sessions::registration::submit))
                .route("/users/password/new", get(sessions::recovery::new))
                .route("/users/password/edit", get(sessions::recovery::edit))
                .route(
                    "/users/password",
                    post(sessions::recovery::submit).put(sessions::recovery::submit),
                )
                .route("/users/sign_in", get(sessions::page).post(sessions::login))
                .route(
                    "/users/sign_out",
                    post(sessions::logout).delete(sessions::logout),
                )
                .route("/", get(web::home))
                .merge(profile_settings::routes())
                .merge(sessions::active::routes())
                .merge(v4::browser_token_routes())
                .merge(v4::browser_email_routes())
                .merge(ssh_keys::settings::routes())
                .route("/{owner}/{project}", get(web::project))
                // The CE router adds a slash when following a README fragment.
                .route("/{owner}/{project}/", get(web::project))
                .merge(v4::forks::browser_routes())
                .merge(v4::members::browser_routes())
                .route("/{owner}/{project}/-/commits", get(web::history_root))
                .route(
                    "/{owner}/{project}/-/merge_requests",
                    get(web::review_index).post(v4::web_repository::stock_merge_request::form::create),
                )
                // The CE list router adds a slash when writing search and tab URLs.
                .route("/{owner}/{project}/-/merge_requests/", get(web::review_index))
                .route("/{owner}/{project}/-/packages", get(web::package_index))
                .route("/{owner}/{project}/-/work_items", get(web::issue_index))
                .route("/{owner}/{project}/-/issues", get(web::issue_index))
                .route("/{owner}/{project}/-/incidents", get(web::issue_index))
                .route("/{owner}/{project}/-/boards", get(web::board_index))
                .merge(v4::planning_pages::routes())
                .merge(v4::project_settings::routes())
                .route(
                    "/{owner}/{project}/-/{kind}/{*reference}",
                    get(web::revision).put(v4::draft_event).post(web::revision_post),
                )
                .merge(navigation::routes())
                .merge(v4::reference_pages(stock_compare))
                .merge(v4::release_asset_pages())
                .merge(v4::archive::release_routes())
                .merge(v4::portable::web_routes())
                .merge(v4::snippets::web_routes())
                .merge(v4::protection_settings::routes())
                .merge(v4::registry_repositories::web::routes())
                .merge(v4::webhooks::web::routes())
                .merge(v4::pages::web_routes())
                .merge(v4::pipeline_schedules::web::routes())
                .route(
                    "/{owner}/{project}/-/settings/ci_cd/reset_cache",
                    post(v4::pipeline_index::clear_cache_page),
                )
                .route("/assets/shell/{asset}", get(web::shell_asset))
                .route("/{owner}/{project}/-/wikis", get(web::wiki_index).post(v4::wiki::web::create))
                .route(
                    "/{owner}/{project}/-/pipelines",
                    get(v4::pipelines::index_page),
                )
                .route(
                    "/api/projects/{owner}/{project}/repository/refs",
                    get(repository::references),
                )
                .route(
                    "/api/projects/{owner}/{project}/repository/tree",
                    get(repository::tree),
                )
                .route(
                    "/api/projects/{owner}/{project}/repository/file",
                    get(repository::file),
                )
                .route(
                    "/api/projects/{owner}/{project}/repository/commits",
                    get(repository::commits),
                )
                .route(
                    "/api/projects/{owner}/{project}/members",
                    get(projects::members),
                )
                .route("/health/ready", get(health::ready))
                .route("/-/readiness", get(health::ready))
                .route(
                    "/-/liveness",
                    get(|| async { axum::Json(serde_json::json!({"status":"ok"})) }),
                )
                .route("/health", get(|| async { "ok\n" }))
                .merge(v4::personal::dashboard())
                .merge(v4::dashboard::routes())
                .merge(v4::groups::mfa::settings_routes())
                .route("/api/projects", post(projects::create).get(projects::list))
                .route(
                    "/api/projects/{owner}/{project}/members/{user}",
                    put(projects::grant).delete(projects::revoke),
                )
                .route(
                    "/{owner}/{repo}/info/refs",
                    get(git_http::discover).head(git_http::deny_head),
                )
                .route("/{owner}/{repo}/git-upload-pack", post(git_http::upload))
                .route(
                    "/{owner}/{project}/snippets/{repo}/info/refs",
                    get(git_http::discover_snippet).head(git_http::deny_head),
                )
                .route(
                    "/{owner}/{project}/snippets/{repo}/git-upload-pack",
                    post(git_http::upload_snippet),
                )
                .route(
                    "/{owner}/{project}/snippets/{repo}/git-receive-pack",
                    post(git_http::receive_snippet),
                )
                .route("/{owner}/{repo}/git-receive-pack", post(git_http::receive))
                .layer(axum::middleware::map_response_with_state(state.clone(), web::layout))
                .layer(axum::middleware::from_fn_with_state(
                    state.clone(),
                    v4::redirect_browser_alias,
                ))
                .layer(axum::middleware::from_fn_with_state(
                    state.clone(),
                    v4::lifecycle::guard_http,
                ))
                .layer(axum::middleware::from_fn_with_state(
                    state.clone(),
                    v4::merge_request_access::guard_http,
                ))
                .layer(axum::middleware::from_fn_with_state(
                    state.clone(),
                    sessions::browser,
                ))
                .with_state(state);
            eprintln!("Listening on {}", socket.local_addr()?);
            let routes = Router::new()
                .route("/-/health", get(health::gitlab_health))
                .fallback_service(routes)
                .layer(axum::middleware::from_fn(namespaces::route))
                .layer(axum::middleware::from_fn(access::credential_peer))
                .layer(axum::middleware::from_fn(access::granular::scope));
            let http = axum::serve(
                socket,
                routes.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .with_graceful_shutdown(async {
                let _ = tokio::signal::ctrl_c().await;
            });
            tokio::select! {
                result=std::future::IntoFuture::into_future(http)=> result?,
                result=ssh=>result?,
                result=pages=>result?,
                ()=pushes=>unreachable!(),
                ()=rebases=>unreachable!(),
                ()=housekeeping=>unreachable!(),
                ()=exports=>unreachable!(),
                ()=removals=>unreachable!(),
                ()=package_cleanup=>unreachable!(),
                ()=schedules=>unreachable!(),
                ()=children=>unreachable!(),
                ()=merge_request_pipelines=>unreachable!(),
                ()=closures=>unreachable!(),
                ()=webhooks=>unreachable!(),
                ()=notification_mail=>unreachable!(),
                ()=registry_cleanup=>unreachable!(),
                ()=expirations=>unreachable!(),
                ()=job_expirations=>unreachable!(),
                ()=delayed_jobs=>unreachable!(),
                result=backup::monitor_lease(&mut lease,&worker_health.lease)=>result?,
            }
        }
        import => run_import(&db, import).await?,
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::Args;
    use clap::CommandFactory;

    #[test]
    fn cli_arguments_have_unique_names() {
        Args::command().debug_assert();
    }
}
