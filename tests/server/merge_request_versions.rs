use super::{Api, GitAccount, Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_imported_review_versions_after_target_update_push_and_retry() {
    use super::import_reconciliation::expected;

    let root = tempfile::tempdir().unwrap();
    let dir = root.path();
    let git = |args: &[&str]| {
        let bytes = checked(
            Command::new("git")
                .current_dir(dir)
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .args([
                    "-c",
                    "user.name=Reviewer",
                    "-c",
                    "user.email=reviewer@example.invalid",
                ])
                .args(args),
        );
        String::from_utf8(bytes).unwrap().trim().to_owned()
    };
    git(&["init", "-b", "main"]);
    fs::write(dir.join("file.bin"), b"before\n").unwrap();
    git(&["add", "file.bin"]);
    git(&["commit", "-m", "Common history"]);
    let ancestor = git(&["rev-parse", "HEAD"]);
    let old = git(&["rev-parse", "HEAD:file.bin"]);
    git(&["switch", "-c", "feature"]);
    fs::write(dir.join("file.bin"), b"during\n").unwrap();
    git(&["commit", "-am", "First change"]);
    let first_head = git(&["rev-parse", "HEAD"]);
    git(&["switch", "main"]);
    git(&["commit", "--allow-empty", "-m", "Advance target"]);
    let start = git(&["rev-parse", "HEAD"]);
    git(&["switch", "feature"]);
    fs::write(dir.join("file.bin"), b"after\0").unwrap();
    git(&["commit", "-am", "Change binary"]);
    let head = git(&["rev-parse", "HEAD"]);
    let new = git(&["rev-parse", "HEAD:file.bin"]);
    git(&["branch", "external"]);
    git(&["bundle", "create", "source.bundle", "--branches"]);

    let db = Postgres::start(dir);
    let token = checked(db.forge().args(["create-user", "owner"]));
    let repos = dir.join("repos");
    checked(
        db.forge()
            .args([
                "import-repository",
                "--owner",
                "owner",
                "--name",
                "archive",
                "--default-branch",
                "main",
                "--source",
            ])
            .arg(dir.join("source.bundle"))
            .arg("--repos")
            .arg(&repos),
    );
    let (app, base) = serve(db.forge(), dir);
    let owner = GitAccount::with_token(
        dir,
        &base,
        "owner",
        std::str::from_utf8(&token).unwrap().trim(),
    );
    let reviewer = GitAccount::create(&db, dir, &base, "reviewer");
    let outsider = GitAccount::create(&db, dir, &base, "outsider");
    let project = "/api/v4/projects/owner%2Farchive";
    let reviewer_id = Api::new(&base, &reviewer).get("/api/v4/user")["id"].clone();
    Api::new(&base, &owner).post(
        &format!("{project}/members"),
        json!({"user_id":reviewer_id,"access_level":30}),
    );
    let versions = format!("{project}/merge_requests/3/versions");
    let first_detail = format!("{versions}/84");
    let detail = format!("{versions}/87");
    let get = |path: &str| -> Value { Api::new(&base, &owner).get(path) };

    let opened = "2026-01-02T03:04:01.123456Z";
    let date = "2026-01-02T03:04:05.123456Z";
    let diff = "Binary files a/file.bin and b/file.bin differ\n";
    let file = json!({"diff":diff,"old_path":"file.bin","new_path":"file.bin",
        "a_mode":"100644","b_mode":"100644","new_file":false,"deleted_file":false,
        "renamed_file":false,"generated_file":false,"collapsed":false,"too_large":false});
    let patch = Sha256::digest(format!("diff --git a/file.bin b/file.bin\n{old}{new}"));
    let version = json!({
        "id":87,"project_id":8,"merge_request_id":61,"diff_type":1,"stored_externally":false,
        "created_at":date,"state":"collected","real_size":"1","base_commit_sha":ancestor,
        "start_commit_sha":start,"head_commit_sha":head,"patch_id_sha":format!("{patch:x}"),
        "files_count":1,"files":[file],"commits_count":2,"commits":[head,first_head]
    });
    // The target advanced between two pushes. The earlier patch was text,
    // the later one binary, and neither uses the next post-import push.
    let first_patch = Sha256::digest(
        "diff --git a/file.bin b/file.bin\n--- a/file.bin\n+++ b/file.bin\n-before\n+during\n",
    );
    let mut first = version.clone();
    first["id"] = json!(84);
    first["created_at"] = json!(opened);
    first["start_commit_sha"] = json!(ancestor);
    first["head_commit_sha"] = json!(first_head);
    first["patch_id_sha"] = json!(format!("{first_patch:x}"));
    first["files"][0]["diff"] = json!("@@ -1 +1 @@\n-before\n+during\n");
    first["commits_count"] = json!(1);
    first["commits"] = json!([first_head]);
    let thread = "d".repeat(40);
    let position = json!({"base_sha":ancestor,"start_sha":ancestor,"head_sha":first_head,
        "position_type":"text","old_path":"file.bin","new_path":"file.bin","old_line":null,"new_line":1});
    let row = json!({
        "id":61,"iid":3,"target_project_id":8,"source_project_id":8,"state":"opened",
        "title":"Review binary","author_id":1,"created_at":opened,"updated_at":date,
        "source_branch":"feature","target_branch":"main","source_branch_sha":head,
        "target_branch_sha":start,"latest_merge_request_diff_id":87,
        "inline_diff_ids":[84,87],"inline_diffs":[first,version],
        "approvals":[{"user_id":2,"created_at":date}],
        "notes":[{"id":91,"noteable_id":61,"noteable_type":"MergeRequest","project_id":8,
            "author_id":2,"system":false,"type":"DiffNote","discussion_id":thread,"note":"First patch",
            "created_at":opened,"updated_at":date,"resolved_at":date,"resolved_by_id":1,
            "position":position,"original_position":position}]
    });
    let users = dir.join("users.tsv");
    fs::write(&users, "1\towner\n2\treviewer\n").unwrap();
    let import_to = |target: &Postgres, repositories: &std::path::Path, source: &Value| {
        let input = dir.join("reviews.ndjson");
        fs::write(&input, format!("{source}\n")).unwrap();
        let mut cmd = target.forge();
        cmd.args([
            "import-merge-requests",
            "--owner",
            "owner",
            "--name",
            "archive",
            "--source-project",
            "8",
            "--users",
        ])
        .arg(&users)
        .arg("--source")
        .arg(input)
        .arg("--repos")
        .arg(repositories);
        cmd
    };
    let import = |source: &Value| import_to(&db, &repos, source);
    let reject = |bad: &Value| {
        let result = import(bad).arg("--inline-diffs").output().unwrap();
        assert!(!result.status.success(), "unexpectedly accepted {bad}");
    };
    for inventory in [
        json!([]),
        json!(null),
        json!([87]),
        json!([87, 84]),
        json!([84, 85, 87]),
    ] {
        let mut bad = row.clone();
        bad["inline_diff_ids"] = inventory;
        reject(&bad);
    }
    let mut legacy = row.clone();
    legacy.as_object_mut().unwrap().remove("inline_diff_ids");
    reject(&legacy);
    legacy["inline_diffs"] = json!([version]);
    checked(import(&legacy).args(["--inline-diffs", "--dry-run"]));
    let mut omitted = row.clone();
    omitted["inline_diffs"] = json!([version]);
    reject(&omitted);
    let mut duplicate = row.clone();
    duplicate["inline_diff_ids"] = json!([87, 87]);
    duplicate["inline_diffs"] = json!([version, version]);
    reject(&duplicate);
    for (field, value) in [
        ("base_commit_sha", json!(start)),
        ("start_commit_sha", json!("f".repeat(40))),
        ("start_commit_sha", json!("invalid")),
        ("created_at", json!("2026-01-02T03:04:06Z")),
        ("project_id", json!(9)),
        ("head_commit_sha", json!(ancestor)),
        ("merge_request_id", json!(62)),
        ("stored_externally", json!(true)),
        ("diff_type", json!(2)),
        ("files", json!([])),
        ("commits", json!([])),
        ("patch_id_sha", json!("a".repeat(64))),
    ] {
        let mut bad = row.clone();
        bad["inline_diffs"][0][field] = value;
        reject(&bad);
    }
    for index in 0..2 {
        let mut tampered = row.clone();
        tampered["inline_diffs"][index]["files"][0]["diff"] = json!("wrong bytes");
        reject(&tampered);
    }
    let mut wrong_commits = row.clone();
    wrong_commits["inline_diffs"][1]["commits"][1] = json!(ancestor);
    reject(&wrong_commits);
    let mut wrong_target = row.clone();
    wrong_target["inline_diffs"][1]["start_commit_sha"] = json!(ancestor);
    reject(&wrong_target);
    checked(import(&row).args(["--inline-diffs", "--dry-run"]));
    assert_eq!(get(&format!("{project}/merge_requests")), json!([]));
    checked(import(&row).arg("--inline-diffs"));
    checked(import(&row).arg("--inline-diffs"));
    let prepare_audit = |target: &Postgres,
                         data: &Value,
                         extra: Option<(&Value, &std::path::Path)>,
                         voters: &[&str]| {
        let tree = dir.join("tree");
        fs::create_dir_all(&tree).unwrap();
        let mut source = format!("{data}\n");
        let mut ids = vec!["61"];
        let mut command = target.forge();
        if let Some((other, path)) = extra {
            ids.push("62");
            source.push_str(&format!("{other}\n"));
            command
                .args(["audit-project-export", "--external-diffs"])
                .arg(path);
        } else {
            command.arg("audit-project-export");
        }
        fs::write(tree.join("merge_requests.ndjson"), source).unwrap();
        let manifest = dir.join("manifest.json");
        let document = json!({"format_version":1,"projects":[{"source_project":8,
            "relations":{"merge_requests":expected(&ids),"merge_request_notes":expected(&["91"]),
            "merge_request_approvals":expected(voters)}}]});
        fs::write(&manifest, document.to_string()).unwrap();
        command
            .args([
                "--owner",
                "owner",
                "--name",
                "archive",
                "--source-project",
                "8",
                "--users",
            ])
            .arg(&users)
            .arg("--source")
            .arg(tree)
            .arg("--manifest")
            .arg(&manifest);
        (command, manifest, document)
    };
    let audit = |data: &Value,
                 extra: Option<(&Value, &std::path::Path)>,
                 expected_reason: Option<(&str, &str)>| {
        let (mut command, manifest, mut document) = prepare_audit(&db, data, extra, &["61:user:2"]);
        let result = command.output().unwrap();
        let summary = String::from_utf8_lossy(&result.stdout);
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        let check = &report["reconciliation"];
        assert_eq!(
            result.status.success(),
            expected_reason.is_none(),
            "{summary}"
        );
        assert_eq!(check["passed"], expected_reason.is_none(), "{summary}");
        let key = "merge_request_diff_versions";
        assert!(check["relations"].get(key).is_none());
        if extra.is_some() {
            // Compare both imports again with an independent inventory. The local
            // push on MR 61 is not a third imported version of that review.
            let mut versions = expected(&["61:84", "61:87", "62:98", "62:99"]);
            document["projects"][0]["relations"][key] = versions.clone();
            fs::write(&manifest, document.to_string()).unwrap();
            let mixed = command.output().unwrap();
            let report: Value = serde_json::from_slice(&mixed.stdout).unwrap();
            let audit = &report["reconciliation"];
            assert_eq!(mixed.status.success(), expected_reason.is_none(), "{audit}");
            assert_eq!(audit["passed"], expected_reason.is_none(), "{audit}");
            versions["source"] = json!("present");
            versions["outcomes"] = if expected_reason.is_some() {
                // An invalid blob prevents verification of both versions of MR 62.
                json!({"verified":{"matched":2},"changed":{"missing_or_invalid_external_diff_blob":2}})
            } else {
                json!({"verified":{"matched":4}})
            };
            assert_eq!(audit["relations"][key], versions);
        }
        if let Some((relation, reason)) = expected_reason {
            assert_eq!(
                check["relations"][relation]["outcomes"]["changed"][reason], 1,
                "{summary}"
            );
        }
    };
    audit(&row, None, None);
    audit(
        &omitted,
        None,
        Some(("merge_requests", "invalid_inline_diff_history")),
    );
    audit(
        &legacy,
        None,
        Some(("merge_requests", "diff_version_set_differs")),
    );
    let mut changed = row.clone();
    changed["inline_diffs"][0]["files"][0]["diff"] = json!("tampered");
    audit(
        &changed,
        None,
        Some(("merge_requests", "diff_version_content_differs")),
    );
    // The first hunk replaces old line 1 with new line 1. A range covering
    // both diff lines cannot explain the imported single-line note.
    for key in ["position", "original_position"] {
        let mut ranged = row.clone();
        let note = &mut ranged["notes"][0];
        assert_eq!(note["id"], 91);
        assert_eq!(note[key], position);
        note[key]["line_range"] = json!({
            "start": {"type": "old", "old_line": 1},
            "end": {"type": "new", "new_line": 1}
        });
        audit(
            &ranged,
            None,
            Some(("merge_request_notes", "unexpected_import_receipt")),
        );
    }
    let mut moved = row.clone();
    moved["notes"][0]["position"]["new_line"] = json!(2);
    audit(
        &moved,
        None,
        Some(("merge_request_notes", "live_content_differs")),
    );
    let mut resolved = row.clone();
    resolved["notes"][0]["resolved_by_id"] = json!(2);
    audit(
        &resolved,
        None,
        Some(("merge_request_notes", "live_content_differs")),
    );
    let discussion = get(&format!("{project}/merge_requests/3/discussions/{thread}"));
    assert_eq!(discussion["resolvable"], true);
    assert_eq!(discussion["resolved"], true);
    assert_eq!(discussion["notes"][0]["position"], position);
    assert_eq!(discussion["notes"][0]["resolved"], true);
    let review = format!("{project}/merge_requests/3");
    let votes = format!("{review}/imported_approvals");
    let current_votes = format!("{review}/approvals");
    let approve = format!("{review}/approve");
    let approval = get(&votes);
    assert_eq!(approval[0]["user"]["username"], "reviewer");
    assert_eq!(approval[0]["approved_at"], date);
    // A vote has its own receipt. Its source key stays 61:user:2 across both changes.
    let reject_vote = |data: &Value| {
        audit(
            data,
            None,
            Some(("merge_request_approvals", "live_content_differs")),
        );
        let output = import(data).arg("--inline-diffs").output().unwrap();
        assert!(!output.status.success());
        assert!(
            String::from_utf8_lossy(&output.stderr)
                .contains("GitLab approval or user mapping changed since import")
        );
        assert_eq!(get(&votes), approval);
        assert_eq!(get(&current_votes)["approved"], false);
    };
    let mut retimed = row.clone();
    retimed["approvals"][0]["created_at"] = json!(opened);
    reject_vote(&retimed);
    let original_users = fs::read(&users).unwrap();
    fs::write(&users, "1\towner\n2\toutsider\n").unwrap();
    reject_vote(&row);
    fs::write(&users, original_users).unwrap();
    audit(&row, None, None);
    let list = get(&versions);
    assert_eq!(list.as_array().unwrap().len(), 2);
    let earlier = get(&first_detail);
    let initial = get(&detail);
    for (summary, actual, expected) in
        [(&list[0], &initial, &version), (&list[1], &earlier, &first)]
    {
        for field in [
            "id",
            "created_at",
            "base_commit_sha",
            "start_commit_sha",
            "head_commit_sha",
            "state",
            "real_size",
            "patch_id_sha",
        ] {
            assert_eq!(summary[field], expected[field], "{field}");
            assert_eq!(actual[field], expected[field], "{field}");
        }
        assert_eq!(actual["diffs"], expected["files"]);
        let commits: Vec<_> = actual["commits"]
            .as_array()
            .unwrap()
            .iter()
            .map(|c| &c["id"])
            .collect();
        assert_eq!(json!(commits), expected["commits"]);
    }
    assert_eq!(earlier["commits"][0]["title"], "First change");
    assert_eq!(initial["commits"][0]["title"], "Change binary");
    for path in [&versions, &first_detail, &detail] {
        assert_eq!(request(&base, path, &[]).0, 401);
        assert_eq!(request(&base, path, &["--header", &outsider.basic]).0, 404);
    }
    let mut collision = row.clone();
    collision["id"] = json!(62);
    collision["iid"] = json!(4);
    collision["source_branch"] = json!("external");
    for index in 0..2 {
        collision["inline_diffs"][index]["merge_request_id"] = json!(62);
    }
    reject(&collision);
    // The exported vote records who approved in CE. A fresh vote is
    // required for the currently checked out GitCrab revision.
    let check_graphql = |api: Api<'_>, approved: bool| {
        let query = r#"{ project(fullPath: "owner/archive") {
            mergeRequest(iid: "3") { approved approvedBy { nodes { username } } }
        } }"#;
        let body = api.expect("POST", "/api/graphql", Some(json!({"query":query})), 200);
        let response: Value = serde_json::from_str(&body).unwrap();
        assert!(response.get("errors").is_none());
        let voters = if approved {
            json!([{"username":"reviewer"}])
        } else {
            json!([])
        };
        assert_eq!(
            response["data"]["project"]["mergeRequest"],
            json!({"approved":approved,"approvedBy":{"nodes":voters}})
        );
    };
    let client = Api::new(&base, &reviewer);
    let before = client.get(&current_votes);
    assert_eq!(before["approved"], false);
    assert_eq!(before["user_has_approved"], false);
    check_graphql(client, false);
    let active = client.post(&approve, json!({"sha":head}));
    assert_eq!(active["approved"], true);
    assert_eq!(active["user_has_approved"], true);
    assert_eq!(active["approved_by"][0]["user"]["id"], reviewer_id);
    assert_eq!(get(&current_votes)["user_has_approved"], false);
    assert_eq!(client.get(&votes), approval);
    let (status, body) = request(
        &base,
        &format!("{project}/repository/files/next.txt"),
        &[
            "--header",
            &owner.basic,
            "--json",
            r#"{"branch":"feature","content":"new","commit_message":"Next change"}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let pushed = wait_for(8, "a new review version", || {
        let list = get(&versions);
        (list.as_array().unwrap().len() == 3).then_some(list)
    });
    assert!(pushed[0]["id"].as_i64().unwrap() > 87);
    assert_ne!(pushed[0]["head_commit_sha"], head);
    client.expect("POST", &approve, Some(json!({"sha":head})), 409);
    assert_eq!(client.get(&votes), approval);
    assert_eq!(client.get(&current_votes)["approved_by"], json!([]));
    assert_eq!(get(&current_votes)["approved"], false);
    assert_eq!(pushed[1], list[0]);
    assert_eq!(pushed[2], list[1]);
    checked(import(&row).arg("--inline-diffs"));
    // Even an internally consistent shorter or renumbered inventory must
    // match the complete set that the previous import already recorded.
    reject(&legacy);
    omitted["inline_diff_ids"] = json!([87]);
    reject(&omitted);
    let mut replaced = row.clone();
    replaced["inline_diff_ids"][0] = json!(85);
    replaced["inline_diffs"][0]["id"] = json!(85);
    reject(&replaced);
    let mut replaced = row.clone();
    replaced["inline_diffs"][0]["created_at"] = json!("2026-01-02T03:04:02Z");
    reject(&replaced);
    let mut replaced = row.clone();
    for id in [pushed[0]["id"].clone(), json!(501)] {
        replaced["latest_merge_request_diff_id"] = id.clone();
        replaced["inline_diff_ids"][1] = id.clone();
        replaced["inline_diffs"][1]["id"] = id;
        reject(&replaced);
    }
    assert_eq!(get(&versions), pushed);
    assert_eq!(get(&detail), initial);
    assert_eq!(get(&first_detail), earlier);

    // External snapshots still use the sibling file and its digest.
    let mut external = row.clone();
    external["id"] = json!(62);
    external["notes"] = json!([]);
    external["approvals"] = json!([]);
    external["iid"] = json!(4);
    external["source_branch"] = json!("external");
    external["latest_merge_request_diff_id"] = json!(99);
    external.as_object_mut().unwrap().remove("inline_diffs");
    external.as_object_mut().unwrap().remove("inline_diff_ids");
    let mut slice = file;
    slice.as_object_mut().unwrap().remove("diff");
    slice["size"] = json!(diff.len());
    slice["offset"] = json!(0);
    slice["binary"] = json!(false);
    // CE orders by version ID even when the source clock moved backwards.
    let manifest = json!({"source_project":8,"source_review":62,"version_id":99,
        "created_at":opened,"base_commit_sha":ancestor,"start_commit_sha":start,"head_commit_sha":head,
        "blob":"diff.bin","sha256":format!("{:x}", Sha256::digest(diff)),"size":diff.len(),
        "metadata":{"state":"collected","real_size":"1","commits":[{"id":head}],"files":[slice]}});
    let text = first["files"][0]["diff"].as_str().unwrap();
    slice["size"] = json!(text.len());
    let prior = json!({"source_project":8,"source_review":62,"version_id":98,
        "created_at":date,"base_commit_sha":ancestor,"start_commit_sha":ancestor,"head_commit_sha":first_head,
        "blob":"prior.bin","sha256":format!("{:x}", Sha256::digest(text)),"size":text.len(),
        "metadata":{"state":"collected","real_size":"1","commits":[{"id":first_head}],"files":[slice]}});
    let path = dir.join("external.ndjson");
    fs::write(&path, format!("{prior}\n")).unwrap();
    fs::write(dir.join("prior.bin"), text).unwrap();
    fs::write(dir.join("diff.bin"), diff).unwrap();
    // A local push can precede the first import of the external history.
    checked(&mut import(&external));
    let external_review = format!("{project}/merge_requests/4");
    let external_versions = format!("{external_review}/versions");
    let local_head = Api::new(&base, &owner).post(
        &format!("{project}/repository/commits"),
        json!({
            "branch":"external","commit_message":"Local change",
            "actions":[{"action":"create","file_path":"local.txt","content":"local"}]
        }),
    );
    let local = wait_for(8, "the local version before external import", || {
        let list = get(&external_versions);
        (list[0]["head_commit_sha"] == local_head["id"]).then_some(list)
    });
    assert_eq!(local.as_array().unwrap().len(), 1);
    assert!(local[0]["id"].as_i64().unwrap() < 98);

    let reject_latest = |source: &Value| {
        for preview in [true, false] {
            let mut command = import(source);
            command.arg("--external-diffs").arg(&path);
            if preview {
                command.arg("--dry-run");
            }
            let rejected = command.output().unwrap();
            assert!(!rejected.status.success());
            assert!(
                String::from_utf8_lossy(&rejected.stderr)
                    .contains("external diff manifest does not match the declared latest version")
            );
            assert_eq!(get(&external_versions), local);
        }
    };
    // Version 99 is declared but missing. The local push cannot stand in for it.
    reject_latest(&external);
    // File order and timestamps both put 98 last. The highest ID is still 99.
    fs::write(&path, format!("{manifest}\n{prior}\n")).unwrap();
    let mut stale = external.clone();
    stale["latest_merge_request_diff_id"] = json!(98);
    reject_latest(&stale);
    stale
        .as_object_mut()
        .unwrap()
        .remove("latest_merge_request_diff_id");
    checked(
        import(&stale)
            .arg("--external-diffs")
            .arg(&path)
            .arg("--dry-run"),
    );
    assert_eq!(get(&external_versions), local);
    let import_versions = |target: &Postgres, storage: &std::path::Path, count: usize| {
        let replay = || {
            let mut cmd = import_to(target, storage, &external);
            cmd.arg("--external-diffs").arg(&path);
            cmd
        };
        if count == 0 {
            // A matching receipt for the latest version cannot excuse a stale earlier blob.
            let prior = dir.join("prior.bin");
            fs::write(&prior, text.replace("during", "edited")).unwrap();
            let bad = replay().output().unwrap();
            assert!(!bad.status.success());
            assert!(
                String::from_utf8_lossy(&bad.stderr)
                    .contains("external diff blob checksum mismatch")
            );
            fs::write(prior, text).unwrap();
        }
        let output = checked(&mut replay());
        let expected = format!("{count} external diff versions imported");
        let output = std::str::from_utf8(&output).unwrap();
        assert!(output.lines().any(|line| line == expected));
    };
    import_versions(&db, &repos, 2);
    let before_replay = get(&external_versions);
    assert_eq!(before_replay.as_array().unwrap().len(), 3);
    let prior_detail = format!("{external_versions}/98");
    let external_detail = format!("{external_versions}/99");
    let prior_version = get(&prior_detail);
    assert_eq!(prior_version["diffs"], earlier["diffs"]);
    let other = get(&external_detail);
    assert_eq!(other["diffs"], initial["diffs"]);
    let prior_unified = format!("{prior_detail}?unidiff=true");
    let latest_unified = format!("{external_detail}?unidiff=true");
    let mut unified = first["files"].clone();
    unified[0]["diff"] = json!(format!("--- a/file.bin\n+++ b/file.bin\n{text}"));
    import_versions(&db, &repos, 0);
    audit(&row, Some((&external, &path)), None);

    // Keep both MRs and the latest external version. Only the older 62:98 is missing.
    let latest_only = dir.join("latest-only.ndjson");
    fs::write(&latest_only, format!("{manifest}\n")).unwrap();
    let (mut command, inventory, mut document) =
        prepare_audit(&db, &row, Some((&external, &latest_only)), &["61:user:2"]);
    let key = "merge_request_diff_versions";
    document["projects"][0]["relations"][key] = expected(&["61:84", "61:87", "62:98", "62:99"]);
    fs::write(inventory, document.to_string()).unwrap();
    let result = command.output().unwrap();
    assert!(!result.status.success());
    let report: Value = serde_json::from_slice(&result.stdout).unwrap();
    let check = &report["reconciliation"];
    assert_eq!(check["passed"], false);
    let mut seen = expected(&["61:84", "61:87", "62:99"]);
    seen["source"] = json!("present");
    seen["outcomes"] = json!({"verified":{"matched":2},"changed":{"diff_version_set_differs":1}});
    assert_eq!(check["relations"][key], seen);
    assert_eq!(
        check["problems"],
        json!([
            {"relation":"merge_requests","problem":"unexplained_outcome","action":"changed",
                "reason":"diff_version_set_differs","expected":0,"actual":1},
            {"relation":key,"problem":"record_count_differs","expected":4,"actual":3},
            {"relation":key,"problem":"unexplained_outcome","action":"changed",
                "reason":"diff_version_set_differs","expected":0,"actual":1}
        ])
    );

    let reject_blob = |reason: &str| {
        audit(
            &row,
            Some((&external, &path)),
            Some(("merge_requests", "missing_or_invalid_external_diff_blob")),
        );
        let rejected = import(&external)
            .arg("--external-diffs")
            .arg(&path)
            .output()
            .unwrap();
        assert!(!rejected.status.success());
        assert!(String::from_utf8_lossy(&rejected.stderr).contains(reason));
        assert_eq!(get(&external_detail), other);
    };
    fs::remove_file(dir.join("diff.bin")).unwrap();
    reject_blob("open external diff blob");
    fs::write(dir.join("diff.bin"), diff.replace("file.bin", "fake.bin")).unwrap();
    reject_blob("checksum mismatch");
    // Neither original blob is available during the restart or the first restored read.
    fs::remove_file(dir.join("prior.bin")).unwrap();

    // Give the revision about to be replaced a live vote of its own.
    let advanced = pushed[0]["head_commit_sha"].as_str().unwrap();
    let active = client.post(&approve, json!({"sha":advanced}));
    assert_eq!(active["approved"], true);
    check_graphql(client, true);

    // Replace the source history over the disposable server's Git transport.
    // The superseded post-import commit is no longer reachable from any branch.
    git(&["switch", "-c", "rewritten", "main"]);
    fs::write(dir.join("file.bin"), b"rewritten\n").unwrap();
    git(&["commit", "-am", "Rewrite feature from the advanced target"]);
    let rewritten = git(&["rev-parse", "HEAD"]);
    let repo = get(project);
    let remote = repo["http_url_to_repo"].as_str().unwrap();
    assert!(remote.starts_with(&format!("{base}/")));
    checked(
        owner
            .git(dir)
            .args(["push", remote, "+HEAD:refs/heads/feature"]),
    );
    let after_force = wait_for(8, "a version for the rewritten head", || {
        let list = get(&versions);
        (list[0]["head_commit_sha"] == rewritten).then_some(list)
    });
    let changes = after_force.as_array().unwrap();
    assert_eq!(&changes[1..], pushed.as_array().unwrap().as_slice());
    let superseded = format!("{versions}/{}", pushed[0]["id"]);
    let previous = get(&superseded);
    assert_eq!(previous["head_commit_sha"], pushed[0]["head_commit_sha"]);
    assert!(
        previous["diffs"]
            .as_array()
            .unwrap()
            .iter()
            .any(|d| d["new_path"] == "next.txt")
    );
    let comments = format!("{review}/discussions/{thread}");
    let note_list = format!("{comments}/notes");
    let note_id = discussion["notes"][0]["id"].as_i64().unwrap();
    let note_url = format!("{note_list}/{note_id}");
    let verify = |base: &str| {
        for actor in [&owner, &reviewer] {
            let api = Api::new(base, actor);
            let mr = api.get(&review);
            assert_eq!(mr["iid"], 3);
            assert_eq!(mr["author"]["username"], "owner");
            assert_eq!(mr["sha"], rewritten);
            assert_eq!(mr["created_at"], opened);
            assert_eq!(api.get(&versions), after_force);
            assert_eq!(api.get(&external_versions), before_replay);
            // Only the text patch gains headers. The binary notice remains byte-identical.
            assert_eq!(api.get(&prior_unified)["diffs"], unified);
            assert_eq!(api.get(&latest_unified)["diffs"], version["files"]);
            let latest = api.get(&external_review);
            assert_eq!(latest["sha"], local_head["id"]);
            assert_eq!(latest["changes_count"], "2");
            assert_eq!(api.get(&format!("{external_versions}?per_page=1")), local);
            for (page, id, created) in [(2, 99, opened), (3, 98, date)] {
                let items = api.get(&format!("{external_versions}?per_page=1&page={page}"));
                assert_eq!(items.as_array().unwrap().len(), 1);
                assert_eq!(items[0]["id"], id);
                assert_eq!(items[0]["created_at"], created);
            }
            for (path, expected) in [
                (&first_detail, &earlier),
                (&detail, &initial),
                (&superseded, &previous),
                (&prior_detail, &prior_version),
                (&external_detail, &other),
            ] {
                let restored = api.get(path);
                for key in [
                    "id",
                    "created_at",
                    "base_commit_sha",
                    "start_commit_sha",
                    "head_commit_sha",
                    "patch_id_sha",
                    "diffs",
                ] {
                    assert_eq!(restored[key], expected[key], "{path} {key}");
                }
                // Commit links contain a new server origin after restart.
                let ids = |version: &Value| {
                    version["commits"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|commit| commit["id"].clone())
                        .collect::<Vec<_>>()
                };
                assert_eq!(ids(&restored), ids(expected));
            }
            let notes = api.get(&comments);
            assert_eq!(notes["id"], thread);
            assert_eq!(notes["notes"].as_array().unwrap().len(), 1);
            assert_eq!(notes["resolvable"], true);
            assert_eq!(notes["resolved"], true);
            let note = &notes["notes"][0];
            assert_eq!(api.get(&note_list), notes["notes"]);
            assert_eq!(&api.get(&note_url), note);
            assert_eq!(note["id"], note_id);
            assert_eq!(note["author"]["username"], "reviewer");
            assert_eq!(note["created_at"], opened);
            assert_eq!(note["body"], "First patch");
            assert_eq!(note["position"], position);
            assert_eq!(note["resolved"], true);
            assert_eq!(note["resolved_by"]["username"], "owner");
            assert_eq!(api.get(&votes), approval);
            let current = api.get(&current_votes);
            assert_eq!(current["approved"], false);
            assert_eq!(current["approved_by"], json!([]));
            assert_eq!(current["user_has_approved"], false);
            check_graphql(api, false);
        }
        let outside = Api::new(base, &outsider);
        assert_eq!(outside.get("/api/v4/user")["username"], "outsider");
        for path in [
            &review,
            &comments,
            &note_list,
            &note_url,
            &votes,
            &current_votes,
            &versions,
            &first_detail,
            &detail,
            &superseded,
            &external_review,
            &external_versions,
            &prior_detail,
            &external_detail,
            &prior_unified,
            &latest_unified,
        ] {
            assert_eq!(outside.send("GET", path, None).0, 404);
        }
    };
    verify(&base);
    drop(app);
    let (restarted, base) = serve(db.forge(), dir);
    verify(&base);
    drop(restarted);
    let backup = dir.join("backup");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(&repos)
            .arg("--destination")
            .arg(&backup),
    );
    let fresh = dir.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let restored = Postgres::start(&fresh);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(fresh.join("repos")),
    );
    let (_app, base) = serve(restored.forge(), &fresh);
    verify(&base);

    // A stale client cannot cast or withdraw a vote on the restored head.
    let client = Api::new(&base, &reviewer);
    let withdraw = format!("{review}/unapprove");
    client.expect("GET", &format!("{current_votes}?sha={advanced}"), None, 409);
    client.expect("POST", &approve, Some(json!({"sha":advanced})), 409);
    let fresh_vote = client.post(&approve, json!({"sha":rewritten}));
    assert_eq!(fresh_vote["user_has_approved"], true);
    let latest = &fresh_vote["approved_by"][0];
    assert_eq!(latest["user"]["id"], reviewer_id);
    assert_ne!(latest["approved_at"].as_str().unwrap(), date);
    client.expect("POST", &withdraw, Some(json!({"sha":advanced})), 409);
    assert_eq!(client.get(&current_votes), fresh_vote);
    check_graphql(client, true);

    // Replaying the CE export must preserve a local approval and its later withdrawal.
    let replay_original = || {
        checked(import_to(&restored, &fresh.join("repos"), &row).arg("--inline-diffs"));
    };
    replay_original();
    assert_eq!(client.get(&current_votes), fresh_vote);
    assert_eq!(client.get(&votes), approval);
    check_graphql(Api::new(&base, &owner), true);

    let withdrawn = client.post(&withdraw, json!({"sha":rewritten}));
    assert_eq!(withdrawn["approved"], false);
    assert_eq!(withdrawn["approved_by"], json!([]));
    check_graphql(client, false);
    assert_eq!(client.get(&votes), approval);

    replay_original();
    assert_eq!(client.get(&current_votes), withdrawn);
    fs::write(dir.join("diff.bin"), diff).unwrap();
    fs::write(dir.join("prior.bin"), text).unwrap();
    import_versions(&restored, &fresh.join("repos"), 0);
    verify(&base);

    // The parent receipt excludes approvals. After deletion it cannot tell the
    // imported vote from one supplied for the first time in a later export.
    fs::write(&users, "1\towner\n2\treviewer\n3\toutsider\n").unwrap();
    let mut later = row.clone();
    later["approvals"] = json!([row["approvals"][0], {"user_id":3,"created_at":date}]);
    let (mut command, _, _) = prepare_audit(
        &restored,
        &later,
        Some((&external, &path)),
        &["61:user:2", "61:user:3"],
    );
    let mut outcomes = || {
        let result = command.output().unwrap();
        assert!(!result.status.success());
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        let check = &report["reconciliation"];
        assert_eq!(check["passed"], false);
        assert!(check["problems"].as_array().unwrap().iter().any(|p| {
            p["relation"] == "merge_request_approvals"
                && p["problem"] == "unexplained_outcome"
                && p["action"] == "absent"
        }));
        check["relations"]["merge_request_approvals"]["outcomes"].clone()
    };
    assert_eq!(
        outcomes(),
        json!({"verified":{"matched":1},"absent":{"no_import_receipt":1}})
    );
    Api::new(&base, &owner).expect("DELETE", &review, None, 204);
    client.expect("GET", &votes, None, 404);
    assert_eq!(outcomes(), json!({"absent":{"parent_review_deleted":2}}));
    let replay = import_to(&restored, &fresh.join("repos"), &row)
        .arg("--inline-diffs")
        .output()
        .unwrap();
    assert!(!replay.status.success());
    assert!(
        String::from_utf8_lossy(&replay.stderr)
            .contains("diff belongs to a merge request deleted after import")
    );
    client.expect("GET", &review, None, 404);
    client.expect("GET", &votes, None, 404);
    assert_eq!(outcomes(), json!({"absent":{"parent_review_deleted":2}}));

    // MR 62 first receives its CE vote after the local push and cold restore.
    // Replaying that backfill must leave the newer revision unapproved.
    let local_sha = local_head["id"].as_str().unwrap();
    assert_ne!(local_sha, head.as_str());
    let history = format!("{external_review}/imported_approvals");
    let current = format!("{external_review}/approvals?sha={local_sha}");
    assert_eq!(client.get(&history), json!([]));
    let vote_at = "2026-01-02T03:04:03.654321Z";
    external["approvals"] = json!([{"user_id":2,"created_at":vote_at}]);
    for _ in 0..2 {
        checked(
            import_to(&restored, &fresh.join("repos"), &external)
                .arg("--external-diffs")
                .arg(&path),
        );
        for reader in [Api::new(&base, &owner), client] {
            let votes = reader.get(&history);
            assert_eq!(votes.as_array().unwrap().len(), 1);
            assert_eq!(votes[0]["user"]["id"], reviewer_id);
            assert_eq!(votes[0]["approved_at"], vote_at);
            let active = reader.get(&current);
            assert_eq!(active["approved"], false);
            assert_eq!(active["approved_by"], json!([]));
            assert_eq!(active["user_has_approved"], false);
        }
    }
    Api::new(&base, &outsider).expect("GET", &history, None, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl or a disposable local CE pair"]
fn prepared_mr_reports_the_latest_diff_file_count_for_both_roles() {
    use super::{deploy_keys::api, paired::with_project};

    if let Ok(url) = std::env::var("FORGE_TEST_CE_URL") {
        assert!(
            url.trim_end_matches('/')
                .strip_prefix("http://127.0.0.1:")
                .and_then(|port| port.parse::<u16>().ok())
                .is_some_and(|port| port > 0)
        );
    }
    with_project(
        json!({
            "visibility":"private","default_branch":"main","initialize_with_readme":true,
            "builds_access_level":"disabled","merge_requests_access_level":"enabled"
        }),
        |base, owner, peer, project| {
            let root = format!("/api/v4/projects/{}", project["id"]);
            let post = |suffix: &str, body| {
                api(
                    base,
                    &format!("{root}/{suffix}"),
                    owner,
                    "POST",
                    Some(body),
                    201,
                )
            };
            let first = post(
                "repository/commits",
                json!({
                    "branch":"topic","start_branch":"main","commit_message":"Add guide",
                    "actions":[{"action":"create","file_path":"guide.txt","content":"one"}]
                }),
            );
            let mr = post(
                "merge_requests",
                json!({"source_branch":"topic","target_branch":"main","title":"Review guide"}),
            );
            let path = format!("{root}/merge_requests/{}", mr["iid"]);
            api(base, &path, peer, "GET", None, 404);
            let reader = api(base, "/api/v4/user", peer, "GET", None, 200);
            post("members", json!({"user_id":reader["id"],"access_level":20}));
            let verify = |head: &Value, count: usize| {
                let expected = count.to_string();
                wait_for(30, "the new head and collected diff version", || {
                    let row = api(base, &path, owner, "GET", None, 200);
                    if row["diff_refs"]["head_sha"] != head["id"] || !row["prepared_at"].is_string()
                    {
                        return None;
                    }
                    let versions = api(base, &format!("{path}/versions"), owner, "GET", None, 200);
                    (versions[0]["head_commit_sha"] == head["id"]
                        && versions[0]["real_size"].as_str() == Some(expected.as_str()))
                    .then_some(())
                });
                let diffs = api(base, &format!("{path}/diffs"), owner, "GET", None, 200);
                assert_eq!(diffs.as_array().unwrap().len(), count);
                for (actor, can_merge) in [(owner, true), (peer, false), (owner, true)] {
                    let row = api(base, &path, actor, "GET", None, 200);
                    assert_eq!(row["diff_refs"]["head_sha"], head["id"]);
                    assert_eq!(row["changes_count"].as_str(), Some(expected.as_str()));
                    assert_eq!(row["user"]["can_merge"], can_merge);
                }
            };
            verify(&first, 1);
            let second = post(
                "repository/commits",
                json!({
                    "branch":"topic","commit_message":"Add second guide",
                    "actions":[{"action":"create","file_path":"second.txt","content":"two"}]
                }),
            );
            assert_ne!(first["id"], second["id"]);
            verify(&second, 2);
            let poll = format!("{path}?include_rebase_in_progress=true");
            let polled = api(base, &poll, peer, "GET", None, 200);
            assert_eq!(polled["rebase_in_progress"], false);
            assert_eq!(polled["diff_refs"]["head_sha"], second["id"]);
            assert_eq!(polled["changes_count"], "2");
            // A previously authorized reader must not see the warm entry.
            api(
                base,
                &format!("{root}/members/{}", reader["id"]),
                owner,
                "DELETE",
                None,
                204,
            );
            api(base, &path, peer, "GET", None, 404);
            api(base, &poll, peer, "GET", None, 404);
            let final_row = api(base, &path, owner, "GET", None, 200);
            assert_eq!(final_row["changes_count"].as_str(), Some("2"));
        },
    );
}

#[path = "merge_request_versions/rebase.rs"]
mod rebase;

#[path = "merge_request_versions/closed.rs"]
mod closed;
