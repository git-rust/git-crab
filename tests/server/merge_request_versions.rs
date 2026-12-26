use super::{Postgres, checked, request, serve, wait_for};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_imported_review_versions_after_target_update_push_and_retry() {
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
    let account = |user: &str| {
        let token = String::from_utf8(checked(db.forge().args(["create-user", user]))).unwrap();
        let header = dir.join(user);
        let basic = STANDARD.encode(format!("{user}:{}", token.trim()));
        fs::write(&header, format!("Authorization: Basic {basic}\n")).unwrap();
        format!("@{}", header.display())
    };
    let owner = account("owner");
    let _reviewer = account("reviewer");
    let outsider = account("outsider");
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
    let (_app, base) = serve(db.forge(), dir);
    let project = "/api/v4/projects/owner%2Farchive";
    let versions = format!("{project}/merge_requests/3/versions");
    let first_detail = format!("{versions}/84");
    let detail = format!("{versions}/87");
    let get = |path: &str| -> Value {
        let (status, body) = request(&base, path, &["--header", &owner]);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str(&body).unwrap()
    };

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
    let import = |source: &Value| {
        let input = dir.join("reviews.ndjson");
        fs::write(&input, format!("{source}\n")).unwrap();
        let mut cmd = db.forge();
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
        .arg(&repos);
        cmd
    };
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
    let audit = |data: &Value,
                 extra: Option<(&Value, &std::path::Path)>,
                 expected_reason: Option<(&str, &str)>| {
        use super::import_reconciliation::expected;
        let tree = dir.join("tree");
        fs::create_dir_all(&tree).unwrap();
        let mut source = format!("{data}\n");
        let mut ids = vec!["61"];
        let mut command = db.forge();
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
        fs::write(
            &manifest,
            json!({"format_version":1,"projects":[{"source_project":8,
            "relations":{"merge_requests":expected(&ids),"merge_request_notes":expected(&["91"]),
            "merge_request_approvals":expected(&["61:user:2"])}}]})
            .to_string(),
        )
        .unwrap();
        let result = command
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
            .arg(manifest)
            .output()
            .unwrap();
        let summary = String::from_utf8_lossy(&result.stdout);
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        let check = &report["reconciliation"];
        assert_eq!(
            result.status.success(),
            expected_reason.is_none(),
            "{summary}"
        );
        assert_eq!(check["passed"], expected_reason.is_none(), "{summary}");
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
    assert_eq!(discussion["notes"][0]["position"], position);
    assert_eq!(discussion["notes"][0]["resolved"], true);
    let approval = get(&format!("{project}/merge_requests/3/imported_approvals"));
    assert_eq!(approval[0]["user"]["username"], "reviewer");
    assert_eq!(approval[0]["approved_at"], date);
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
        assert_eq!(request(&base, path, &["--header", &outsider]).0, 404);
    }
    let mut collision = row.clone();
    collision["id"] = json!(62);
    collision["iid"] = json!(4);
    collision["source_branch"] = json!("external");
    for index in 0..2 {
        collision["inline_diffs"][index]["merge_request_id"] = json!(62);
    }
    reject(&collision);
    let (status, body) = request(
        &base,
        &format!("{project}/repository/files/next.txt"),
        &[
            "--header",
            &owner,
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
    assert_eq!(
        get(&format!("{project}/merge_requests/3/imported_approvals")),
        approval
    );
    assert_eq!(
        get(&format!("{project}/merge_requests/3/approvals"))["approved"],
        false
    );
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
    let manifest = json!({"source_project":8,"source_review":62,"version_id":99,
        "created_at":date,"base_commit_sha":ancestor,"start_commit_sha":start,"head_commit_sha":head,
        "blob":"diff.bin","sha256":format!("{:x}", Sha256::digest(diff)),"size":diff.len(),
        "metadata":{"state":"collected","real_size":"1","commits":[{"id":head}],"files":[slice]}});
    let path = dir.join("external.ndjson");
    fs::write(&path, format!("{manifest}\n")).unwrap();
    fs::write(dir.join("diff.bin"), diff).unwrap();
    checked(import(&external).arg("--external-diffs").arg(&path));
    checked(import(&external).arg("--external-diffs").arg(&path));
    fs::write(dir.join("diff.bin"), diff.replace("file.bin", "fake.bin")).unwrap();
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
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("checksum mismatch"));
    let other = get(&format!("{project}/merge_requests/4/versions/99"));
    assert_eq!(other["diffs"], initial["diffs"]);
}
