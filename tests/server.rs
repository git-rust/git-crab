#[path = "server/admin_instance.rs"]
mod admin_instance;
#[path = "server/migration_rehearsal.rs"]
mod migration_rehearsal;

use base64::{Engine as _, engine::general_purpose::STANDARD};
use rand::{Rng, SeedableRng, rngs::StdRng};
use serde_json::{Value, json};
use std::{
    env,
    ffi::OsString,
    fs,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    str, thread,
    time::{Duration, Instant},
};

#[path = "server/autocomplete.rs"]
mod autocomplete;
#[path = "server/backup.rs"]
mod backup;
#[path = "server/badges.rs"]
mod badges;
#[path = "server/ci_api.rs"]
mod ci_api;
#[path = "server/ci_child_forward.rs"]
mod ci_child_forward;
#[path = "server/ci_dotenv_artifacts.rs"]
mod ci_dotenv_artifacts;
#[path = "server/ci_environment_stop.rs"]
mod ci_environment_stop;
#[path = "server/ci_forward_deployments.rs"]
mod ci_forward_deployments;
#[path = "server/ci_history_import.rs"]
mod ci_history_import;
#[path = "server/ci_include_rules.rs"]
mod ci_include_rules;
#[path = "server/ci_junit_artifacts.rs"]
mod ci_junit_artifacts;
#[path = "server/ci_key_rotation.rs"]
mod ci_key_rotation;
#[path = "server/ci_spec_include.rs"]
mod ci_spec_include;
#[path = "server/ci_visibility.rs"]
mod ci_visibility;
#[path = "server/commit_api.rs"]
mod commit_api;
#[path = "server/commit_statuses.rs"]
mod commit_statuses;
#[path = "server/compare_export.rs"]
mod compare_export;
#[path = "server/current_sign_in.rs"]
mod current_sign_in;
#[path = "server/deploy_keys.rs"]
mod deploy_keys;
#[path = "server/discussion_rest.rs"]
mod discussion_rest;
#[path = "server/external_accounts.rs"]
mod external_accounts;
#[path = "server/fork_checkpoint.rs"]
mod fork_checkpoint;
#[path = "server/fork_recovery.rs"]
mod fork_recovery;
#[path = "server/fork_review_recovery.rs"]
mod fork_review_recovery;
#[path = "server/graphql_artifacts.rs"]
mod graphql_artifacts;
#[path = "server/graphql_blobs.rs"]
mod graphql_blobs;
#[path = "server/graphql_browser.rs"]
mod graphql_browser;
#[path = "server/graphql_deployments.rs"]
mod graphql_deployments;
#[path = "server/graphql_projects.rs"]
mod graphql_projects;
#[path = "server/group_lifecycle.rs"]
mod group_lifecycle;
#[path = "server/group_membership.rs"]
mod group_membership;
#[path = "server/group_uploads.rs"]
mod group_uploads;
#[path = "server/guest_membership.rs"]
mod guest_membership;
#[path = "server/import_accounts.rs"]
mod import_accounts;
#[path = "server/import_bundle.rs"]
mod import_bundle;
#[path = "server/import_file_discussions.rs"]
mod import_file_discussions;
#[path = "server/import_fork_recovery.rs"]
mod import_fork_recovery;
#[path = "server/import_forks.rs"]
mod import_forks;
#[path = "server/import_groups.rs"]
mod import_groups;
#[path = "server/import_history.rs"]
mod import_history;
#[path = "server/import_issues.rs"]
mod import_issues;
#[path = "server/import_labels.rs"]
mod import_labels;
#[path = "server/import_merge_settings.rs"]
mod import_merge_settings;
#[path = "server/import_milestones.rs"]
mod import_milestones;
#[path = "server/import_npm_packages.rs"]
mod import_npm_packages;
#[path = "server/import_previews.rs"]
mod import_previews;
#[path = "server/import_project_webhooks.rs"]
mod import_project_webhooks;
#[path = "server/import_reconciliation.rs"]
mod import_reconciliation;
#[path = "server/import_ref_policy.rs"]
mod import_ref_policy;
#[path = "server/import_release_recovery.rs"]
mod import_release_recovery;
#[path = "server/import_repository.rs"]
mod import_repository;
#[path = "server/import_reviews.rs"]
mod import_reviews;
#[path = "server/import_ssh_keys.rs"]
mod import_ssh_keys;
#[path = "server/integration_commands.rs"]
mod integration_commands;
#[path = "server/integration_datadog.rs"]
mod integration_datadog;
#[path = "server/integration_delivery.rs"]
mod integration_delivery;
#[path = "server/integration_history.rs"]
mod integration_history;
#[path = "server/integration_irker.rs"]
mod integration_irker;
#[path = "server/integration_jira.rs"]
mod integration_jira;
#[path = "server/integration_mail.rs"]
mod integration_mail;
#[path = "server/integration_mobile.rs"]
mod integration_mobile;
#[path = "server/integration_services.rs"]
mod integration_services;
#[path = "server/integration_settings.rs"]
mod integration_settings;
#[path = "server/integration_tasks.rs"]
mod integration_tasks;
#[path = "server/integration_trackers.rs"]
mod integration_trackers;
#[path = "server/integrations.rs"]
mod integrations;
#[path = "server/issue_recovery.rs"]
mod issue_recovery;
#[path = "server/lfs.rs"]
mod lfs;
#[path = "server/lfs_import.rs"]
mod lfs_import;
#[path = "server/lfs_locks.rs"]
mod lfs_locks;
#[path = "server/markdown_api.rs"]
mod markdown_api;
#[path = "server/membership_expiry_acl.rs"]
mod membership_expiry_acl;
#[path = "server/package_recovery.rs"]
mod package_recovery;
#[path = "server/pages.rs"]
mod pages;
#[path = "server/plan_migration.rs"]
mod plan_migration;
#[path = "server/portable_export.rs"]
mod portable_export;
#[path = "server/portable_resources.rs"]
mod portable_resources;
#[path = "server/release_recovery.rs"]
mod release_recovery;
#[path = "server/repository_api.rs"]
mod repository_api;
#[path = "server/repository_operations.rs"]
mod repository_operations;
#[path = "server/restore_interruption.rs"]
mod restore_interruption;
#[path = "server/todo_filters.rs"]
mod todo_filters;
#[path = "server/transfer_recovery.rs"]
mod transfer_recovery;
#[path = "server/transport/mod.rs"]
mod transport;
#[path = "server/verify_backup.rs"]
mod verify_backup;
#[path = "server/wiki_api.rs"]
mod wiki_api;
#[path = "server/wiki_navigation.rs"]
mod wiki_navigation;
#[path = "server/wiki_recovery.rs"]
mod wiki_recovery;

#[path = "server/registry_repositories.rs"]
mod registry_repositories;

#[path = "server/discovery.rs"]
mod discovery;
#[path = "server/internal_issue_notes.rs"]
mod internal_issue_notes;
#[path = "server/issue_discussions.rs"]
mod issue_discussions;
#[path = "server/issues_access.rs"]
mod issues_access;
#[path = "server/login_language.rs"]
mod login_language;
#[path = "server/login_locks.rs"]
mod login_locks;
#[path = "server/membership_invitations.rs"]
mod membership_invitations;
#[path = "server/merge_request_bulk.rs"]
mod merge_request_bulk;
#[path = "server/merge_request_versions.rs"]
mod merge_request_versions;
#[path = "server/merge_request_visibility.rs"]
mod merge_request_visibility;
#[path = "server/mfa_session.rs"]
mod mfa_session;
#[path = "server/milestones.rs"]
mod milestones;
#[path = "server/mr_work_item_relations.rs"]
mod mr_work_item_relations;
#[path = "server/namespaces.rs"]
mod namespaces;
#[path = "server/notification_mail.rs"]
mod notification_mail;
#[path = "server/notification_settings.rs"]
mod notification_settings;
#[path = "server/package_conan.rs"]
mod package_conan;
#[path = "server/package_helm.rs"]
mod package_helm;
#[path = "server/package_maven.rs"]
mod package_maven;
#[path = "server/package_nuget.rs"]
mod package_nuget;
#[path = "server/package_pypi.rs"]
mod package_pypi;
#[path = "server/package_registry.rs"]
mod package_registry;
#[path = "server/package_settings.rs"]
mod package_settings;
#[path = "server/paired.rs"]
mod paired;
#[path = "server/personal_access_tokens.rs"]
mod personal_access_tokens;
#[path = "server/planning.rs"]
mod planning;
#[path = "server/preserve_project_id.rs"]
mod preserve_project_id;
#[path = "server/profile_activity.rs"]
mod profile_activity;
#[path = "server/profile_public_email.rs"]
mod profile_public_email;
#[path = "server/project_lifecycle.rs"]
mod project_lifecycle;
#[path = "server/project_member_actions.rs"]
mod project_member_actions;
#[path = "server/project_shares.rs"]
mod project_shares;

#[path = "server/lfs_policy.rs"]
mod lfs_policy;

#[path = "server/project_users.rs"]
mod project_users;
#[path = "server/project_visibility.rs"]
mod project_visibility;
#[path = "server/push_receipts.rs"]
mod push_receipts;
#[path = "server/repository_access.rs"]
mod repository_access;
#[path = "server/resource_credentials.rs"]
mod resource_credentials;
#[path = "server/restricted_accounts.rs"]
mod restricted_accounts;
#[path = "server/rich_markdown_viewer.rs"]
mod rich_markdown_viewer;
#[path = "server/work_item_routes.rs"]
mod work_item_routes;
#[path = "server/work_item_widgets.rs"]
mod work_item_widgets;
#[path = "server/work_items_native.rs"]
mod work_items_native;

#[path = "server/project_boards.rs"]
mod project_boards;
#[path = "server/reactions.rs"]
mod reactions;
#[path = "server/release_assets.rs"]
mod release_assets;
#[path = "server/run_migration.rs"]
mod run_migration;
#[path = "server/snippets.rs"]
mod snippets;
#[path = "server/time_tracking.rs"]
mod time_tracking;
#[path = "server/user_preferences.rs"]
mod user_preferences;
#[path = "server/webhook_queue.rs"]
mod webhook_queue;

// Arguments, environment and stderr can all contain fixture credentials.
#[track_caller]
fn checked(command: &mut Command) -> Vec<u8> {
    let kind = if command.get_program() == "curl" {
        "curl"
    } else {
        "command"
    };
    let output = match command.output() {
        Ok(output) => output,
        Err(error) => panic!("could not start fixture {kind}: {:?}", error.kind()),
    };
    assert!(
        output.status.success(),
        "fixture {kind} failed with {}",
        output.status
    );
    output.stdout
}

#[test]
fn command_failure_keeps_fixture_data_out_of_diagnostics() {
    let failure = std::panic::catch_unwind(|| {
        checked(
            Command::new(env!("CARGO_BIN_EXE_forge-server"))
                .env("FORGE_TEST_ONLY", "fixture-value")
                .arg("--fixture-argument"),
        )
    })
    .expect_err("unknown flag should fail");
    let message = failure.downcast_ref::<String>().unwrap();
    assert!(message.contains("fixture command failed"));
    assert!(!message.contains("fixture-value"));
    assert!(!message.contains("fixture-argument"));
}

fn wait_for<T>(seconds: u64, description: &str, mut observe: impl FnMut() -> Option<T>) -> T {
    let deadline = Instant::now() + Duration::from_secs(seconds);
    loop {
        if let Some(value) = observe() {
            return value;
        }
        assert!(
            Instant::now() < deadline,
            "timed out waiting for {description}"
        );
        thread::sleep(Duration::from_millis(50));
    }
}

/// The database sessions of one test process, found by their application name.
struct Sessions {
    dsn: OsString,
    name: String,
}

impl Sessions {
    /// Name the sessions of a command that `Postgres::forge` created.
    fn of(command: &mut Command) -> Option<Self> {
        let (_, dsn) = command.get_envs().find(|(key, _)| *key == "DATABASE_URL")?;
        let dsn = dsn?.to_owned();
        let name = format!("test-{}", uuid::Uuid::new_v4().simple());
        command.env("PGAPPNAME", &name);
        Some(Self { dsn, name })
    }

    fn closed(&self) -> bool {
        let query = format!(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name='{}'",
            self.name
        );
        let output = Command::new("psql")
            .arg("-XAtqd")
            .arg(&self.dsn)
            .args(["-c", &query])
            .output();
        // A stopped database has no sessions either.
        output.is_ok_and(|output| !output.status.success() || output.stdout == b"0\n")
    }
}

/// Stops with its owner. PostgreSQL closes the sessions of a killed client a moment later,
/// and until then an offline command would find the database busy.
struct TestProcess(Child, Option<Sessions>);

impl TestProcess {
    fn start(command: &mut Command, log: &Path) -> Self {
        let sessions = Sessions::of(command);
        let output = fs::File::create(log).unwrap();
        let child = command
            .stdin(Stdio::null())
            .stdout(output.try_clone().unwrap())
            .stderr(output)
            .spawn()
            .unwrap_or_else(|error| panic!("{command:?}: {error}"));
        Self(child, sessions)
    }
}

impl Drop for TestProcess {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
        let deadline = Instant::now() + Duration::from_secs(10);
        while self.1.as_ref().is_some_and(|sessions| !sessions.closed()) {
            if Instant::now() >= deadline {
                eprintln!("database sessions of a stopped test process are still open");
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
    }
}

struct Postgres {
    process: TestProcess,
    data: PathBuf,
    dsn: url::Url,
}

impl Postgres {
    fn start(root: &Path) -> Self {
        let data = root.join("pg");
        let socket = root.join("socket");
        fs::create_dir(&socket).unwrap();
        let mut init = Command::new("initdb");
        init.arg("-D").arg(&data).args([
            "-A",
            "trust",
            "-E",
            "UTF8",
            "--no-locale",
            "--username=forge_test",
        ]);
        if let Some(share) = env::var_os("PGSHAREDIR") {
            init.arg("-L").arg(share);
        }
        checked(&mut init);
        let pg_log = root.join("pg.log");
        let mut dsn = url::Url::parse("postgresql://forge_test@localhost:5432/postgres").unwrap();
        dsn.query_pairs_mut()
            .append_pair("host", socket.to_str().unwrap());
        let mut postgres = Self {
            process: TestProcess::start(
                Command::new("postgres")
                    .arg("-D")
                    .arg(&data)
                    .arg("-k")
                    .arg(&socket)
                    .args(["-p", "5432", "-c", "listen_addresses="]),
                &pg_log,
            ),
            data,
            dsn,
        };
        wait_for(15, "the disposable PostgreSQL instance", || {
            assert!(
                postgres.process.0.try_wait().unwrap().is_none(),
                "{}",
                fs::read_to_string(&pg_log).unwrap()
            );
            Command::new("pg_isready")
                .args(["-d", postgres.dsn.as_str(), "-t", "1"])
                .output()
                .unwrap()
                .status
                .success()
                .then_some(())
        });
        postgres
    }

    fn forge(&self) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_forge-server"));
        command.env("DATABASE_URL", self.dsn.as_str());
        command
    }

    fn stop_command(&self) -> Command {
        let mut command = Command::new("pg_ctl");
        command
            .arg("-D")
            .arg(&self.data)
            .args(["-m", "fast", "-t", "10", "-w", "stop"]);
        command
    }
}

impl Drop for Postgres {
    fn drop(&mut self) {
        if matches!(self.process.0.try_wait(), Ok(None)) {
            let _ = self.stop_command().output();
        }
    }
}

// The process may be between writes of the prefix, address and final newline.
fn listener_address(log: &str, prefix: &str) -> Option<std::net::SocketAddr> {
    log.split_inclusive('\n').find_map(|line| {
        let value = line.strip_suffix('\n')?.strip_prefix(prefix)?;
        let address = value
            .split_whitespace()
            .next()?
            .parse::<std::net::SocketAddr>()
            .ok()?;
        (address.ip().is_loopback() && address.port() != 0).then_some(address)
    })
}

#[test]
fn listener_address_waits_for_complete_loopback_lines() {
    let ssh = "SSH listening on 127.0.0.1:4201 (fingerprint)\n";
    let http = "Listening on 127.0.0.1:4202\n";
    let log = format!("{ssh}{http}");
    for end in 0..log.len() {
        assert!(listener_address(&log[..end], "Listening on ").is_none());
    }
    for end in 0..ssh.len() {
        assert!(listener_address(&ssh[..end], "SSH listening on ").is_none());
    }
    let http = listener_address(&log, "Listening on ").unwrap();
    let ssh = listener_address(&log, "SSH listening on ").unwrap();
    assert_eq!(http.port(), 4202);
    assert_eq!(ssh.port(), 4201);
    for invalid in ["", "127.0.0.1", "127.0.0.1:0", "192.0.2.1:1234"] {
        let line = format!("Listening on {invalid}\n");
        assert!(listener_address(&line, "Listening on ").is_none());
    }
}

fn serve(command: Command, root: &Path) -> (TestProcess, String) {
    serve_with_args(command, root, &[])
}

fn serve_with_args(mut command: Command, root: &Path, args: &[&str]) -> (TestProcess, String) {
    let app_log = root.join("app.log");
    let mut app = TestProcess::start(
        command
            .env_remove("FORGE_SSH_LISTEN")
            .args(["serve", "--listen", "127.0.0.1:0", "--repos"])
            .arg(root.join("repos"))
            .args(args),
        &app_log,
    );
    let address = wait_for(15, "the HTTP listener", || {
        let log = fs::read_to_string(&app_log).unwrap();
        assert!(app.0.try_wait().unwrap().is_none(), "{log}");
        listener_address(&log, "Listening on ")
    });
    (app, format!("http://{address}"))
}

#[test]
#[ignore = "requires local curl"]
fn request_failure_reports_only_the_curl_exit_code() {
    let result = std::panic::catch_unwind(|| {
        request(
            "http://127.0.0.1",
            "/private-path",
            &[
                "-H",
                "Private-Token: private-value",
                "--invalid-private-option",
            ],
        )
    });
    assert!(result.is_err_and(|failure| {
        failure
            .downcast_ref::<String>()
            .is_some_and(|message| message == "fixture curl failed with exit status: 2")
    }));
}

#[test]
fn malformed_response_keeps_fixture_bytes_out_of_diagnostics() {
    let value = "dummy-body-value";
    let mut body = value.as_bytes().to_vec();
    assert!(response_text(body.clone()) == value);
    body.push(0xff);
    let bytes = format!("{body:?}");
    let Err(failure) = std::panic::catch_unwind(|| response_text(body)) else {
        panic!("invalid UTF-8 must fail the fixture");
    };
    let message = failure.downcast_ref::<String>().unwrap();
    assert!(message.contains("fixture response is not valid UTF-8"));
    assert!(!message.contains(value));
    assert!(!message.contains(&bytes));
}

// FromUtf8Error's Debug output includes the entire response as a byte array.
#[track_caller]
fn response_text(body: Vec<u8>) -> String {
    String::from_utf8(body)
        .map_err(|error| error.utf8_error())
        .expect("fixture response is not valid UTF-8")
}

#[track_caller]
fn request(base: &str, path: &str, options: &[&str]) -> (u16, String) {
    let (status, body) = request_bytes(base, path, options);
    (status, response_text(body))
}

#[derive(Clone, Copy)]
struct Api<'a> {
    base: &'a str,
    user: &'a GitAccount,
}

impl<'a> Api<'a> {
    fn new(base: &'a str, user: &'a GitAccount) -> Self {
        Self { base, user }
    }

    // Paths can carry credentials and response bodies can contain private fixture data.
    #[track_caller]
    fn expect(self, method: &str, path: &str, payload: Option<Value>, expected: u16) -> String {
        let (status, body) = self.send(method, path, payload);
        assert!(
            status == expected,
            "expected HTTP {expected}, received HTTP {status}"
        );
        body
    }

    #[track_caller]
    fn send(self, method: &str, path: &str, payload: Option<Value>) -> (u16, String) {
        let header = if path.starts_with("/api/v4/") {
            &self.user.private
        } else {
            &self.user.basic
        };
        let mut options = vec!["--header", header, "-X", method];
        let payload = payload.map(|value| value.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        request(self.base, path, &options)
    }

    #[track_caller]
    fn get(self, path: &str) -> Value {
        serde_json::from_str(&self.expect("GET", path, None, 200)).unwrap()
    }

    #[track_caller]
    fn post(self, path: &str, payload: Value) -> Value {
        serde_json::from_str(&self.expect("POST", path, Some(payload), 201)).unwrap()
    }

    #[track_caller]
    fn graphql(self, query: &str, variables: Value) -> serde_json::Result<Value> {
        let payload = json!({"query":query,"variables":variables});
        let body = self.expect("POST", "/api/graphql", Some(payload), 200);
        serde_json::from_str(&body)
    }

    #[track_caller]
    fn put(self, path: &str, payload: Value) -> Value {
        serde_json::from_str(&self.expect("PUT", path, Some(payload), 200)).unwrap()
    }
}

#[track_caller]
fn request_bytes(base: &str, path: &str, options: &[&str]) -> (u16, Vec<u8>) {
    request_response(base, path, options, None)
}

#[track_caller]
fn request_with_headers(
    base: &str,
    path: &str,
    options: &[&str],
    headers_file: &Path,
) -> (u16, String, String) {
    let (status, body) = request_response(base, path, options, Some(headers_file));
    (
        status,
        fs::read_to_string(headers_file).unwrap(),
        response_text(body),
    )
}

#[track_caller]
fn request_response(
    base: &str,
    path: &str,
    options: &[&str],
    headers_file: Option<&Path>,
) -> (u16, Vec<u8>) {
    let mut curl = Command::new("curl");
    curl.args([
        "--silent",
        "--show-error",
        "--noproxy",
        "*",
        "--max-time",
        "5",
        "--write-out",
        "\n%{http_code}",
    ])
    .args(options);
    if let Some(file) = headers_file {
        curl.arg("--dump-header").arg(file);
    }
    let mut body = checked(curl.arg(format!("{base}{path}")));
    let separator = body.iter().rposition(|byte| *byte == b'\n').unwrap();
    let status = str::from_utf8(&body[separator + 1..])
        .unwrap()
        .parse()
        .unwrap();
    body.truncate(separator);
    (status, body)
}

fn header_value<'a>(headers: &'a str, name: &str) -> Option<&'a str> {
    headers.lines().rev().find_map(|line| {
        let (header, value) = line.split_once(':')?;
        header.eq_ignore_ascii_case(name).then(|| value.trim())
    })
}

fn assert_ready(base: &str, status: u16, expected: &Value) {
    wait_for(4, &format!("readiness {status} {expected}"), || {
        let (actual, body) = request(base, "/health/ready", &[]);
        (actual == status && serde_json::from_str::<Value>(&body).ok().as_ref() == Some(expected))
            .then_some(())
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn reports_independent_readiness_failures_and_exits_when_database_lease_is_lost() {
    let root = tempfile::Builder::new()
        .prefix("forge-ready-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let repos = root.path().join("repos");
    let mut command = postgres.forge();
    let revision = "a".repeat(40);
    command.env("GITCRAB_REVISION", &revision);
    let (mut app, base) = serve(command, root.path());
    let healthy = json!({"database": true, "storage": true});
    assert_ready(&base, 200, &healthy);
    let (_, headers) = request(&base, "/health/ready", &["--head"]);
    assert!(
        headers
            .to_ascii_lowercase()
            .lines()
            .any(|line| line == format!("x-gitcrab-revision: {revision}"))
    );
    let (status, body) = request(&base, "/-/readiness", &[]);
    assert_eq!(status, 200);
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), healthy);

    let hidden = root.path().join("moved-repositories");
    fs::rename(&repos, &hidden).unwrap();
    assert_ready(&base, 503, &json!({"database": true, "storage": false}));
    assert_eq!(request(&base, "/health", &[]).0, 200);
    assert_eq!(request(&base, "/-/liveness", &[]).0, 200);
    fs::rename(hidden, repos).unwrap();
    assert_ready(&base, 200, &healthy);

    // Break the catalog query while PostgreSQL and the lease connection remain up.
    let sql = |statement| {
        checked(Command::new("psql").args([
            "-Xq",
            postgres.dsn.as_str(),
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]));
    };
    sql("ALTER TABLE public.projects RENAME TO offline_projects");
    assert_ready(&base, 503, &json!({"database": false, "storage": true}));
    assert_eq!(
        request(&base, "/-/health", &["--header", "Cookie: ignored=fixture"]),
        (200, "GitLab OK".to_owned())
    );
    sql("ALTER TABLE public.offline_projects RENAME TO projects");
    assert_ready(&base, 200, &healthy);

    checked(&mut postgres.stop_command());
    let exit = wait_for(12, "Forge to exit after the loss of its lease", || {
        app.0.try_wait().unwrap()
    });
    assert!(!exit.success());
    assert!(
        fs::read_to_string(root.path().join("app.log"))
            .unwrap()
            .contains("maintenance connection")
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rejects_fixed_and_chunked_pushes_over_the_wire_limit_and_allows_retry() {
    let root = tempfile::Builder::new()
        .prefix("forge-git-size-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let token = checked(postgres.forge().args(["create-user", "tester"]));
    let token = str::from_utf8(&token).unwrap().trim();
    let authorization = format!(
        "Authorization: Basic {}",
        STANDARD.encode(format!("tester:{token}"))
    );
    let header = root.path().join("authorization");
    fs::write(&header, format!("{authorization}\n")).unwrap();
    let header = format!("@{}", header.display());
    let config = root.path().join("gitconfig");
    fs::write(
        &config,
        format!("[http]\n    extraHeader = {authorization}\n"),
    )
    .unwrap();
    let git = |directory: &Path| {
        let mut command = Command::new("git");
        command
            .current_dir(directory)
            .env("GIT_CONFIG_GLOBAL", &config)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0");
        command
    };

    let seed = root.path().join("seed");
    checked(git(root.path()).args(["init", "-b", "main"]).arg(&seed));
    let mut sample = vec![0; 192 * 1024];
    StdRng::seed_from_u64(1962).fill_bytes(&mut sample);
    fs::write(seed.join("sample.bin"), sample).unwrap();
    checked(git(&seed).args(["add", "sample.bin"]));
    checked(git(&seed).args([
        "-c",
        "user.name=Load Test",
        "-c",
        "user.email=load@example.invalid",
        "commit",
        "-m",
        "binary fixture",
    ]));
    let sha = checked(git(&seed).args(["rev-parse", "HEAD"]));
    let expected_ref = format!(
        "{}\trefs/heads/main\n",
        str::from_utf8(&sha).unwrap().trim()
    );
    let clients = [("fixed", "1048576"), ("chunked", "4096")];
    for (name, _) in clients {
        checked(
            git(root.path())
                .args(["clone", "--quiet"])
                .arg(&seed)
                .arg(name),
        );
    }

    for (limit, accept) in [(32_768, false), (524_288, true)] {
        let mut forge = postgres.forge();
        forge.env("FORGE_MAX_GIT_REQUEST_BYTES", limit.to_string());
        let (_app, base) = serve(forge, root.path());
        for (name, buffer) in clients {
            if !accept {
                let (status, body) = request(
                    &base,
                    "/api/v4/projects",
                    &[
                        "--header",
                        &header,
                        "--json",
                        &json!({"name": name}).to_string(),
                    ],
                );
                assert_eq!(status, 201, "{body}");
            }
            let client = root.path().join(name);
            let url = format!("{base}/tester/{name}.git");
            let trace = root.path().join(format!("{name}-{limit}-http.log"));
            let push = git(&client)
                .env("GIT_TRACE_CURL", &trace)
                .env("GIT_TRACE_CURL_NO_DATA", "1")
                .env("GIT_TRACE_REDACT", "1")
                .args([
                    "-c",
                    &format!("http.postBuffer={buffer}"),
                    "push",
                    &url,
                    "HEAD:refs/heads/main",
                ])
                .output()
                .unwrap();
            let trace = fs::read_to_string(trace).unwrap();
            assert_eq!(
                trace.contains("=> Send header: Transfer-Encoding: chunked"),
                name == "chunked",
                "unexpected request framing for {name}"
            );
            let fixed_length = trace.lines().any(|line| {
                line.split_once("=> Send header: Content-Length: ")
                    .and_then(|(_, length)| length.parse::<usize>().ok())
                    .is_some_and(|length| length > 32_768)
            });
            assert_eq!(
                fixed_length,
                name == "fixed",
                "unexpected length for {name}"
            );
            let refs = checked(git(&client).args(["ls-remote", "--heads", &url]));
            let stderr = String::from_utf8_lossy(&push.stderr);
            if accept {
                assert!(push.status.success(), "{name}: {stderr}");
                assert_eq!(refs.as_slice(), expected_ref.as_bytes(), "{name}");
            } else {
                assert!(
                    !push.status.success() && stderr.contains("413"),
                    "{name}: {stderr}"
                );
                assert!(refs.is_empty(), "{name} unexpectedly published refs");
            }
        }
    }
}

struct GitAccount {
    basic: String,
    private: String,
    bearer: String,
    git_config: PathBuf,
}

impl GitAccount {
    fn create(postgres: &Postgres, root: &Path, base: &str, name: &str) -> Self {
        let bytes = checked(postgres.forge().args(["create-user", name]));
        let token = str::from_utf8(&bytes).unwrap().trim();
        Self::with_token(root, base, name, token)
    }

    fn with_token(root: &Path, base: &str, name: &str, token: &str) -> Self {
        let basic = format!(
            "Authorization: Basic {}",
            STANDARD.encode(format!("{name}:{token}"))
        );
        let header_file = |suffix, header: &str| {
            let path = root.join(format!("{name}.{suffix}"));
            fs::write(&path, format!("{header}\n")).unwrap();
            format!("@{}", path.display())
        };
        let account = Self {
            basic: header_file("basic", &basic),
            private: header_file("private", &format!("PRIVATE-TOKEN: {token}")),
            bearer: header_file("bearer", &format!("Authorization: Bearer {token}")),
            git_config: root.join(format!("{name}.gitconfig")),
        };
        account.bind_git(base);
        account
    }

    fn bind_git(&self, base: &str) {
        let header = fs::read_to_string(self.basic.strip_prefix('@').unwrap()).unwrap();
        let basic = header.trim_end();
        fs::write(
            &self.git_config,
            format!(
                "[user]\n    name = Forge Test\n    email = test@example.invalid\n\
                 [http \"{base}/\"]\n    extraHeader = {basic}\n"
            ),
        )
        .unwrap();
    }

    fn git(&self, directory: &Path) -> Command {
        let mut git = Command::new("git");
        git.current_dir(directory)
            .env("GIT_CONFIG_GLOBAL", &self.git_config)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env_remove("GIT_CONFIG_COUNT")
            .env_remove("GIT_CONFIG_PARAMETERS");
        git
    }
}
