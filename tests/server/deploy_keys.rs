use super::{Postgres, TestProcess, checked, request, serve, wait_for};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::Command,
};

pub(super) fn auth_for(postgres: &Postgres, user: &str) -> tempfile::NamedTempFile {
    let output = checked(postgres.forge().args(["create-user", user]));
    let token = std::str::from_utf8(&output).unwrap().trim();
    let mut headers = tempfile::NamedTempFile::new().unwrap();
    let basic = STANDARD.encode(format!("{user}:{token}"));
    writeln!(headers, "Authorization: Basic {basic}").unwrap();
    headers
}

pub(super) fn api(
    base: &str,
    route: &str,
    auth: &tempfile::NamedTempFile,
    method: &str,
    body: Option<Value>,
    status: u16,
) -> Value {
    let header = format!("@{}", auth.path().display());
    let mut options = vec!["-X", method, "-H", header.as_str()];
    if method == "POST"
        && route == "/api/v4/projects"
        && std::env::var("FORGE_TEST_CE_URL").is_ok_and(|url| base == url.trim_end_matches('/'))
    {
        // A cold CE instance can take longer than five seconds to create a project.
        options.extend(["--max-time", "30"]);
    }
    let data = body.map(|body| body.to_string());
    if let Some(data) = data.as_deref() {
        options.extend(["-H", "Content-Type: application/json", "--data", data]);
    }
    let (observed, reply) = request(base, route, &options);
    assert_eq!(observed, status, "unexpected {method} status");
    if reply.is_empty() || status >= 400 {
        Value::Null
    } else {
        serde_json::from_str(&reply).unwrap()
    }
}

pub(super) fn keypair(root: &Path, name: &str) -> (PathBuf, String) {
    let private = root.join(name);
    checked(
        Command::new("ssh-keygen")
            .args(["-q", "-t", "ed25519", "-N", "", "-f"])
            .arg(&private),
    );
    let public = fs::read_to_string(private.with_extension("pub")).unwrap();
    (private, public.trim().to_owned())
}

fn fingerprint(private: &Path) -> String {
    let output = checked(
        Command::new("ssh-keygen")
            .args(["-E", "sha256", "-lf"])
            .arg(private.with_extension("pub")),
    );
    std::str::from_utf8(&output)
        .unwrap()
        .split_whitespace()
        .nth(1)
        .unwrap()
        .strip_prefix("SHA256:")
        .unwrap()
        .to_owned()
}

#[test]
#[ignore = "requires local PostgreSQL executables, ssh-keygen and curl"]
fn qa_user_key_form_and_json_share_the_same_registration() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let owner = auth_for(&postgres, "alice");
    let (_app, base) = serve(postgres.forge(), root.path());
    let (_, public) = keypair(root.path(), "personal");
    let route = "/api/v4/user/keys";
    let (status, body) = request(
        &base,
        route,
        &[
            "-H",
            &format!("@{}", owner.path().display()),
            "--data-urlencode",
            "title=QA: key + 1",
            "--data-urlencode",
            &format!("key={public}"),
            "--data-urlencode",
            "expires_at=2099-12-31",
        ],
    );
    assert_eq!(status, 201);
    let key: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(key["title"], "QA: key + 1");
    assert_eq!(key["expires_at"], "2099-12-31T00:00:00Z");
    api(
        &base,
        route,
        &owner,
        "POST",
        Some(json!({"title":"duplicate","key":public})),
        422,
    );
    assert_eq!(api(&base, route, &owner, "GET", None, 200), json!([key]));
}

pub(super) fn git_ssh(root: &Path, ssh_config: &Path) -> Command {
    let mut git = Command::new("git");
    git.current_dir(root)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_SSH_VARIANT", "ssh")
        .env(
            "GIT_SSH_COMMAND",
            format!("ssh -F {}", ssh_config.display()),
        );
    git
}

fn assert_git_denied(command: &mut Command) {
    assert!(!command.output().unwrap().status.success());
}

pub(super) fn ssh_config_for(known_hosts: &Path, private: &Path) -> PathBuf {
    let ssh_config = private.with_extension("ssh_config");
    fs::write(
        &ssh_config,
        format!(
            "Host *\n  HostKeyAlias forge-deploy-test\n  StrictHostKeyChecking yes\n  UserKnownHostsFile {}\n  GlobalKnownHostsFile /dev/null\n  IdentityFile {}\n  IdentitiesOnly yes\n  BatchMode yes\n  ConnectTimeout 5\n",
            known_hosts.display(), private.display(),
        ),
    )
    .unwrap();
    ssh_config
}
fn commit_for_push(client: &Path, ssh_config: &Path, title: &str) {
    checked(git_ssh(client, ssh_config).args([
        "-c",
        "user.name=Deploy fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        title,
    ]));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, OpenSSH and curl"]
fn project_deploy_key_grants_gate_git_over_ssh() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "alice");
    let maintainer = auth_for(&postgres, "maintainer");
    let developer = auth_for(&postgres, "developer");
    let log_path = root.join("forge.log");
    let repos = root.join("repos");
    let mut app = TestProcess::start(
        postgres
            .forge()
            .args([
                "serve",
                "--listen",
                "127.0.0.1:0",
                "--ssh-listen",
                "127.0.0.1:0",
                "--repos",
            ])
            .arg(&repos),
        &log_path,
    );
    let (base, ssh_address) = wait_for(15, "Forge HTTP and SSH listeners", || {
        assert!(app.0.try_wait().unwrap().is_none());
        let log = fs::read_to_string(&log_path).unwrap();
        let http = log
            .lines()
            .find_map(|line| line.strip_prefix("Listening on "))?;
        let ssh = log
            .lines()
            .find_map(|line| line.strip_prefix("SSH listening on "))?;
        Some((
            format!("http://{http}"),
            ssh.split_whitespace().next()?.to_owned(),
        ))
    });

    let mut project_ids = Vec::new();
    for name in ["first", "second", "unrelated"] {
        let project = api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({"name": name, "visibility": "private", "initialize_with_readme": true})),
            201,
        );
        project_ids.push(project["id"].as_i64().unwrap());
        api(
            &base,
            &format!("/api/projects/alice/{name}/members/maintainer"),
            &owner,
            "PUT",
            Some(json!({"role": "maintainer"})),
            204,
        );
    }

    let (deploy_private, deploy_public) = keypair(root, "deploy");
    let (_, personal_public) = keypair(root, "personal");
    api(
        &base,
        "/api/ssh-keys",
        &maintainer,
        "POST",
        Some(json!({"title": "Personal", "public_key": personal_public})),
        201,
    );

    let first = format!("/api/v4/projects/{}/deploy_keys", project_ids[0]);
    let first_alias = "/api/v4/projects/alice%2Ffirst/deploy_keys";
    let second = format!("/api/v4/projects/{}/deploy_keys", project_ids[1]);
    api(
        &base,
        &first,
        &maintainer,
        "POST",
        Some(json!({"title": "Personal collision", "key": personal_public})),
        400,
    );
    let deploy_request = json!({"title": "Automation", "key": deploy_public});
    let key = api(
        &base,
        &first,
        &maintainer,
        "POST",
        Some(deploy_request.clone()),
        201,
    );
    let key_id = key["id"].as_i64().unwrap();
    assert_eq!(key["can_push"], false);
    let first_key = format!("{first}/{key_id}");
    let second_key = format!("{second}/{key_id}");
    let duplicate = api(
        &base,
        first_alias,
        &maintainer,
        "POST",
        Some(deploy_request),
        201,
    );
    assert_eq!(duplicate["id"], key_id);
    assert_eq!(duplicate["can_push"], false);
    let list = api(&base, first_alias, &maintainer, "GET", None, 200);
    assert_eq!(list.as_array().unwrap().len(), 1);
    assert_eq!(list[0]["id"], key_id);
    api(
        &base,
        "/api/ssh-keys",
        &maintainer,
        "POST",
        Some(json!({"title": "Deploy collision", "public_key": deploy_public})),
        409,
    );
    let enabled = api(
        &base,
        &format!("{second_key}/enable"),
        &maintainer,
        "POST",
        None,
        201,
    );
    assert_eq!(enabled["id"], key_id);
    assert_eq!(
        api(&base, &second_key, &maintainer, "GET", None, 200)["can_push"],
        false
    );

    let host_public = checked(
        Command::new("ssh-keygen")
            .args(["-y", "-f"])
            .arg(repos.join(".forge-ssh-host-key")),
    );
    let known_hosts = root.join("known_hosts");
    fs::write(
        &known_hosts,
        [b"forge-deploy-test ".as_slice(), &host_public].concat(),
    )
    .unwrap();
    let ssh_config = ssh_config_for(&known_hosts, &deploy_private);
    let remote = |name| format!("ssh://git@{ssh_address}/alice/{name}.git");
    let first_remote = remote("first");
    let second_remote = remote("second");
    let client = root.join("client");
    checked(
        git_ssh(root, &ssh_config)
            .args(["clone", "--quiet", &first_remote])
            .arg(&client),
    );
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &second_remote]));
    assert_git_denied(git_ssh(root, &ssh_config).args(["ls-remote", &remote("unrelated")]));
    commit_for_push(&client, &ssh_config, "Development push");
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/read-only",
    ]));
    let writable = api(
        &base,
        &first_key,
        &maintainer,
        "PUT",
        Some(json!({"can_push":true})),
        200,
    );
    assert_eq!(writable["can_push"], true);
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/unprotected",
    ]));
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &second_remote,
        "HEAD:refs/heads/read-only",
    ]));

    api(
        &base,
        &format!("/api/v4/projects/{}/protected_branches", project_ids[0]),
        &maintainer,
        "POST",
        Some(json!({"name":"blocked","push_access_level":0})),
        201,
    );
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/blocked",
    ]));
    assert!(
        checked(git_ssh(root, &ssh_config).args([
            "ls-remote",
            &first_remote,
            "refs/heads/blocked"
        ]))
        .is_empty()
    );

    let named = "refs/heads/named-deploy-key";
    let rules = format!("/api/v4/projects/{}/protected_branches", project_ids[0]);
    let rule = api(
        &base,
        &rules,
        &maintainer,
        "POST",
        Some(json!({"name":"named-deploy-key","allowed_to_push":[{"deploy_key_id":key_id}]})),
        201,
    );
    let entry = &rule["push_access_levels"][0];
    assert!(entry["id"].as_i64().is_some_and(|id| id > 0));
    assert_eq!(entry["deploy_key_id"], key_id);
    assert_eq!(entry["access_level"], 40);
    assert!(
        entry["access_level_description"]
            .as_str()
            .is_some_and(|text| !text.is_empty())
    );

    api(
        &base,
        "/api/projects/alice/first/members/developer",
        &owner,
        "PUT",
        Some(json!({"role":"writer"})),
        204,
    );
    let (developer_private, developer_public) = keypair(root, "developer");
    api(
        &base,
        "/api/ssh-keys",
        &developer,
        "POST",
        Some(json!({"title":"Developer","public_key":developer_public})),
        201,
    );
    let developer_config = ssh_config_for(&known_hosts, &developer_private);
    let mut additional = Vec::new();
    for (name, creator) in [("same-creator", &maintainer), ("other-creator", &owner)] {
        let (private, public) = keypair(root, name);
        let key = api(
            &base,
            &first,
            creator,
            "POST",
            Some(json!({"title":name,"key":public,"can_push":true})),
            201,
        );
        assert_eq!(key["can_push"], true);
        let config = ssh_config_for(&known_hosts, &private);
        checked(git_ssh(&client, &config).args([
            "push",
            &first_remote,
            &format!("HEAD:refs/heads/{name}"),
        ]));
        additional.push(config);
    }
    let [same_creator_config, other_creator_config] = additional.as_slice() else {
        unreachable!()
    };
    checked(git_ssh(&client, &developer_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/developer-control",
    ]));
    let push_named = |config: &Path| {
        let mut command = git_ssh(&client, config);
        command.args(["push", &first_remote, &format!("HEAD:{named}")]);
        command
    };
    let named_ref =
        || checked(git_ssh(root, same_creator_config).args(["ls-remote", &first_remote, named]));
    checked(&mut push_named(&ssh_config));
    assert!(!named_ref().is_empty());
    let before_denials = named_ref();
    commit_for_push(&client, &ssh_config, "Next protected push");
    assert_git_denied(&mut push_named(other_creator_config));
    assert_git_denied(&mut push_named(&developer_config));
    assert_eq!(named_ref(), before_denials);
    checked(&mut push_named(same_creator_config));

    let membership = "/api/projects/alice/first/members/maintainer";
    api(
        &base,
        membership,
        &owner,
        "PUT",
        Some(json!({"role":"reader"})),
        204,
    );
    commit_for_push(
        &client,
        &ssh_config,
        "Push by key after creator becomes Reporter",
    );
    checked(&mut push_named(&ssh_config));
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/reporter-key",
    ]));
    api(&base, membership, &owner, "DELETE", None, 204);
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &first_remote]));
    commit_for_push(
        &client,
        &ssh_config,
        "Push after creator loses private project access",
    );
    assert_git_denied(&mut push_named(&ssh_config));
    api(
        &base,
        membership,
        &owner,
        "PUT",
        Some(json!({"role":"maintainer"})),
        204,
    );

    let preserved = named_ref();
    commit_for_push(&client, &ssh_config, "Push after grant change");
    api(&base, &first_key, &maintainer, "DELETE", None, 204);
    assert_git_denied(git_ssh(root, &ssh_config).args(["ls-remote", &first_remote]));
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &second_remote]));
    assert_git_denied(&mut push_named(same_creator_config));
    assert_eq!(named_ref(), preserved);

    let recreate = json!({"title":"Automation","key":deploy_public,"can_push":true});
    let reattached = api(
        &base,
        &first,
        &maintainer,
        "POST",
        Some(recreate.clone()),
        201,
    );
    assert_eq!(reattached["id"], key_id);
    assert_eq!(reattached["can_push"], true);
    checked(&mut push_named(same_creator_config));

    let preserved = named_ref();
    commit_for_push(&client, &ssh_config, "Push after last grant removal");
    api(&base, &first_key, &maintainer, "DELETE", None, 204);
    api(&base, &second_key, &maintainer, "DELETE", None, 204);
    assert_git_denied(git_ssh(root, &ssh_config).args(["ls-remote", &second_remote]));
    let recreated = api(&base, &first, &maintainer, "POST", Some(recreate), 201);
    let replacement_id = recreated["id"].as_i64().unwrap();
    assert_ne!(replacement_id, key_id);
    assert_eq!(recreated["can_push"], true);
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/recreated-control",
    ]));
    assert_git_denied(&mut push_named(&ssh_config));
    assert_git_denied(&mut push_named(same_creator_config));
    assert_eq!(named_ref(), preserved);
    api(
        &base,
        &format!("{first}/{replacement_id}"),
        &maintainer,
        "DELETE",
        None,
        204,
    );
    assert_git_denied(git_ssh(root, &ssh_config).args(["ls-remote", &first_remote]));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, OpenSSH and curl"]
fn imports_deploy_key_grants_offline_without_resurrecting_local_removals() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "alice");
    let _creator_credentials = auth_for(&postgres, "local-creator");
    let repos = root.join("repos");
    let log_path = root.join("forge-import.log");
    let accounts = root.join("accounts.ndjson");
    let existing = root.join("users.tsv");
    fs::write(
        &accounts,
        format!(
            "{}\n",
            json!({"id":701,"username":"old-creator","name":"Source creator","state":"active",
                   "user_type":0,"external":false,"verified_primary_email":null})
        ),
    )
    .unwrap();
    fs::write(&existing, "701\tlocal-creator\n").unwrap();
    checked(
        postgres
            .forge()
            .args([
                "import-accounts",
                "--source-instance",
                "ce-deploy",
                "--source",
            ])
            .arg(&accounts)
            .arg("--existing")
            .arg(&existing),
    );

    let start = || {
        let mut app = TestProcess::start(
            postgres
                .forge()
                .args([
                    "serve",
                    "--listen",
                    "127.0.0.1:0",
                    "--ssh-listen",
                    "127.0.0.1:0",
                    "--repos",
                ])
                .arg(&repos),
            &log_path,
        );
        let (base, ssh) = wait_for(15, "Forge HTTP and SSH listeners", || {
            assert!(app.0.try_wait().unwrap().is_none());
            let log = fs::read_to_string(&log_path).unwrap();
            let http = log
                .lines()
                .find_map(|line| line.strip_prefix("Listening on "))?;
            let ssh = log
                .lines()
                .find_map(|line| line.strip_prefix("SSH listening on "))?;
            Some((
                format!("http://{http}"),
                ssh.split_whitespace().next()?.to_owned(),
            ))
        });
        (app, base, ssh)
    };
    let (private, public) = keypair(root, "imported");
    let (other_private, other_public) = keypair(root, "other-imported");
    let (changed_private, changed_public) = keypair(root, "changed-imported");
    let row = |project: i64, id: i64, key: &str, fingerprint: &str, can_push: bool| {
        json!({
            "project_id": project, "id": id, "user_id": 701, "title": "Imported automation",
            "key": key, "fingerprint_sha256": fingerprint, "can_push": can_push,
            "created_at": "2025-01-02T03:04:05Z", "last_used_at": "2025-01-03T03:04:05Z", "expires_at": null
        })
    };
    let first_row = row(4101, 9001, &public, &fingerprint(&private), true);
    let second_row = row(4102, 9001, &public, &fingerprint(&private), false);
    let first_source = root.join("first.ndjson");
    let second_source = root.join("second.ndjson");
    let changed_source = root.join("changed.ndjson");
    fs::write(&first_source, format!("{first_row}\n")).unwrap();
    fs::write(&second_source, format!("{second_row}\n")).unwrap();
    let new_before_error = row(
        4101,
        9000,
        &other_public,
        &fingerprint(&other_private),
        true,
    );
    let changed_binding = row(
        4101,
        9001,
        &changed_public,
        &fingerprint(&changed_private),
        true,
    );
    fs::write(
        &changed_source,
        format!("{new_before_error}\n{changed_binding}\n"),
    )
    .unwrap();

    let import = |name: &str, project: &str, source: &Path| {
        let mut command = postgres.forge();
        command
            .args([
                "import-deploy-keys",
                "--owner",
                "alice",
                "--name",
                name,
                "--source-project",
                project,
                "--source-instance",
                "ce-deploy",
                "--source",
            ])
            .arg(source);
        command
    };
    let refused = |command: &mut Command| {
        assert!(!command.output().unwrap().status.success());
    };
    let counts = |command: &mut Command, imported, matched, removed, locally_modified| {
        let result: Value = serde_json::from_slice(&checked(command)).unwrap();
        assert_eq!(result["imported"], imported);
        assert_eq!(result["matched"], matched);
        assert_eq!(result["removed"], removed);
        assert_eq!(result["locally_modified"], locally_modified);
    };

    let protected_source = root.join("first-protected.ndjson");
    let read_only_protected_source = root.join("second-protected.ndjson");
    let branches = |project_id| {
        // Initialized projects have the CE default-branch policy before any custom rules.
        let default = json!({
            "project_id": project_id, "id": 8100, "name": "main",
            "created_at": "2025-01-02T03:04:05", "updated_at": "2025-01-02T03:04:05",
            "code_owner_approval_required": false, "allow_force_push": false,
            "push_access_levels": [
                {"id": 8199, "protected_branch_id": 8100, "access_level": 40,
                 "user_id": null, "group_id": null, "deploy_key_id": null}
            ],
            "merge_access_levels": [
                {"id": 8200, "protected_branch_id": 8100, "access_level": 40,
                 "user_id": null, "group_id": null, "deploy_key_id": null}
            ],
            "unprotect_access_levels": []
        });
        let deploy = json!({
            "project_id": project_id, "id": 8101, "name": "imported-protected",
            "created_at": "2025-01-02T03:04:05", "updated_at": "2025-01-02T03:04:05",
            "code_owner_approval_required": false, "allow_force_push": false,
            "push_access_levels": [
                {"id": 8201, "protected_branch_id": 8101, "access_level": 40,
                 "user_id": null, "group_id": null, "deploy_key_id": 9001}
            ],
            "merge_access_levels": [
                {"id": 8202, "protected_branch_id": 8101, "access_level": 40,
                 "user_id": null, "group_id": null, "deploy_key_id": null}
            ],
            "unprotect_access_levels": []
        });
        format!("{default}\n{deploy}\n")
    };
    fs::write(&protected_source, branches(4101)).unwrap();
    fs::write(&read_only_protected_source, branches(4102)).unwrap();
    let protection = |name: &str, project: &str, source: &Path| {
        let mut command = postgres.forge();
        command
            .args([
                "import-protected-branches",
                "--owner",
                "alice",
                "--name",
                name,
                "--source-project",
                project,
                "--source-instance",
                "ce-deploy",
                "--source",
            ])
            .arg(source)
            .arg("--repos")
            .arg(&repos);
        command
    };

    let (app, base, _) = start();
    let create = |name: &str| {
        let project = api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({"name":name,"visibility":"private","initialize_with_readme":true})),
            201,
        );
        api(
            &base,
            &format!("/api/projects/alice/{name}/members/local-creator"),
            &owner,
            "PUT",
            Some(json!({"role":"reader"})),
            204,
        );
        let project_id = project["id"].as_i64().unwrap();
        api(
            &base,
            &format!("/api/v4/projects/{project_id}/protected_branches"),
            &owner,
            "POST",
            Some(json!({"name":"imported-protected","push_access_level":0})),
            201,
        );
        project_id
    };
    let first_id = create("first");
    let second_id = create("second");
    let first = format!("/api/v4/projects/{first_id}/deploy_keys");
    let second = format!("/api/v4/projects/{second_id}/deploy_keys");
    let first_protected =
        format!("/api/v4/projects/{first_id}/protected_branches/imported-protected");
    let second_protected =
        format!("/api/v4/projects/{second_id}/protected_branches/imported-protected");
    refused(&mut import("first", "4101", &first_source));
    assert_eq!(api(&base, &first, &owner, "GET", None, 200), json!([]));
    drop(app);
    refused(&mut import("missing", "4101", &first_source));
    refused(&mut import("first", "4101", &second_source));
    counts(
        &mut import("first", "4101", &first_source),
        1_i64,
        0_i64,
        0_i64,
        0_i64,
    );
    counts(&mut import("first", "4101", &first_source), 0, 1, 0, 0);
    counts(&mut import("second", "4102", &second_source), 1, 0, 0, 0);
    counts(&mut import("second", "4102", &second_source), 0, 1, 0, 0);
    refused(&mut import("second", "4101", &first_source));
    refused(&mut import("first", "4101", &changed_source));

    refused(&mut protection("second", "4101", &protected_source));
    refused(&mut protection(
        "second",
        "4102",
        &read_only_protected_source,
    ));
    refused(&mut protection(
        "first",
        "4101",
        &read_only_protected_source,
    ));
    let report =
        |command: &mut Command| -> Value { serde_json::from_slice(&checked(command)).unwrap() };
    let applied = report(&mut protection("first", "4101", &protected_source));
    assert_eq!(applied["action"], "imported");
    assert_ne!(applied["baseline_sha256"], applied["final_sha256"]);
    for (flag, action) in [(None, "matched"), (Some("--verify-target"), "verified")] {
        let mut command = protection("first", "4101", &protected_source);
        command.args(flag);
        let repeated = report(&mut command);
        assert_eq!(repeated["action"], action);
        assert_eq!(repeated["baseline_sha256"], applied["baseline_sha256"]);
        assert_eq!(repeated["final_sha256"], applied["final_sha256"]);
    }

    let (app, base, address) = start();
    let first_keys = api(&base, &first, &owner, "GET", None, 200);
    let second_keys = api(&base, &second, &owner, "GET", None, 200);
    assert_eq!(first_keys.as_array().unwrap().len(), 1);
    assert_eq!(second_keys.as_array().unwrap().len(), 1);
    let key_id = first_keys[0]["id"].as_i64().unwrap();
    assert_eq!(second_keys[0]["id"], key_id);
    assert_ne!(key_id, 9001);
    let first_rule = api(&base, &first_protected, &owner, "GET", None, 200);
    let first_rules = first_rule["push_access_levels"].as_array().unwrap();
    assert_eq!(first_rules.len(), 1);
    assert_eq!(first_rules[0]["deploy_key_id"], key_id);
    let second_rule = api(&base, &second_protected, &owner, "GET", None, 200);
    let second_rules = second_rule["push_access_levels"].as_array().unwrap();
    assert_eq!(second_rules.len(), 1);
    assert_eq!(second_rules[0]["access_level"], 0);
    assert!(second_rules[0]["deploy_key_id"].is_null());
    assert_eq!(first_keys[0]["can_push"], true);
    assert_eq!(second_keys[0]["can_push"], false);
    assert_eq!(first_keys[0]["title"], "Imported automation");
    assert_eq!(first_keys[0]["created_at"], "2025-01-02T03:04:05.000Z");
    assert_eq!(first_keys[0]["last_used_at"], "2025-01-03T03:04:05.000Z");

    let host_public = checked(
        Command::new("ssh-keygen")
            .args(["-y", "-f"])
            .arg(repos.join(".forge-ssh-host-key")),
    );
    let known_hosts = root.join("known_hosts");
    fs::write(
        &known_hosts,
        [b"forge-deploy-test ".as_slice(), &host_public].concat(),
    )
    .unwrap();
    let ssh_config = ssh_config_for(&known_hosts, &private);
    let client = root.join("import-client");
    let first_remote = format!("ssh://git@{address}/alice/first.git");
    let second_remote = format!("ssh://git@{address}/alice/second.git");
    checked(
        git_ssh(root, &ssh_config)
            .args(["clone", "--quiet", &first_remote])
            .arg(&client),
    );
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &second_remote]));
    commit_for_push(&client, &ssh_config, "Imported key push");
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/imported",
    ]));
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &second_remote,
        "HEAD:refs/heads/denied",
    ]));
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/imported-protected",
    ]));
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &second_remote,
        "HEAD:refs/heads/imported-protected",
    ]));
    let first_membership = "/api/projects/alice/first/members/local-creator";
    api(&base, first_membership, &owner, "DELETE", None, 204);
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &first_remote]));
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &first_remote,
        "HEAD:refs/heads/denied-after-membership-removal",
    ]));
    assert!(
        checked(git_ssh(root, &ssh_config).args([
            "ls-remote",
            &first_remote,
            "refs/heads/denied-after-membership-removal",
        ]))
        .is_empty()
    );

    api(
        &base,
        &format!("{first}/{key_id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    api(
        &base,
        &format!("{second}/{key_id}"),
        &owner,
        "PUT",
        Some(json!({"can_push":true})),
        200,
    );
    drop(app);
    counts(&mut import("first", "4101", &first_source), 0, 0, 1, 0);
    refused(&mut protection("first", "4101", &protected_source));
    counts(&mut import("second", "4102", &second_source), 0, 0, 0, 1);

    let (_app, base, address) = start();
    assert_eq!(api(&base, &first, &owner, "GET", None, 200), json!([]));
    let second_keys = api(&base, &second, &owner, "GET", None, 200);
    assert_eq!(second_keys[0]["id"], key_id);
    assert_eq!(second_keys[0]["can_push"], true);
    let first_remote = format!("ssh://git@{address}/alice/first.git");
    let second_remote = format!("ssh://git@{address}/alice/second.git");
    assert_git_denied(git_ssh(root, &ssh_config).args(["ls-remote", &first_remote]));
    checked(git_ssh(root, &ssh_config).args(["ls-remote", &second_remote]));
    assert_git_denied(git_ssh(&client, &ssh_config).args([
        "push",
        &second_remote,
        "HEAD:refs/heads/imported-protected",
    ]));
    assert!(
        checked(git_ssh(root, &ssh_config).args([
            "ls-remote",
            &second_remote,
            "refs/heads/imported-protected",
        ]))
        .is_empty()
    );
    checked(git_ssh(&client, &ssh_config).args([
        "push",
        &second_remote,
        "HEAD:refs/heads/still-authorized",
    ]));
}

#[test]
#[ignore = "requires local PostgreSQL executables, ssh-keygen and curl"]
fn a_shared_deploy_key_needs_an_eligible_creator_for_each_project() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "alice");
    let accounts = |state: &str| {
        let path = root.join("accounts.ndjson");
        let row = json!({
            "id": 701, "username": "creator", "name": "Creator", "state": state, "user_type": 0,
            "external": false,
        });
        fs::write(&path, format!("{row}\n")).unwrap();
        let mut command = postgres.forge();
        command.args(["import-accounts", "--source-instance", "ce-deploy"]);
        checked(command.arg("--source").arg(path));
    };
    accounts("active");
    let (app, base) = serve(postgres.forge(), root);
    for name in ["first", "second"] {
        let project = json!({"name": name});
        api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(project),
            201,
        );
    }
    // Deploy keys are imported while the server is stopped.
    drop(app);

    let (private, public) = keypair(root, "shared");
    let import = |name: &str, project: i64| {
        let row = json!({
            "project_id": project, "id": 9001, "user_id": 701, "title": "Shared automation",
            "key": public, "fingerprint_sha256": fingerprint(&private), "can_push": true,
            "created_at": "2025-01-02T03:04:05Z", "last_used_at": null, "expires_at": null,
        });
        let source = root.join(format!("{name}.ndjson"));
        fs::write(&source, format!("{row}\n")).unwrap();
        let mut command = postgres.forge();
        command
            .args(["import-deploy-keys", "--owner", "alice", "--name", name])
            .args(["--source-instance", "ce-deploy", "--source-project"])
            .arg(project.to_string())
            .arg("--source")
            .arg(source);
        command
    };
    let action = |command: &mut Command| {
        let report: Value = serde_json::from_slice(&checked(command)).unwrap();
        report["keys"][0]["action"].clone()
    };
    let sql = |query: &str| {
        let mut psql = Command::new("psql");
        psql.args(["-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query]);
        let output = checked(psql.arg(postgres.dsn.as_str()));
        String::from_utf8(output).unwrap().trim().to_owned()
    };
    let refused = |grants: &str| {
        let output = import("second", 4102).output().unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success());
        let message = "source account 701 is restricted and cannot own credentials";
        assert!(stderr.contains(message), "{stderr}");
        let live = "SELECT count(*) FROM project_deploy_keys";
        assert_eq!(sql(live), grants);
        let receipts = "SELECT count(*) FROM gitlab_deploy_key_grant_imports";
        assert_eq!(sql(receipts), "1");
    };
    assert_eq!(action(&mut import("first", 4101)), "imported");

    // The creator loses eligibility, and a newer snapshot does not give it back.
    for state in ["blocked", "active"] {
        accounts(state);
        refused("1");
        assert_eq!(action(&mut import("first", 4101)), "matched");
    }

    // A replay does not restore a grant that was removed on the target.
    sql("DELETE FROM project_deploy_keys");
    assert_eq!(action(&mut import("first", 4101)), "removed");
    refused("0");
}
