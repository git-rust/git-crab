use crate::{Api, GitAccount, Postgres, checked, import_reconciliation::expected, request, serve};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path, process::Command};

const PROJECT: &str = "/api/v4/projects/owner%2Farchive";
const OPENED: &str = "2026-03-01T08:30:01.123456Z";
const CLOSED: &str = "2026-03-01T09:00:01.123456Z";
const EVENT_TIME: &str = "2026-03-01T09:00:01.012345Z";

fn git(dir: &Path, args: &[&str]) -> String {
    let bytes = checked(
        Command::new("git")
            .current_dir(dir)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .args([
                "-c",
                "user.name=Writer",
                "-c",
                "user.email=writer@example.invalid",
            ])
            .args(args),
    );
    String::from_utf8(bytes).unwrap().trim().to_owned()
}

fn source(dir: &Path) -> Value {
    git(dir, &["init", "-b", "main"]);
    fs::write(dir.join("proposal.txt"), "before\n").unwrap();
    git(dir, &["add", "proposal.txt"]);
    git(dir, &["commit", "-m", "Original"]);
    let base = git(dir, &["rev-parse", "HEAD"]);
    // The earlier target tip is independent of both heads and current main.
    // Its reachability must be checked even when both patches are unchanged.
    git(dir, &["switch", "-c", "first-target"]);
    git(dir, &["commit", "--allow-empty", "-m", "First target tip"]);
    let first_start = git(dir, &["rev-parse", "HEAD"]);
    let mut versions = Vec::new();
    // Two sibling commits from a rewritten branch. Existing project tags
    // preserve each revision after the source branch has gone.
    for (id, tag, change, date, start) in [
        (84, "first", "initial", OPENED, &first_start),
        (
            87,
            "last",
            "replacement",
            "2026-03-01T08:45:01.246810Z",
            &base,
        ),
    ] {
        git(dir, &["switch", "-C", "removed", "main"]);
        fs::write(dir.join("proposal.txt"), format!("{change}\n")).unwrap();
        git(dir, &["commit", "-am", change]);
        git(dir, &["tag", tag]);
        let head = git(dir, &["rev-parse", "HEAD"]);
        let patch = Sha256::digest(format!(
            "diff --git a/proposal.txt b/proposal.txt\n--- a/proposal.txt\n+++ b/proposal.txt\n-before\n+{change}\n"
        ));
        versions.push(json!({
            "id":id,"project_id":8,"merge_request_id":61,"diff_type":1,"stored_externally":false,
            "created_at":date,"state":"collected","real_size":"1","base_commit_sha":base,
            "start_commit_sha":start,"head_commit_sha":head,"patch_id_sha":format!("{patch:x}"),
            "files_count":1,"commits_count":1,"commits":[head],"files":[{
                "old_path":"proposal.txt","new_path":"proposal.txt","a_mode":"100644","b_mode":"100644",
                "new_file":false,"deleted_file":false,"renamed_file":false,"generated_file":false,
                "collapsed":false,"too_large":false,"diff":format!("@@ -1 +1 @@\n-before\n+{change}\n")
            }]
        }));
    }
    git(dir, &["switch", "main"]);
    git(dir, &["branch", "-D", "removed"]);
    git(
        dir,
        &["bundle", "create", "source.bundle", "--branches", "--tags"],
    );
    json!({
        "id":61,"iid":3,"target_project_id":8,"source_project_id":8,"state":"closed",
        "title":"Archived proposal","author_id":2,"created_at":OPENED,"updated_at":CLOSED,
        "source_branch":"removed","target_branch":"main","metrics":{"latest_closed_at":CLOSED,"latest_closed_by_id":1},
        "resource_state_events":[{
            "id":93,"merge_request_id":61,"issue_id":null,"user_id":1,"created_at":EVENT_TIME,"state":"closed",
            "source_commit":null,"source_merge_request_id":null,
            "close_after_error_tracking_resolve":false,"close_auto_resolve_prometheus_alert":false
        }],
        "merge_request_diff":{"base_commit_sha":base,"start_commit_sha":base,
                              "head_commit_sha":versions[1]["head_commit_sha"]},
        "latest_merge_request_diff_id":87,"inline_diff_ids":[84,87],"inline_diffs":versions
    })
}

fn reconcile(db: &Postgres, dir: &Path, row: &Value) -> Value {
    reconcile_versions(db, dir, row, None)
}

fn reconcile_versions(db: &Postgres, dir: &Path, row: &Value, versions: Option<&[&str]>) -> Value {
    let tree = dir.join("export");
    fs::create_dir_all(&tree).unwrap();
    fs::write(tree.join("merge_requests.ndjson"), format!("{row}\n")).unwrap();
    let manifest = dir.join("manifest.json");
    let event_id = if row["resource_state_events"][0].get("id").is_some() {
        "93"
    } else {
        "null"
    };
    let mut relations = json!({"merge_requests":expected(&["61"]),
                               "merge_request_state_events":expected(&[event_id])});
    if let Some(ids) = versions {
        relations["merge_request_diff_versions"] = expected(ids);
    }
    let document =
        json!({"format_version":1,"projects":[{"source_project":8,"relations":relations}]});
    fs::write(&manifest, document.to_string()).unwrap();
    let result = db
        .forge()
        .args([
            "audit-project-export",
            "--owner",
            "owner",
            "--name",
            "archive",
            "--source-project",
            "8",
            "--users",
        ])
        .arg(dir.join("users.tsv"))
        .arg("--source")
        .arg(tree)
        .arg("--manifest")
        .arg(manifest)
        .output()
        .unwrap();
    let mut report: Value = serde_json::from_slice(&result.stdout).unwrap();
    let checks = report["reconciliation"].take();
    assert_eq!(checks["passed"], result.status.success());
    checks
}

fn audit(db: &Postgres, dir: &Path, row: &Value, problem: Option<&str>) {
    let checks = reconcile(db, dir, row);
    assert_eq!(checks["passed"], problem.is_none());
    if let Some(reason) = problem {
        assert_eq!(
            checks["relations"]["merge_requests"]["outcomes"]["changed"][reason],
            1
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn preserves_closed_versions_without_recreating_a_deleted_branch() {
    let root = tempfile::tempdir().unwrap();
    let dir = root.path();
    let row = source(dir);
    let db = Postgres::start(dir);
    let token = checked(db.forge().args(["create-user", "owner"]));
    checked(db.forge().args(["create-user", "author"]));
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
    let repo = fs::read_dir(&repos)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| path.extension().is_some_and(|ext| ext == "git"))
        .unwrap();
    let refs = git(&repo, &["show-ref"]);
    let users = dir.join("users.tsv");
    fs::write(&users, "1\towner\n2\tauthor\n").unwrap();
    let import = |db: &Postgres, repos: &Path, record: &Value| {
        let input = dir.join("reviews.ndjson");
        fs::write(&input, format!("{record}\n")).unwrap();
        let mut command = db.forge();
        command
            .args([
                "import-merge-requests",
                "--owner",
                "owner",
                "--name",
                "archive",
                "--source-project",
                "8",
                "--inline-diffs",
                "--users",
            ])
            .arg(&users)
            .arg("--source")
            .arg(input)
            .arg("--repos")
            .arg(repos);
        command
    };
    let reject = |record: &Value, reason: &str| {
        let result = import(&db, &repos, record).output().unwrap();
        let error = String::from_utf8_lossy(&result.stderr);
        assert!(
            !result.status.success() && error.contains(reason),
            "{error}"
        );
    };
    for key in ["inline_diff_ids", "merge_request_diff"] {
        let mut invalid = row.clone();
        invalid.as_object_mut().unwrap().remove(key);
        reject(&invalid, "conflicting closed merge request history");
    }
    for key in ["resource_state_events", "metrics"] {
        let mut invalid = row.clone();
        invalid.as_object_mut().unwrap().remove(key);
        reject(&invalid, "manual closure");
    }
    let mut ambiguous = row.clone();
    let mut earlier = row["resource_state_events"][0].clone();
    earlier["id"] = json!(92);
    earlier["created_at"] = json!("2026-03-01T08:59:00Z");
    ambiguous["resource_state_events"]
        .as_array_mut()
        .unwrap()
        .insert(0, earlier);
    reject(&ambiguous, "single manual closure event");
    let mut missing = row.clone();
    missing["resource_state_events"] = json!([]);
    for (record, reason) in [
        (&ambiguous, "ambiguous_manual_closure"),
        (&missing, "missing_manual_closure_event"),
    ] {
        let report = reconcile(&db, dir, record);
        assert_eq!(report["passed"], false);
        assert_eq!(
            report["relations"]["merge_request_state_events"]["source"],
            "unreadable"
        );
        let problems = report["problems"].as_array().unwrap();
        assert!(problems.iter().any(|p| {
            p["relation"] == "merge_request_state_events"
                && p["problem"] == "source_unreadable"
                && p["reason"] == reason
        }));
        assert_eq!(
            problems
                .iter()
                .filter(|p| p.get("reason").is_some())
                .count(),
            1
        );
        assert!(!report.to_string().contains("single manual closure event"));
    }
    let mut unmapped = row.clone();
    unmapped["metrics"]["latest_closed_by_id"] = json!(77);
    unmapped["resource_state_events"][0]["user_id"] = json!(77);
    reject(&unmapped, "no local username mapped for source user");
    for (field, value) in [
        ("user_id", json!(2)),
        ("merge_request_id", json!(62)),
        ("source_commit", json!("a".repeat(40))),
        ("source_merge_request_id", json!(62)),
        ("close_after_error_tracking_resolve", json!(true)),
    ] {
        let mut invalid = row.clone();
        invalid["resource_state_events"][0][field] = value;
        reject(&invalid, "manual closure");
    }
    for key in ["base_commit_sha", "start_commit_sha", "head_commit_sha"] {
        let mut invalid = row.clone();
        invalid["merge_request_diff"][key] = row["inline_diffs"][0]["head_commit_sha"].clone();
        reject(&invalid, "conflicting closed merge request history");
    }
    let mut invalid = row.clone();
    invalid["metrics"]["latest_closed_at"] = json!(OPENED);
    reject(&invalid, "conflicting closed merge request history");
    let mut omitted = row.clone();
    omitted["inline_diffs"].as_array_mut().unwrap().remove(0);
    reject(
        &omitted,
        "missing, duplicate or unordered inline diff versions",
    );
    // The same export can lose both a diff and its index entry. Check an
    // independent inventory even before the first import creates receipts.
    let inventory = ["61:84", "61:87"];
    let mut truncated = omitted.clone();
    truncated["inline_diff_ids"] = json!([87]);
    let result = reconcile_versions(&db, dir, &truncated, Some(&inventory));
    assert!(result["problems"].as_array().unwrap().iter().any(|p| {
        p["relation"] == "merge_request_diff_versions"
            && p["problem"] == "record_count_differs"
            && p["expected"] == 2
            && p["actual"] == 1
    }));
    let private_only = |reference: &str, version: i64| {
        let sha = git(&repo, &["rev-parse", reference]);
        git(&repo, &["update-ref", "refs/forge/private", &sha]);
        git(&repo, &["update-ref", "-d", reference]);
        reject(
            &row,
            &format!("version {version} is not reachable through project branches or tags"),
        );
        git(&repo, &["update-ref", reference, &sha]);
        git(&repo, &["update-ref", "-d", "refs/forge/private"]);
        assert_eq!(git(&repo, &["show-ref"]), refs);
    };
    private_only("refs/heads/first-target", 84);
    private_only("refs/tags/first", 84);
    private_only("refs/tags/last", 87);
    // The first head still exists as a Git object, but no ref retains it.
    // A valid latest tag alone cannot justify importing either version.
    let first = row["inline_diffs"][0]["head_commit_sha"].as_str().unwrap();
    git(&repo, &["update-ref", "-d", "refs/tags/first", first]);
    assert_eq!(git(&repo, &["cat-file", "-t", first]), "commit");
    assert!(git(&repo, &["for-each-ref", "--contains", first]).is_empty());
    assert_eq!(
        git(&repo, &["rev-parse", "refs/tags/last"]),
        row["inline_diffs"][1]["head_commit_sha"].as_str().unwrap()
    );
    reject(
        &row,
        "closed review diff version 84 is not reachable through project branches or tags",
    );
    let report = reconcile(&db, dir, &row);
    assert_eq!(report["passed"], false);
    for relation in ["merge_requests", "merge_request_state_events"] {
        assert_eq!(
            report["relations"][relation]["outcomes"],
            json!({"absent":{"no_import_receipt":1}})
        );
    }
    // A branches-only bundle retains both target tips but neither proposal commit.
    let branches = dir.join("branches");
    let bare = branches.join(repo.file_name().unwrap());
    git(dir, &["bundle", "create", "branches.bundle", "--branches"]);
    git(
        dir,
        &[
            "clone",
            "--bare",
            "-b",
            "main",
            "branches.bundle",
            bare.to_str().unwrap(),
        ],
    );
    let objects = git(
        &bare,
        &[
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname)",
        ],
    );
    for version in row["inline_diffs"].as_array().unwrap() {
        assert!(objects.contains(version["start_commit_sha"].as_str().unwrap()));
        assert!(!objects.contains(version["head_commit_sha"].as_str().unwrap()));
    }
    let refused = import(&db, &branches, &row).output().unwrap();
    assert!(!refused.status.success());
    assert!(String::from_utf8_lossy(&refused.stderr).contains(
        "closed review diff version 84 is not reachable through project branches or tags"
    ));
    let failed = reconcile_versions(&db, dir, &row, Some(&inventory));
    assert_eq!(failed["passed"], false);
    for relation in ["merge_requests", "merge_request_state_events"] {
        assert_eq!(failed["relations"][relation], report["relations"][relation]);
    }
    let mut absent = expected(&inventory);
    absent["source"] = json!("present");
    absent["outcomes"] = json!({"absent":{"no_import_receipt":2}});
    assert_eq!(failed["relations"]["merge_request_diff_versions"], absent);
    assert!(failed["problems"].as_array().unwrap().contains(&json!({
        "relation":"merge_request_diff_versions","problem":"unexplained_outcome",
        "action":"absent","reason":"no_import_receipt","expected":0,"actual":2
    })));
    let counts = checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "SELECT (SELECT count(*) FROM reviews),
                (SELECT count(*) FROM review_diff_versions),
                (SELECT count(*) FROM gitlab_review_external_diffs)",
    ]));
    assert_eq!(counts, b"0|0|0\n");
    git(&repo, &["update-ref", "refs/tags/first", first]);
    assert_eq!(git(&repo, &["show-ref"]), refs);
    let event_sequence = || {
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            "SELECT last_value,is_called FROM resource_events_id_seq",
        ]))
    };
    let before = event_sequence();
    checked(import(&db, &repos, &row).arg("--dry-run"));
    assert_eq!(event_sequence(), before);
    let (app, base) = serve(db.forge(), dir);
    let owner = GitAccount::with_token(
        dir,
        &base,
        "owner",
        std::str::from_utf8(&token).unwrap().trim(),
    );
    let reviewer = GitAccount::create(&db, dir, &base, "reviewer");
    let outsider = GitAccount::create(&db, dir, &base, "outsider");
    let api = Api::new(&base, &owner);
    assert_eq!(api.get(&format!("{PROJECT}/merge_requests")), json!([]));
    let reviewer_id = Api::new(&base, &reviewer).get("/api/v4/user")["id"].clone();
    api.post(
        &format!("{PROJECT}/members"),
        json!({"user_id":reviewer_id,"access_level":30}),
    );
    // A prior archive lacks both sources of attribution. Enrich it once without
    // fabricating the closer from the MR author or recreating a removed event.
    let mut legacy = row.clone();
    legacy
        .as_object_mut()
        .unwrap()
        .remove("resource_state_events");
    legacy["metrics"]
        .as_object_mut()
        .unwrap()
        .remove("latest_closed_by_id");
    let report = checked(&mut import(&db, &repos, &legacy));
    assert!(String::from_utf8_lossy(&report).contains("2 inline diff versions imported"));
    let review = format!("{PROJECT}/merge_requests/3");
    let events = format!("{review}/resource_state_events");
    // The stock CE export includes the closer metric but lacks the event
    // and parent IDs. Keep the MR without claiming an event was verified.
    let mut stock = row.clone();
    for key in [
        "id",
        "issue_id",
        "merge_request_id",
        "source_merge_request_id",
    ] {
        stock["resource_state_events"][0]
            .as_object_mut()
            .unwrap()
            .remove(key);
    }
    let output = checked(&mut import(&db, &repos, &stock));
    assert!(String::from_utf8_lossy(&output).contains("1 merge request state events skipped"));
    let report = reconcile(&db, dir, &stock);
    assert_eq!(report["passed"], false);
    assert_eq!(
        report["relations"]["merge_request_state_events"]["outcomes"]["unsupported"]["incomplete_provenance"],
        1
    );
    let mut partial = stock.clone();
    partial["resource_state_events"][0]["id"] = json!(93);
    reject(&partial, "manual closure");
    let mut mixed = stock.clone();
    mixed["resource_state_events"]
        .as_array_mut()
        .unwrap()
        .push(row["resource_state_events"][0].clone());
    reject(&mixed, "single manual closure event");
    assert!(api.get(&review).get("closed_by").is_none());
    assert_eq!(api.get(&events), json!([]));
    checked(import(&db, &repos, &row).arg("--dry-run"));
    assert_eq!(api.get(&events), json!([]));
    checked(&mut import(&db, &repos, &row));
    reject(&legacy, "previously imported manual closure omitted");
    reject(&stock, "previously imported manual closure omitted");
    let mut changed = row.clone();
    changed["resource_state_events"][0]["created_at"] = json!(CLOSED);
    reject(&changed, "source manual closure or mapped actor changed");
    let report = reconcile(&db, dir, &changed);
    assert_eq!(report["passed"], false);
    assert_eq!(
        report["relations"]["merge_request_state_events"]["outcomes"]["changed"]["source_changed_since_import"],
        1
    );
    assert_eq!(git(&repo, &["show-ref"]), refs);
    // Receipts cannot authorize replay after refs change or while a writer
    // holds the repository lock. These failures must leave both versions intact.
    private_only("refs/heads/first-target", 84);
    private_only("refs/tags/first", 84);
    let writer = fs::File::open(&repo).unwrap();
    writer.try_lock().unwrap();
    reject(&row, "repository is busy");
    drop(writer);
    audit(&db, dir, &row, None);
    let complete = reconcile_versions(&db, dir, &row, Some(&inventory));
    assert_eq!(complete["passed"], true);
    assert_eq!(
        complete["relations"]["merge_request_diff_versions"]["outcomes"]["verified"]["matched"],
        2
    );
    let wrong = reconcile_versions(&db, dir, &row, Some(&["62:84", "61:87"]));
    assert_eq!(wrong["passed"], false);
    assert_eq!(
        wrong["problems"],
        json!([{"relation":"merge_request_diff_versions",
        "problem":"identities_differ","expected":2,"actual":2}])
    );
    audit(&db, dir, &omitted, Some("invalid_inline_diff_history"));
    omitted["inline_diff_ids"] = json!([87]);
    reject(&omitted, "imported inline diff version set changed");
    audit(&db, dir, &omitted, Some("diff_version_set_differs"));
    // Version data alone must not make an incomplete archive look reconciled.
    checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE gitlab_review_history SET patch=NULL",
    ]));
    reject(&row, "complete archived patch and commit list");
    audit(&db, dir, &row, Some("incomplete_archived_history"));
    checked(import(&db, &repos, &row).arg("--refresh-history"));
    audit(&db, dir, &row, None);

    let versions = format!("{review}/versions");
    let event = api.get(&events)[0].clone();
    let detail = format!("{events}/{}", event["id"]);
    let verify = |base: &str| {
        // The restored server listens on a new port. Require its own profile URLs.
        let mut event = event.clone();
        let actor = &mut event["user"];
        actor["avatar_url"] = json!(format!("{base}/api/v4/users/{}/avatar", actor["id"]));
        actor["web_url"] = json!(format!("{base}/owner"));
        for user in [&owner, &reviewer] {
            let client = Api::new(base, user);
            let mr = client.get(&review);
            assert_eq!(mr["state"], "closed");
            assert_eq!(mr["closed_at"], CLOSED);
            assert_eq!(mr["closed_by"]["username"], "owner");
            assert_eq!(mr["author"]["username"], "author");
            assert_eq!(client.get(&events), json!([event]));
            assert_eq!(client.get(&detail), event);
            assert_eq!(event["user"]["id"], mr["closed_by"]["id"]);
            assert_eq!(event["created_at"], EVENT_TIME);
            assert_eq!(event["state"], "closed");
            assert_eq!(event["resource_id"], mr["id"]);
            assert_eq!(event["source_commit"], Value::Null);
            assert_eq!(event["source_merge_request_id"], Value::Null);
            assert_eq!(mr["sha"], row["merge_request_diff"]["head_commit_sha"]);
            assert_eq!(client.get(&format!("{review}/commits"))[0]["id"], mr["sha"]);
            assert_eq!(
                client.get(&format!("{review}/diffs")),
                row["inline_diffs"][1]["files"]
            );
            let list = client.get(&versions);
            assert_eq!(list.as_array().unwrap().len(), 2);
            for (index, id) in [(0, 84), (1, 87)] {
                let expected = &row["inline_diffs"][index];
                assert_eq!(list[1 - index]["id"], id);
                let actual = client.get(&format!("{versions}/{id}"));
                assert_eq!(actual["merge_request_id"], mr["id"]);
                assert_eq!(actual["diffs"], expected["files"]);
                assert_eq!(actual["commits"][0]["id"], expected["head_commit_sha"]);
                assert_eq!(actual["commits"][0]["author_name"], "Writer");
                for key in [
                    "base_commit_sha",
                    "start_commit_sha",
                    "head_commit_sha",
                    "patch_id_sha",
                    "created_at",
                ] {
                    assert_eq!(actual[key], expected[key]);
                }
            }
        }
        let api = Api::new(base, &owner);
        api.expect(
            "GET",
            &format!("{PROJECT}/repository/branches/removed"),
            None,
            404,
        );
        api.expect("PUT", &review, Some(json!({"state_event":"reopen"})), 409);
        // The event feed hides private projects. Versions require a login.
        for (path, anonymous) in [
            (&events, 404),
            (&detail, 404),
            (&versions, 401),
            (&format!("{versions}/84"), 401),
            (&format!("{versions}/87"), 401),
        ] {
            assert_eq!(request(base, path, &[]).0, anonymous, "{path}");
            Api::new(base, &outsider).expect("GET", path, None, 404);
        }
    };
    verify(&base);
    drop(app);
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
    let copy = fresh.join("repos");
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(&copy),
    );
    let (_app, base) = serve(restored.forge(), &fresh);
    verify(&base);
    let replay = checked(&mut import(&restored, &copy, &row));
    assert!(String::from_utf8_lossy(&replay).contains("0 inline diff versions imported"));
    audit(&restored, dir, &row, None);
    assert_eq!(
        reconcile_versions(&restored, dir, &row, Some(&inventory))["passed"],
        true
    );
    verify(&base);
    Api::new(&base, &owner).expect(
        "DELETE",
        &format!("{PROJECT}/members/{reviewer_id}"),
        None,
        204,
    );
    Api::new(&base, &reviewer).expect("GET", &format!("{versions}/84"), None, 404);
    Api::new(&base, &reviewer).expect("GET", &detail, None, 404);
    checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        restored.dsn.as_str(),
        "-c",
        "INSERT INTO resource_events(review_id,kind,action,author,created_at)
         SELECT review_id,kind,action,author,created_at FROM resource_events WHERE kind='state'",
    ]));
    let conflict = import(&restored, &copy, &row).output().unwrap();
    assert!(!conflict.status.success());
    assert!(String::from_utf8_lossy(&conflict.stderr).contains("manual closure changed locally"));
    let report = reconcile(&restored, dir, &row);
    assert_eq!(report["passed"], false);
    assert_eq!(
        report["relations"]["merge_request_state_events"]["outcomes"]["changed"]["live_content_differs"],
        1
    );
    checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        restored.dsn.as_str(),
        "-c",
        "DELETE FROM resource_events WHERE kind='state' AND review_id IS NOT NULL",
    ]));
    let removed = import(&restored, &copy, &row).output().unwrap();
    assert!(!removed.status.success());
    assert!(String::from_utf8_lossy(&removed.stderr).contains("manual closure removed locally"));
    assert_eq!(Api::new(&base, &owner).get(&events), json!([]));
    let report = reconcile(&restored, dir, &row);
    assert_eq!(report["passed"], false);
    assert_eq!(
        report["relations"]["merge_request_state_events"]["outcomes"]["locally_deleted"]["imported_target_deleted"],
        1
    );
}
