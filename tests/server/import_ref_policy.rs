use crate::{
    Api, GitAccount, Postgres, checked, serve_with_args,
    transport::git_ssh::{SshKey, listen_info},
};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    process::{Command, Stdio},
    thread,
    time::Duration,
};

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn protects_imported_refs_before_visibility_and_enforces_them_after_retries() {
    let temp = tempfile::Builder::new()
        .prefix("forge-policy-export-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let account = GitAccount::create(&postgres, root, &base, "alice");
    let bob_account = GitAccount::create(&postgres, root, &base, "bob");
    let api = Api::new(&base, &account);
    let bob_api = Api::new(&base, &bob_account);
    let work = root.join("work");
    fs::create_dir(&work).unwrap();
    checked(account.git(root).args(["init", "-b", "master"]).arg(&work));
    let git = |args: &[&str]| -> String {
        String::from_utf8(checked(
            account
                .git(&work)
                .env("GIT_AUTHOR_NAME", "Test")
                .env("GIT_AUTHOR_EMAIL", "test@example.invalid")
                .env("GIT_COMMITTER_NAME", "Test")
                .env("GIT_COMMITTER_EMAIL", "test@example.invalid")
                .args(args),
        ))
        .unwrap()
        .trim()
        .to_owned()
    };
    git(&["commit", "--allow-empty", "-m", "Imported history"]);
    let original = git(&["rev-parse", "HEAD"]);
    let bundle = root.join("project.bundle");
    git(&["bundle", "create", bundle.to_str().unwrap(), "--all"]);
    let branches = root.join("branches.ndjson");
    let tags = root.join("tags.ndjson");
    let branch = json!({"id": 1, "name": "master", "project_id": 9,
                        "merge_access_levels": [{"access_level": 40}],
                        "push_access_levels": [{"access_level": 40}]});
    fs::write(
        &tags,
        json!({"name": "v*", "project_id": 9,
               "create_access_levels": [{"access_level": 40}]})
        .to_string(),
    )
    .unwrap();
    // The source file carries no rule id; the retry variants below do.
    let source_rule = Value::Object(
        branch
            .as_object()
            .unwrap()
            .iter()
            .filter(|(key, _)| *key != "id")
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect(),
    );
    fs::write(&branches, source_rule.to_string()).unwrap();
    let original_branch = fs::read(&branches).unwrap();
    let variant = |extra: Value| {
        let mut row = branch.clone();
        for (key, value) in extra.as_object().unwrap() {
            row[key] = value.clone();
        }
        row
    };
    let branches_arg = branches.to_str().unwrap().to_owned();
    let tags_arg = tags.to_str().unwrap().to_owned();
    let bundle_arg = bundle.to_str().unwrap().to_owned();
    let repos_arg = root.join("repos").to_str().unwrap().to_owned();
    let import = |name: &str| {
        let mut command = postgres.forge();
        command.args([
            "import-repository",
            "--owner",
            "alice",
            "--name",
            name,
            "--repos",
            repos_arg.as_str(),
            "--source",
            bundle_arg.as_str(),
            "--source-project",
            "9",
            "--protected-branches",
            branches_arg.as_str(),
            "--protected-tags",
            tags_arg.as_str(),
        ]);
        command
    };
    let sql = |query: &str| -> String {
        let mut psql = Command::new("psql");
        psql.args(["-XAtq", postgres.dsn.as_str(), "-c", query]);
        String::from_utf8(checked(&mut psql))
            .unwrap()
            .trim()
            .to_owned()
    };
    for payload in [
        variant(json!({"code_owner_approval_required": true})),
        variant(json!({"name": "bad..branch"})),
        variant(json!({"push_access_levels": [{"access_level": 30, "user_id": 9}]})),
        variant(json!({"merge_access_levels": [{"access_level": 30, "group_id": 12}]})),
        variant(json!({"push_access_levels": [{"access_level": 30, "deploy_key_id": 77}]})),
        variant(json!({"merge_access_levels": [{"access_level": 90}]})),
        variant(
            json!({"id": null, "push_access_levels": [{"access_level": 40, "protected_branch_id": 3}]}),
        ),
        variant(json!({"push_access_levels": [{"access_level": 40, "protected_branch_id": 3}]})),
        variant(
            json!({"id": null, "push_access_levels": [{"access_level": 40, "protected_tag_id": 1}]}),
        ),
        variant(json!({"unprotect_access_levels": [{"access_level": 30}]})),
        variant(json!({"project_id": 7})),
    ] {
        fs::write(&branches, payload.to_string()).unwrap();
        assert!(
            !import("bad").output().unwrap().status.success(),
            "unsupported rule accepted: {payload}"
        );
        assert_eq!(
            sql("SELECT count(*) FROM public.forge_projects WHERE name='bad'"),
            "0"
        );
    }
    fs::write(&branches, &original_branch).unwrap();
    // Block the publication transaction so the repo is observable on disk
    // while the API still hides the project.
    sql(
        "CREATE FUNCTION before_visible() RETURNS trigger LANGUAGE plpgsql AS $$\n\
BEGIN IF NEW.path='policy' AND NEW.ready THEN PERFORM pg_advisory_xact_lock(817421);\n\
END IF; RETURN NEW; END; $$;\n\
CREATE TRIGGER wait_before_visible BEFORE UPDATE OF ready ON public.projects FOR EACH ROW EXECUTE FUNCTION before_visible();",
    );
    let mut session = Command::new("psql")
        .args(["-XAtq", postgres.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut lock_in = session.stdin.take().unwrap();
    lock_in
        .write_all(b"SELECT pg_advisory_lock(817421);\n\\echo READY\n")
        .unwrap();
    lock_in.flush().unwrap();
    let mut lock_out = BufReader::new(session.stdout.take().unwrap());
    let mut ready = false;
    for _ in 0..200 {
        let mut line = String::new();
        if lock_out.read_line(&mut line).unwrap() == 0 {
            break;
        }
        if line.trim() == "READY" {
            ready = true;
            break;
        }
    }
    assert!(ready, "the lock session never reported READY");
    let mut child_command = import("policy");
    child_command.stdout(Stdio::null()).stderr(Stdio::null());
    let mut child = child_command.spawn().unwrap();
    let mut waiting = String::new();
    for _ in 0..200 {
        waiting = sql(
            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=817421 AND NOT granted",
        );
        if waiting == "1" {
            break;
        }
        thread::sleep(Duration::from_millis(30));
    }
    assert_eq!(waiting, "1", "the import never reached publication");
    api.expect("GET", "/api/v4/projects/alice%2Fpolicy", None, 404);
    let uuidval = sql("SELECT id FROM public.forge_projects WHERE name='policy' AND NOT ready");
    let repo = root.join("repos").join(format!("{uuidval}.git"));
    let config = repo.join("forge-protected-branches.json");
    let saved = fs::read(&config).unwrap();
    let staged: Value = serde_json::from_slice(&saved).unwrap();
    assert_eq!(staged["master"]["push_access_level"], json!(40));
    let staged_tags: Value =
        serde_json::from_slice(&fs::read(repo.join("forge-protected-tags.json")).unwrap()).unwrap();
    assert_eq!(staged_tags["v*"], json!(40));
    child.kill().unwrap();
    child.wait().unwrap();
    drop(lock_out);
    drop(lock_in);
    session.wait().unwrap();
    // The killed run left the repo published but unmarked; a tampered policy
    // file must not pass the reserved-import check on resume.
    fs::write(&config, b"{}").unwrap();
    let output = import("policy").output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("differs from the reserved import"));
    assert_eq!(
        sql("SELECT ready FROM public.forge_projects WHERE name='policy'"),
        "f"
    );
    fs::write(&config, &saved).unwrap();
    let reports = thread::scope(|pool| {
        let attempt = || import("policy").output().unwrap();
        [pool.spawn(attempt), pool.spawn(attempt)].map(|handle| handle.join().unwrap())
    });
    for output in reports {
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    let scope = "/api/v4/projects/alice%2Fpolicy";
    let project = api.get(scope);
    let project_id = project["id"].as_i64().unwrap();
    let branches_api = format!("/api/v4/projects/{project_id}/protected_branches");
    let tags_api = format!("/api/v4/projects/{project_id}/protected_tags");
    let master = api.get(&format!("{branches_api}/master"));
    assert_eq!(master["merge_access_levels"][0]["access_level"], json!(40));
    let tag = api.get(&format!("{tags_api}/v*"));
    assert_eq!(tag["create_access_levels"][0]["access_level"], json!(40));
    api.expect(
        "PUT",
        "/api/projects/alice/policy/members/bob",
        Some(json!({"role": "writer"})),
        204,
    );
    git(&["commit", "--allow-empty", "-m", "New work"]);
    let url = project["http_url_to_repo"].as_str().unwrap().to_owned();
    let push = |who: &GitAccount, spec: &str| -> bool {
        who.git(&work)
            .args(["push", &url, spec])
            .output()
            .unwrap()
            .status
            .success()
    };
    assert!(!push(&bob_account, "HEAD:master"));
    assert!(!push(&bob_account, "HEAD:refs/tags/v1"));
    assert!(push(&bob_account, "HEAD:refs/heads/topic"));
    assert_eq!(
        api.get(&format!(
            "/api/v4/projects/{project_id}/repository/branches/master"
        ))["commit"]["id"],
        json!(original)
    );
    assert!(push(&account, "HEAD:master"));
    assert!(push(&account, "HEAD:refs/tags/v1"));
    let (_port, known_hosts) = listen_info(root);
    let bob_key = SshKey::register(root, "bob", bob_api);
    let ssh_url = project["ssh_url_to_repo"].as_str().unwrap().to_owned();
    git(&["commit", "--allow-empty", "-m", "SSH work"]);
    let ssh_push = |spec: &str| -> bool {
        bob_key
            .git(&bob_account, &work, &known_hosts)
            .args(["push", &ssh_url, spec])
            .output()
            .unwrap()
            .status
            .success()
    };
    assert!(!ssh_push("HEAD:master"));
    assert!(!ssh_push("HEAD:refs/tags/v2"));
    checked(bob_key.git(&bob_account, &work, &known_hosts).args([
        "push",
        &ssh_url,
        "HEAD:refs/heads/ssh-work",
    ]));
    // A local deletion survives the next import: the receipt only replays.
    api.expect("DELETE", &format!("{tags_api}/v*"), None, 204);
    let output = import("policy").output().unwrap();
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("Already imported"));
    assert!(api.get(&tags_api).as_array().unwrap().is_empty());
    fs::write(
        &branches,
        variant(json!({"allow_force_push": true})).to_string(),
    )
    .unwrap();
    assert!(!import("policy").output().unwrap().status.success());
    let master = api.get(&format!("{branches_api}/master"));
    assert!(!master["allow_force_push"].as_bool().unwrap());
    git(&["fsck", "--full"]);
}
