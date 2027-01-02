use crate::{Api, GitAccount, Postgres, checked, request_bytes, serve};
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command, thread};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_bundles_with_explicit_default_branch_and_excludes_private_objects() {
    let root = tempfile::Builder::new()
        .prefix("forge-import-bundle-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let alice = GitAccount::create(&postgres, root, &base, "alice");
    let alice_api = Api::new(&base, &alice);
    let work = root.join("work");
    let storage = root.join("repos");
    let sql = |query: &str| -> String {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAtq",
            postgres.dsn.as_str(),
            "-c",
            query,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    let git = |args: &[&str]| -> String {
        String::from_utf8(checked(
            alice
                .git(&work)
                .env("GIT_AUTHOR_NAME", "Bundle User")
                .env("GIT_AUTHOR_EMAIL", "bundle@example.invalid")
                .env("GIT_COMMITTER_NAME", "Bundle User")
                .env("GIT_COMMITTER_EMAIL", "bundle@example.invalid")
                .args(args),
        ))
        .unwrap()
        .trim()
        .to_owned()
    };
    let load = |name: &str, source: &Path, extra: &[&str]| {
        let mut command = postgres.forge();
        command
            .env("DATABASE_URL", postgres.dsn.as_str())
            .args(["import-repository", "--owner", "alice", "--source"])
            .arg(source)
            .arg("--repos")
            .arg(&storage)
            .args(["--name", name])
            .args(extra);
        command.output().unwrap()
    };
    checked(alice.git(root).args(["init", "-b", "trunk"]).arg(&work));
    git(&["commit", "--allow-empty", "-m", "public"]);
    let base_sha = git(&["rev-parse", "HEAD"]);
    git(&["checkout", "-b", "temporary"]);
    git(&["commit", "--allow-empty", "-m", "private object"]);
    let private = git(&["rev-parse", "HEAD"]);
    git(&["update-ref", "refs/keep-around/private", &private]);
    git(&["checkout", "trunk"]);
    git(&["branch", "-D", "temporary"]);
    git(&["tag", "-a", "release", "-m", "tag"]);
    git(&["branch", "second"]);
    let ambiguous = root.join("ambiguous.bundle");
    git(&["bundle", "create", ambiguous.to_str().unwrap(), "--all"]);
    for extra in [&[][..], &["--dry-run"], &["--default-branch", "absent"]] {
        let result = load("ambiguous", &ambiguous, extra);
        assert!(!result.status.success());
        assert!(
            String::from_utf8_lossy(&result.stderr).contains("unique default branch"),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
    }
    assert_eq!(
        sql("SELECT count(*) FROM public.forge_projects WHERE name='ambiguous'"),
        "0"
    );
    let preview = load(
        "copied",
        &ambiguous,
        &["--default-branch", "trunk", "--dry-run"],
    );
    assert!(preview.status.success());
    let plan: Value = serde_json::from_slice(&preview.stdout).unwrap();
    assert_eq!(plan["action"], json!("create"));
    assert_eq!(plan["default_branch"], json!("trunk"));
    assert_eq!(plan["refs"], json!(3));
    let pin = plan["snapshot_sha256"].as_str().unwrap();
    assert_eq!(pin.len(), 64);
    assert_eq!(
        sql("SELECT count(*) FROM public.forge_projects WHERE name='copied'"),
        "0"
    );
    thread::scope(|scope| {
        let publish = || {
            load(
                "copied",
                &ambiguous,
                &["--default-branch", "trunk", "--expect-snapshot", pin],
            )
        };
        let first = scope.spawn(publish);
        let second = publish();
        for result in [first.join().unwrap(), second] {
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
        }
    });
    let project = alice_api.get("/api/v4/projects/alice%2Fcopied");
    assert_eq!(project["default_branch"], json!("trunk"));
    let prefix = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    assert_eq!(
        alice_api.get(&format!("{prefix}/repository/tags/release"))["commit"]["id"],
        json!(base_sha)
    );
    let uuid = sql("SELECT id FROM public.forge_projects WHERE name='copied'");
    let repo = storage.join(format!("{uuid}.git"));
    let stored_format = String::from_utf8(checked(
        alice
            .git(root)
            .arg("--git-dir")
            .arg(&repo)
            .args(["rev-parse", "--show-object-format"]),
    ))
    .unwrap();
    assert_eq!(project["repository_object_format"], stored_format.trim());
    let missing = alice
        .git(root)
        .arg("--git-dir")
        .arg(&repo)
        .args(["cat-file", "-e", &private])
        .output()
        .unwrap();
    assert!(!missing.status.success());
    let listing = String::from_utf8(checked(
        alice
            .git(root)
            .arg("--git-dir")
            .arg(&repo)
            .args(["for-each-ref"]),
    ))
    .unwrap();
    assert!(!listing.contains("keep-around"));
    git(&["commit", "--allow-empty", "-m", "post-migration work"]);
    let updated = git(&["rev-parse", "HEAD"]);
    let remote = project["http_url_to_repo"].as_str().unwrap();
    checked(alice.git(&work).args(["push", remote, "trunk"]));
    let retry = load("copied", &ambiguous, &["--default-branch", "trunk"]);
    assert!(retry.status.success());
    assert!(String::from_utf8_lossy(&retry.stdout).contains("Already imported"));
    assert_eq!(
        alice_api.get(&format!("{prefix}/repository/branches/trunk"))["commit"]["id"],
        json!(updated)
    );
    let partial = root.join("incremental.bundle");
    let exclusion = format!("^{base_sha}");
    git(&[
        "bundle",
        "create",
        partial.to_str().unwrap(),
        "trunk",
        exclusion.as_str(),
    ]);
    assert!(!load("incomplete", &partial, &[]).status.success());
    let broken = root.join("truncated.bundle");
    let bytes = fs::read(&ambiguous).unwrap();
    fs::write(&broken, &bytes[..bytes.len() - 97]).unwrap();
    assert!(
        !load("broken", &broken, &["--default-branch", "trunk"])
            .status
            .success()
    );
    assert!(
        !load(
            "broken",
            &broken,
            &["--default-branch", "trunk", "--dry-run"]
        )
        .status
        .success()
    );
    assert_eq!(
        sql("SELECT count(*) FROM public.forge_projects WHERE name IN ('incomplete', 'broken')"),
        "0"
    );
    assert!(!fs::read_dir(&storage).unwrap().any(|entry| {
        entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".bundle-")
    }));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_ce_project_archive_with_protection_and_review() {
    let temp = tempfile::Builder::new()
        .prefix("forge-import-bundle-ce-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let alice = GitAccount::create(&postgres, root, &base, "alice");
    let alice_api = Api::new(&base, &alice);
    let storage = root.join("repos");
    let sql = |query: &str| -> String {
        String::from_utf8(checked(Command::new("psql").args([
            "-XAtq",
            postgres.dsn.as_str(),
            "-c",
            query,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    };
    // Fixtures standing in for the pinned CE checkout: a project bundle and
    // the tree/project export files, packed into a tar.gz archive.
    let fixture = root.join("fixture");
    let git = |args: &[&str]| -> String {
        String::from_utf8(checked(
            alice
                .git(&fixture)
                .env("GIT_AUTHOR_NAME", "Bundle User")
                .env("GIT_AUTHOR_EMAIL", "bundle@example.invalid")
                .env("GIT_COMMITTER_NAME", "Bundle User")
                .env("GIT_COMMITTER_EMAIL", "bundle@example.invalid")
                .args(args),
        ))
        .unwrap()
        .trim()
        .to_owned()
    };
    checked(alice.git(root).args(["init", "-b", "master"]).arg(&fixture));
    let readme = |body: &str| fs::write(fixture.join("README.md"), body).unwrap();
    readme("# README\n\nOriginal line\nTrailing line\n");
    git(&["add", "README.md"]);
    git(&["commit", "-m", "Initial commit"]);
    let master = git(&["rev-parse", "HEAD"]);
    git(&["checkout", "-b", "my-branch"]);
    readme("# README\n\nUpdated line\nTrailing line\n");
    git(&["commit", "-am", "Update line three"]);
    let branch = git(&["rev-parse", "HEAD"]);
    git(&["checkout", "master"]);
    let staging = root.join("staging");
    let tree = staging.join("tree").join("project");
    fs::create_dir_all(&tree).unwrap();
    checked(
        alice
            .git(&fixture)
            .args(["bundle", "create"])
            .arg(staging.join("project.bundle"))
            .arg("--all"),
    );
    let time0 = "2019-11-25T19:43:39Z";
    let merge = |base: &Value, extra: Value| -> Value {
        let mut value = base.clone();
        let Value::Object(map) = &mut value else {
            unreachable!("expected an object")
        };
        if let Value::Object(fields) = extra {
            for (key, value) in fields {
                map.insert(key, value);
            }
        }
        value
    };
    let note = json!({
        "id": 301,
        "project_id": 62,
        "noteable_type": "MergeRequest",
        "noteable_id": 401,
        "system": false,
        "author_id": 1,
        "note": "Regular comment!",
        "created_at": time0,
        "updated_at": time0,
    });
    let write = |name: &str, row: Value| {
        fs::write(tree.join(name), format!("{row}\n")).unwrap();
    };
    write(
        "labels.ndjson",
        json!({"id": 501, "project_id": 62, "type": "ProjectLabel",
               "title": "Project Label", "color": "#ffccaa"}),
    );
    write(
        "milestones.ndjson",
        json!({"id": 502, "iid": 1, "project_id": 62, "title": "Milestone 1",
               "state": "active", "created_at": time0, "updated_at": time0}),
    );
    write(
        "issues.ndjson",
        json!({"id": 601, "iid": 1, "project_id": 62, "author_id": 1,
               "title": "New Issue 1", "description": "text",
               "confidential": false, "state": "opened",
               "created_at": time0, "updated_at": time0,
               "label_links": [{"target_type": "Issue", "target_id": 601,
                                "label": {"id": 501, "project_id": 62}}]}),
    );
    write(
        "protected_branches.ndjson",
        json!({"id": 701, "project_id": 62, "name": "master",
               "push_access_levels": [{"access_level": 40}],
               "merge_access_levels": [{"access_level": 40}]}),
    );
    write(
        "merge_requests.ndjson",
        json!({
            "id": 401,
            "iid": 1,
            "title": "Update README.md",
            "source_project_id": 62,
            "target_project_id": 62,
            "state": "opened",
            "source_branch": "my-branch",
            "source_branch_sha": branch,
            "target_branch": "master",
            "target_branch_sha": master,
            "author_id": 1,
            "created_at": time0,
            "updated_at": time0,
            "merge_params": {"force_remove_source_branch": true},
            "notes": [
                note.clone(),
                merge(
                    &note,
                    json!({
                        "id": 302,
                        "note": "Diff comment!",
                        "type": "DiffNote",
                        "discussion_id": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0",
                        "position": {
                            "base_sha": master,
                            "start_sha": master,
                            "head_sha": branch,
                            "old_path": "README.md",
                            "new_path": "README.md",
                            "position_type": "text",
                            "old_line": 3,
                            "new_line": 3,
                        },
                    }),
                ),
            ],
        }),
    );
    let users = root.join("users.tsv");
    fs::write(&users, "1\talice\n").unwrap();
    let archive = root.join("ce-archive.tar.gz");
    let upstream = root.join("upstream");
    fs::create_dir(&upstream).unwrap();
    checked(
        Command::new("tar")
            .args(["-czf"])
            .arg(&archive)
            .arg("-C")
            .arg(&staging)
            .arg("."),
    );
    checked(
        Command::new("tar")
            .args(["-xzf"])
            .arg(&archive)
            .arg("-C")
            .arg(&upstream),
    );
    let bundle = upstream.join("project.bundle");
    let extracted = upstream.join("tree").join("project");
    let protection = extracted.join("protected_branches.ndjson");
    let protection_arg = protection.to_str().unwrap();
    let load = |extra: &[&str]| {
        let mut command = postgres.forge();
        command
            .env("DATABASE_URL", postgres.dsn.as_str())
            .args(["import-repository", "--owner", "alice", "--source"])
            .arg(&bundle)
            .arg("--repos")
            .arg(&storage)
            .args(["--name", "real"])
            .args(extra);
        command.output().unwrap()
    };
    let plan = |result: std::process::Output| -> Value {
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        serde_json::from_slice(&result.stdout).unwrap()
    };
    // Adding protection rules changes the pinned snapshot; the bare pin must
    // be rejected without creating the project.
    let bare = plan(load(&["--dry-run"]));
    let pinned = plan(load(&[
        "--dry-run",
        "--source-project",
        "62",
        "--protected-branches",
        protection_arg,
    ]));
    assert_eq!(bare["action"], json!("create"));
    assert_eq!(pinned["action"], json!("create"));
    assert_eq!(bare["default_branch"], json!("master"));
    assert_eq!(pinned["default_branch"], json!("master"));
    let pin = pinned["snapshot_sha256"].as_str().unwrap();
    assert_eq!(pin.len(), 64);
    assert_ne!(pin, bare["snapshot_sha256"].as_str().unwrap());
    let mismatch = load(&[
        "--source-project",
        "62",
        "--protected-branches",
        protection_arg,
        "--expect-snapshot",
        bare["snapshot_sha256"].as_str().unwrap(),
    ]);
    assert!(!mismatch.status.success());
    assert!(
        String::from_utf8_lossy(&mismatch.stderr).contains("differ from the expected snapshot"),
        "{}",
        String::from_utf8_lossy(&mismatch.stderr)
    );
    assert_eq!(
        sql("SELECT count(*) FROM public.forge_projects WHERE name='real'"),
        "0"
    );
    let imported = load(&[
        "--source-project",
        "62",
        "--protected-branches",
        protection_arg,
        "--expect-snapshot",
        pin,
    ]);
    assert!(
        imported.status.success(),
        "{}",
        String::from_utf8_lossy(&imported.stderr)
    );
    let project = alice_api.get("/api/v4/projects/alice%2Freal");
    assert_eq!(project["default_branch"], json!("master"));
    let prefix = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    assert_eq!(
        alice_api.get(&format!("{prefix}/protected_branches/master"))["push_access_levels"][0]["access_level"],
        json!(40)
    );
    let refs = |text: &str| -> Vec<(String, String)> {
        let mut listed: Vec<(String, String)> = text
            .lines()
            .filter_map(|line| {
                let mut fields = line.split_whitespace();
                let sha = fields.next()?.to_owned();
                let name = fields.next()?.to_owned();
                (name.starts_with("refs/heads/") || name.starts_with("refs/tags/"))
                    .then_some((name, sha))
            })
            .collect();
        listed.sort();
        listed
    };
    let listed = String::from_utf8(checked(
        alice.git(root).args(["bundle", "list-heads"]).arg(&bundle),
    ))
    .unwrap();
    let remote = String::from_utf8(checked(
        alice
            .git(root)
            .args(["ls-remote", "--refs"])
            .arg(project["http_url_to_repo"].as_str().unwrap()),
    ))
    .unwrap();
    assert_eq!(refs(&remote), refs(&listed));
    for kind in ["labels", "milestones"] {
        let import = format!("import-{kind}");
        let mut command = postgres.forge();
        command.args([
            import.as_str(),
            "--owner",
            "alice",
            "--name",
            "real",
            "--source-project",
            "62",
            "--source",
        ]);
        command.arg(extracted.join(format!("{kind}.ndjson")));
        checked(&mut command);
    }
    let mut command = postgres.forge();
    command.args([
        "import-issues",
        "--owner",
        "alice",
        "--name",
        "real",
        "--source-project",
        "62",
        "--users",
    ]);
    command.arg(&users).args(["--source"]);
    command.arg(extracted.join("issues.ndjson"));
    checked(&mut command);
    let issue = alice_api.get(&format!("{prefix}/issues/1"));
    assert_eq!(issue["title"], json!("New Issue 1"));
    assert_eq!(issue["labels"], json!(["Project Label"]));
    assert!(
        alice_api
            .get(&format!("{prefix}/issues/1/notes"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        alice_api.get(&format!("{prefix}/milestones"))[0]["title"],
        json!("Milestone 1")
    );
    let clone = root.join("upstream-clone");
    checked(
        alice
            .git(root)
            .args(["clone"])
            .arg(project["http_url_to_repo"].as_str().unwrap())
            .arg(&clone),
    );
    checked(alice.git(&clone).args(["fsck", "--full"]));
    let import_reviews = |repos: &Path| {
        let mut command = postgres.forge();
        command.args([
            "import-merge-requests",
            "--owner",
            "alice",
            "--name",
            "real",
            "--source-project",
            "62",
            "--repos",
        ]);
        command.arg(repos).args(["--users"]);
        command.arg(&users).args(["--source"]);
        command.arg(extracted.join("merge_requests.ndjson"));
        String::from_utf8(checked(&mut command)).unwrap()
    };
    let report = import_reviews(&storage);
    assert!(report.contains("1 merge requests imported"), "{report}");
    let mr = alice_api.get(&format!("{prefix}/merge_requests/1"));
    assert_eq!(mr["title"], json!("Update README.md"));
    assert_eq!(mr["state"], json!("opened"));
    assert_eq!(mr["author"]["username"], json!("alice"));
    assert!(
        mr["created_at"]
            .as_str()
            .unwrap()
            .starts_with("2019-11-25T19:43:39")
    );
    assert_eq!(mr["force_remove_source_branch"], json!(true));
    let notes = alice_api.get(&format!("{prefix}/merge_requests/1/notes"));
    let notes = notes.as_array().unwrap();
    assert_eq!(notes.len(), 2);
    let mut bodies: Vec<&str> = notes
        .iter()
        .map(|note| note["body"].as_str().unwrap())
        .collect();
    bodies.sort();
    assert_eq!(bodies, ["Diff comment!", "Regular comment!"]);
    let line = notes
        .iter()
        .find(|note| note["body"] == json!("Diff comment!"))
        .unwrap();
    assert_eq!(line["type"], json!("DiffNote"));
    assert_eq!(line["position"]["new_path"], json!("README.md"));
    assert_eq!(line["position"]["new_line"], json!(3));
    assert_eq!(line["position"]["head_sha"], json!(branch));
    assert_eq!(line["resolved"], json!(false));
    let auth = ["--header", alice.private.as_str()];
    let (status, patch) = request_bytes(
        &base,
        &format!("{prefix}/merge_requests/1/raw_diffs"),
        &auth,
    );
    assert_eq!(status, 200);
    let upstream_diff = String::from_utf8(checked(alice.git(&clone).args([
        "diff",
        "--full-index",
        "origin/master...origin/my-branch",
    ])))
    .unwrap();
    assert!(!patch.is_empty());
    assert_eq!(patch, upstream_diff.as_bytes());
    alice_api.expect(
        "PUT",
        &format!("{prefix}/merge_requests/1/merge"),
        Some(json!({"sha": branch})),
        200,
    );
    assert_eq!(
        alice_api.get(&format!("{prefix}/merge_requests/1"))["state"],
        json!("merged")
    );
    assert_eq!(
        alice_api.get(&format!("{prefix}/repository/branches/master"))["commit"]["id"],
        json!(branch)
    );
    // Re-importing the same export must not create a second review.
    let repeat = import_reviews(&storage);
    assert!(
        repeat.contains("0 merge requests imported, 1 previously imported"),
        "{repeat}"
    );
    assert_eq!(
        alice_api
            .get(&format!("{prefix}/merge_requests"))
            .as_array()
            .unwrap()
            .len(),
        1
    );
}
