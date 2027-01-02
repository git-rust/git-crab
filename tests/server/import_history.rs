use crate::{Api, GitAccount, Postgres, checked, request_bytes, serve};
use serde_json::{Value, json};
use std::{fs, process::Command};
use uuid::Uuid;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn verifies_imported_historical_reviews_after_deletion_gc_and_restore() {
    let temp = tempfile::Builder::new()
        .prefix("forge-historical-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (app, base) = serve(postgres.forge(), root);
    // Both tokens are reused on the restored cluster, so the accounts are
    // rebuilt from the raw create-user output.
    let alice_token = String::from_utf8(checked(postgres.forge().args(["create-user", "alice"])))
        .unwrap()
        .trim()
        .to_owned();
    let bob_token = String::from_utf8(checked(postgres.forge().args(["create-user", "bob"])))
        .unwrap()
        .trim()
        .to_owned();
    let alice_account = GitAccount::with_token(root, &base, "alice", &alice_token);
    let bob_account = GitAccount::with_token(root, &base, "bob", &bob_token);
    let api = Api::new(&base, &alice_account);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "archive", "initialize_with_readme": true}),
    );
    let project_id = project["id"].as_i64().unwrap();
    let scope = format!("/api/v4/projects/{project_id}");
    let work = root.join("work");
    checked(
        alice_account
            .git(root)
            .args(["clone", project["http_url_to_repo"].as_str().unwrap()])
            .arg(&work),
    );
    let git = |args: &[&str]| -> String {
        String::from_utf8(checked(alice_account.git(&work).args(args)))
            .unwrap()
            .trim()
            .to_owned()
    };
    let old = git(&["rev-parse", "HEAD"]);
    git(&["checkout", "-b", "old-feature"]);
    fs::write(work.join("file"), "historic content\n").unwrap();
    git(&["add", "file"]);
    git(&["commit", "-m", "Closes #1"]);
    let head = git(&["rev-parse", "HEAD"]);
    git(&["push", "origin", "old-feature"]);
    git(&["checkout", "main"]);
    git(&["merge", "--no-ff", "old-feature", "-m", "Old merge"]);
    let merged_tip = git(&["rev-parse", "HEAD"]);
    git(&["push", "origin", "main"]);
    git(&["push", "origin", "--delete", "old-feature"]);
    let issue = api.post(&format!("{scope}/issues"), json!({"title": "Keep open"}));
    assert_eq!(issue["iid"], json!(1));
    let range = format!("{old}...{head}");
    let patch = checked(alice_account.git(&work).args(["diff", &range]));
    let raw_patch = checked(
        alice_account
            .git(&work)
            .args(["diff", "--full-index", &range]),
    );
    let time = "2023-01-02T01:02:03Z";
    let standard = json!({"id": 50, "iid": 6, "title": "Closes #1", "author_id": 4,
                          "created_at": time, "updated_at": time,
                          "source_project_id": 3, "target_project_id": 3,
                          "source_branch": "old-feature", "target_branch": "main",
                          "merge_request_diff": {"base_commit_sha": old,
                                                 "start_commit_sha": old,
                                                 "head_commit_sha": head}});
    let mut merged_record = standard.clone();
    merged_record["state"] = json!("merged");
    merged_record["merge_commit_sha"] = json!(merged_tip);
    merged_record["metrics"] = json!({"merged_at": time});
    merged_record["resource_state_events"] = json!([{
        "user_id": 4, "state": "merged", "created_at": time, "source_commit": null,
        "close_after_error_tracking_resolve": false, "close_auto_resolve_prometheus_alert": false
    }]);
    merged_record["squash"] = json!(true);
    let mut closed_record = standard.clone();
    closed_record["id"] = json!(51);
    closed_record["iid"] = json!(8);
    closed_record["state"] = json!("closed");
    closed_record["metrics"] = json!({"latest_closed_at": time});
    let mut missing_record = standard.clone();
    missing_record["id"] = json!(52);
    missing_record["iid"] = json!(12);
    missing_record["state"] = json!("closed");
    missing_record["merge_request_diff"]["head_commit_sha"] = json!("1".repeat(40));
    let relations = root.join("reviews.ndjson");
    let write = |rows: &[Value]| {
        fs::write(
            &relations,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    write(&[
        merged_record.clone(),
        closed_record.clone(),
        missing_record.clone(),
    ]);
    let users = root.join("users.tsv");
    fs::write(&users, "4\talice\n").unwrap();
    let users_arg = users.to_str().unwrap().to_owned();
    let relations_arg = relations.to_str().unwrap().to_owned();
    let repos_arg = root.join("repos").to_str().unwrap().to_owned();
    let import = || {
        let mut command = postgres.forge();
        command.args([
            "import-merge-requests",
            "--owner",
            "alice",
            "--name",
            "archive",
            "--source-project",
            "3",
            "--users",
            users_arg.as_str(),
            "--source",
            relations_arg.as_str(),
            "--repos",
            repos_arg.as_str(),
        ]);
        command
    };
    let run = || String::from_utf8(checked(&mut import())).unwrap();
    let fails = |needle: &str| {
        let output = import().output().unwrap();
        assert!(
            !output.status.success(),
            "import unexpectedly succeeded: {needle}"
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            stderr.contains(needle),
            "missing {needle:?} in stderr: {stderr}"
        );
    };
    let verify = |base: &str| {
        let api = Api::new(base, &alice_account);
        let bob = Api::new(base, &bob_account);
        let auth = ["--header", alice_account.private.as_str()];
        let path = format!("{scope}/merge_requests");
        let one = api.get(&format!("{path}/6"));
        assert_eq!(one["state"], json!("merged"));
        assert_eq!(
            api.get(&format!("{path}/6/resource_state_events")),
            json!([])
        );
        assert_eq!(one["merge_commit_sha"], json!(merged_tip));
        assert!(one["merged_at"].as_str().unwrap().starts_with("2023-01-02"));
        assert_eq!(one["sha"], json!(head));
        assert_eq!(one["imported_from"], json!("gitlab"));
        assert_eq!(one["diff_refs"]["base_sha"], json!(old));
        let two = api.get(&format!("{path}/8"));
        assert_eq!(two["state"], json!("closed"));
        assert!(two["closed_at"].as_str().unwrap().starts_with("2023-01-02"));
        assert_eq!(two.get("merge_commit_sha"), Some(&Value::Null));
        // The snapshot records a merge time, but no accepting user.
        for row in [&one, &two] {
            assert!(row.get("merge_user").is_none());
            assert!(row.get("merged_by").is_none());
        }
        let mut closed: Vec<i64> = api
            .get(&format!("{path}?state=closed"))
            .as_array()
            .unwrap()
            .iter()
            .map(|review| review["iid"].as_i64().unwrap())
            .collect();
        closed.sort_unstable();
        assert_eq!(closed, [8, 12]);
        let merged: Vec<i64> = api
            .get(&format!("{path}?state=merged"))
            .as_array()
            .unwrap()
            .iter()
            .map(|review| review["iid"].as_i64().unwrap())
            .collect();
        assert_eq!(merged, [6]);
        for iid in [6, 8] {
            let prefix = format!("{path}/{iid}");
            let (status, raw) = request_bytes(base, &format!("{prefix}/raw_diffs"), &auth);
            assert_eq!(status, 200);
            assert_eq!(raw, raw_patch);
            let diffs = api.get(&format!("{prefix}/diffs"));
            assert_eq!(diffs[0]["new_path"], json!("file"));
            let changes = api.get(&format!("{prefix}/changes"));
            assert_eq!(changes["changes"], diffs);
            assert_eq!(changes["overflow"], json!(false));
            assert_eq!(changes["sha"], json!(head));
            let commits = api.get(&format!("{prefix}/commits"));
            let ids: Vec<&str> = commits
                .as_array()
                .unwrap()
                .iter()
                .map(|commit| commit["id"].as_str().unwrap())
                .collect();
            assert_eq!(ids, [head.as_str()]);
        }
        for suffix in ["raw_diffs", "diffs", "commits", "changes"] {
            let (status, _) =
                request_bytes(base, &format!("{scope}/merge_requests/12/{suffix}"), &auth);
            assert_eq!(status, 409, "{suffix}");
        }
        for iid in [6, 8, 12] {
            api.expect(
                "PUT",
                &format!("{scope}/merge_requests/{iid}"),
                Some(json!({"state_event": "reopen"})),
                409,
            );
            api.expect(
                "PUT",
                &format!("{scope}/merge_requests/{iid}"),
                Some(json!({"title": "Rewrite history"})),
                409,
            );
            api.expect(
                "PUT",
                &format!("{scope}/merge_requests/{iid}/merge"),
                Some(json!({})),
                409,
            );
        }
        assert_eq!(
            api.get(&format!("{scope}/issues/1"))["state"],
            json!("opened")
        );
        bob.expect(
            "GET",
            &format!("{scope}/merge_requests/6/raw_diffs"),
            None,
            404,
        );
        let native = "/api/projects/alice/archive/reviews";
        let entries = api.get(native)["items"].as_array().unwrap().clone();
        let review = entries.iter().find(|item| item["iid"] == json!(6)).unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let detail = api.get(&format!("{native}/{review}"));
        assert_eq!(
            detail["patch"].as_str().unwrap().as_bytes(),
            patch.as_slice()
        );
        assert_eq!(
            api.get(&format!("{native}/{review}/mergeability"))["status"],
            json!("merged")
        );
        api.expect(
            "POST",
            &format!("{native}/{review}/merge"),
            Some(json!({"base": old, "head": head})),
            409,
        );
    };
    let before = git(&["ls-remote", "--refs", "origin"]);
    assert_eq!(
        api.get(&format!("{scope}/issues/1"))["state"],
        json!("opened")
    );
    let report = run();
    assert!(report.contains("3 merge requests imported"), "{report}");
    assert!(
        report.contains("1 merge request state events skipped"),
        "{report}"
    );
    assert!(
        report.contains("1 historical requests with unavailable"),
        "{report}"
    );
    assert_eq!(git(&["ls-remote", "--refs", "origin"]), before);
    verify(&base);
    api.expect(
        "DELETE",
        &format!("{scope}/protected_branches/main"),
        None,
        204,
    );
    git(&[
        "push",
        "origin",
        &format!("+{old}:refs/heads/main"),
        &format!("{old}:refs/heads/old-feature"),
    ]);
    let mut psql = Command::new("psql");
    psql.args([
        "-XAt",
        "-d",
        postgres.dsn.as_str(),
        "-c",
        "SELECT id FROM public.forge_projects WHERE name='archive'",
    ]);
    let uuidval = String::from_utf8(checked(&mut psql))
        .unwrap()
        .trim()
        .to_owned();
    Uuid::parse_str(&uuidval).unwrap();
    let bare = root.join("repos").join(format!("{uuidval}.git"));
    let bare_git = |args: &[&str]| {
        checked(
            Command::new("git")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .arg("--git-dir")
                .arg(&bare)
                .args(args),
        )
    };
    bare_git(&["reflog", "expire", "--expire=now", "--all"]);
    bare_git(&["gc", "--prune=now"]);
    assert!(
        !Command::new("git")
            .arg("--git-dir")
            .arg(&bare)
            .args(["cat-file", "-e", &head])
            .output()
            .unwrap()
            .status
            .success()
    );
    verify(&base);
    assert!(run().contains("3 previously imported"));
    let mut changed = merged_record.clone();
    changed["merge_commit_sha"] = json!(old);
    write(&[changed]);
    fails("changed since import");
    git(&["fsck", "--full"]);
    drop(app);
    let snapshot = root.join("backup");
    let mut backup = postgres.forge();
    backup
        .args(["backup", "--repos"])
        .arg(root.join("repos"))
        .args(["--destination"])
        .arg(&snapshot);
    checked(&mut backup);
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    let restored_db = Postgres::start(&restored);
    let mut restore = restored_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&snapshot)
        .args(["--repos"])
        .arg(restored.join("repos"));
    checked(&mut restore);
    let (_restored_app, restored_base) = serve(restored_db.forge(), &restored);
    verify(&restored_base);
}
