use crate::{Api, GitAccount, Postgres, checked, serve};
use data_encoding::HEXLOWER;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::{Command, Output},
};

const TIME: &str = "2024-01-02T00:00:00Z";
const SECRET_TITLE: &str = "Private roadmap";

fn sql(db: &Postgres, statement: &str) -> String {
    let output = checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        statement,
    ]));
    String::from_utf8(output).unwrap().trim().to_owned()
}

/// Independent of the implementation: `LC_ALL=C sort | sha256sum`.
pub(super) fn expected(ids: &[&str]) -> Value {
    let mut ids = ids.to_vec();
    ids.sort_unstable();
    let lines: String = ids.iter().map(|id| format!("{id}\n")).collect();
    json!({
        "records": ids.len(),
        "identities_sha256": HEXLOWER.encode(&Sha256::digest(lines)),
    })
}

struct Export {
    db: Postgres,
    root: PathBuf,
    tree: PathBuf,
}

impl Export {
    fn create(root: &Path) -> Self {
        let db = Postgres::start(root);
        let (app, base) = serve(db.forge(), root);
        let alice = GitAccount::create(&db, root, &base, "alice");
        checked(db.forge().args(["create-user", "bob"]));
        let api = Api::new(&base, &alice);
        let project = api.post(
            "/api/v4/projects",
            json!({"name": "demo", "initialize_with_readme": true}),
        );
        let scope = format!("/api/v4/projects/{}", project["id"]);
        api.expect(
            "PUT",
            "/api/projects/alice/demo/members/bob",
            Some(json!({"role": "writer"})),
            204,
        );
        let head = api.get(&format!("{scope}/repository/branches/main"))["commit"]["id"].clone();
        let topic = json!({"branch": "topic", "ref": "main"});
        api.post(&format!("{scope}/repository/branches"), topic);
        drop(app);
        let export = Self {
            db,
            root: root.to_owned(),
            tree: root.join("tree"),
        };
        fs::create_dir(&export.tree).unwrap();
        fs::write(root.join("users.tsv"), "1\talice\n20\tbob\n").unwrap();
        export.write_source(&head);
        export
    }

    fn write(&self, name: &str, rows: &[Value]) {
        let text: String = rows.iter().map(|row| format!("{row}\n")).collect();
        fs::write(self.tree.join(format!("{name}.ndjson")), text).unwrap();
    }

    fn write_source(&self, head: &Value) {
        let label = |id: i64, title: &str| json!({"id": id, "project_id": 42, "title": title, "color": "#fedcba"});
        self.write("labels", &[label(7, "bug"), label(8, "feature")]);
        self.write(
            "milestones",
            &[json!({
                "id": 33, "iid": 3, "project_id": 42, "title": "Ship", "state": "active",
                "created_at": TIME, "updated_at": TIME,
            })],
        );
        let note = |id: i64, kind: &str, parent: i64, system: bool| {
            json!({
                "id": id, "project_id": 42, "noteable_type": kind, "noteable_id": parent,
                "system": system, "author_id": 20, "note": "A comment",
                "created_at": TIME, "updated_at": TIME,
            })
        };
        let event = |id: Value| {
            json!({
                "id": id, "issue_id": 40, "user_id": 1, "state": "closed", "created_at": TIME,
                "source_commit": null, "source_merge_request_id": null,
                "close_after_error_tracking_resolve": false,
                "close_auto_resolve_prometheus_alert": false,
            })
        };
        let labels = |kind: &str, parent: i64| json!([{"label_id": 7, "target_type": kind, "target_id": parent}]);
        self.write(
            "issues",
            &[json!({
                "id": 40, "iid": 4, "project_id": 42, "title": SECRET_TITLE, "state": "closed",
                "confidential": false, "author_id": 1, "closed_at": TIME, "closed_by_id": 1,
                "created_at": TIME, "updated_at": TIME, "milestone_id": 33,
                "label_links": labels("Issue", 40),
                "notes": [note(400, "Issue", 40, false), note(401, "Issue", 40, true)],
                "resource_state_events": [event(json!(500))],
            })],
        );
        self.write(
            "merge_requests",
            &[json!({
                "id": 87, "iid": 5, "target_project_id": 42, "source_project_id": 42,
                "title": "Proposal", "state": "opened", "draft": true, "author_id": 20,
                "source_branch": "topic", "source_branch_sha": head,
                "target_branch": "main", "target_branch_sha": head,
                "created_at": TIME, "updated_at": TIME, "label_links": labels("MergeRequest", 87),
                "notes": [note(870, "MergeRequest", 87, false)],
                "approvals": [
                    {"user_id": 1, "created_at": TIME},
                    {"user_id": 99, "created_at": TIME},
                ],
            })],
        );
        self.write(
            "releases",
            &[json!({
                "tag": "v1", "name": "First", "project_id": 42, "author_id": 1, "sha": head,
                "created_at": TIME, "updated_at": TIME, "released_at": TIME,
                "links": [{"name": "Guide", "url": "https://example.invalid/guide"}],
                "milestone_releases": [{"milestone_id": 33}],
            })],
        );
        let member = |id: i64, user: i64, level: i64| {
            json!({
                "id": id, "source_id": 42, "source_type": "Project", "user_id": user,
                "access_level": level,
            })
        };
        self.write("project_members", &[member(1, 1, 50), member(2, 20, 30)]);
        self.write("boards", &[json!({"id": 1})]);
    }

    /// What the reviewed source contains, including two explained losses.
    fn manifest(&self) -> Value {
        let mut notes = expected(&["400", "401"]);
        notes["accepted"] = json!([
            {"action": "unsupported", "reason": "system_note", "count": 1},
        ]);
        let mut approvals = expected(&["87:user:1", "87:user:99"]);
        approvals["accepted"] = json!([
            {"action": "unsupported", "reason": "unmapped_user", "count": 1},
        ]);
        json!({
            "format_version": 1,
            "projects": [{
                "source_project": 42,
                "relations": {
                    "labels": expected(&["7", "8"]),
                    "milestones": expected(&["33"]),
                    "issues": expected(&["40"]),
                    "issue_notes": notes,
                    "issue_state_events": expected(&["500"]),
                    "issue_links": expected(&["40:label:7", "40:milestone:33"]),
                    "merge_requests": expected(&["87"]),
                    "merge_request_notes": expected(&["870"]),
                    "merge_request_links": expected(&["87:label:7"]),
                    "merge_request_approvals": approvals,
                    "releases": expected(&["v1"]),
                    "release_links": expected(&["v1:asset:Guide", "v1:milestone:33"]),
                    "project_members": expected(&["1", "2"]),
                },
                "untracked": {"boards": 1},
            }],
        })
    }

    fn command(&self, name: &str) -> Command {
        let mut command = self.db.forge();
        command.args([name, "--owner", "alice", "--name", "demo"]);
        command.args(["--source-project", "42", "--source"]);
        command
    }

    fn import_command(&self, relation: &str) -> Command {
        let name = format!("import-{}", relation.replace('_', "-"));
        let mut command = self.command(&name);
        command.arg(self.tree.join(format!("{relation}.ndjson")));
        if !matches!(relation, "labels" | "milestones") {
            command.arg("--users").arg(self.root.join("users.tsv"));
        }
        if matches!(relation, "merge_requests" | "releases") {
            command.arg("--repos").arg(self.root.join("repos"));
        }
        command
    }

    fn import(&self, relation: &str) {
        checked(&mut self.import_command(relation));
    }

    fn audit(&self, manifest: Option<&Value>, extra: &[&str]) -> Output {
        let mut command = self.command("audit-project-export");
        command.arg(&self.tree);
        if let Some(manifest) = manifest {
            let path = self.root.join("manifest.json");
            fs::write(&path, manifest.to_string()).unwrap();
            command.arg("--manifest").arg(path);
            command.arg("--users").arg(self.root.join("users.tsv"));
        }
        command.args(extra).output().unwrap()
    }

    fn passes(&self) -> Vec<u8> {
        let output = self.audit(Some(&self.manifest()), &[]);
        let report = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(output.status.success(), "{stderr}{report}");
        output.stdout
    }

    /// Require a nonzero exit and return `relation/problem/action/reason` for every problem.
    fn problems(&self) -> Vec<String> {
        let output = self.audit(Some(&self.manifest()), &[]);
        assert!(!output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["reconciliation"]["passed"], json!(false));
        report["reconciliation"]["problems"]
            .as_array()
            .unwrap()
            .iter()
            .map(|problem| {
                ["relation", "problem", "action", "reason"]
                    .iter()
                    .filter_map(|key| problem[key].as_str())
                    .collect::<Vec<_>>()
                    .join("/")
            })
            .collect()
    }
}

const IMPORTS: [&str; 6] = [
    "labels",
    "milestones",
    "issues",
    "project_members",
    "releases",
    "merge_requests",
];

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_distinguishes_null_from_empty_review_descriptions() {
    let dir = tempfile::tempdir().unwrap();
    let export = Export::create(dir.path());
    let path = export.tree.join("merge_requests.ndjson");
    let mut request: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    request["description"] = Value::Null;
    export.write("merge_requests", std::slice::from_ref(&request));
    for relation in IMPORTS {
        export.import(relation);
    }
    export.import("merge_requests");
    assert_eq!(
        sql(&export.db, "SELECT description_is_null FROM reviews"),
        "t"
    );
    export.passes();

    // The text column and the row count stay unchanged in both cases.
    sql(&export.db, "UPDATE reviews SET description_is_null=false");
    assert_eq!(
        export.problems(),
        ["merge_requests/unexplained_outcome/changed/live_content_differs"]
    );
    export.import("merge_requests");
    assert_eq!(
        sql(&export.db, "SELECT description_is_null FROM reviews"),
        "f"
    );
    sql(&export.db, "UPDATE reviews SET description_is_null=true");
    export.passes();

    request["description"] = json!("");
    export.write("merge_requests", &[request]);
    assert_eq!(
        export.problems(),
        ["merge_requests/unexplained_outcome/changed/source_changed_since_import"]
    );
    for preview in [true, false] {
        let mut command = export.import_command("merge_requests");
        if preview {
            command.arg("--dry-run");
        }
        let output = command.output().unwrap();
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("changed since import"));
    }
    assert_eq!(
        sql(&export.db, "SELECT description_is_null FROM reviews"),
        "t"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_requires_an_explained_copy_of_the_source() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());

    // The default report keeps its format and succeeds although nothing was imported.
    let before = export.audit(None, &[]);
    assert!(before.status.success());
    let report: Value = serde_json::from_slice(&before.stdout).unwrap();
    let keys: Vec<_> = report.as_object().unwrap().keys().cloned().collect();
    assert_eq!(
        keys,
        [
            "format_version",
            "project_policies",
            "relations",
            "scope",
            "source_project",
            "target",
            "tracked_relations_absent_from_export",
        ]
    );
    assert_eq!(
        report["relations"]["labels"]["reasons"]["no_import_receipt"],
        json!(2)
    );

    // An import interrupted between two commands names what is still missing.
    for relation in &IMPORTS[..5] {
        export.import(relation);
    }
    let absent = "unexplained_outcome/absent/no_import_receipt";
    assert_eq!(
        export.problems(),
        [
            format!("merge_requests/{absent}"),
            format!("merge_request_notes/{absent}"),
            format!("merge_request_links/{absent}"),
            format!("merge_request_approvals/{absent}"),
        ]
    );
    // A declared version with no data cannot be recovered by retrying the import.
    let path = export.tree.join("merge_requests.ndjson");
    let original = fs::read_to_string(&path).unwrap();
    let mut incomplete: Value = serde_json::from_str(&original).unwrap();
    incomplete["latest_merge_request_diff_id"] = json!(84);
    incomplete["inline_diff_ids"] = json!([84]);
    incomplete["inline_diffs"] = json!([]);
    let check_history = |action: &str| {
        export.write("merge_requests", std::slice::from_ref(&incomplete));
        assert!(export.problems().contains(&format!(
            "merge_requests/unexplained_outcome/{action}/invalid_inline_diff_history"
        )));
        fs::write(&path, &original).unwrap();
    };
    let mut external: Value = serde_json::from_str(&original).unwrap();
    external["latest_merge_request_diff_id"] = json!(84);
    export.write("merge_requests", std::slice::from_ref(&external));
    assert!(
        export.problems().contains(
            &"merge_requests/unexplained_outcome/absent/missing_diff_manifest".to_owned()
        )
    );
    let manifest = export.root.join("diffs.ndjson");
    let sha = &external["source_branch_sha"];
    let item = json!({
        "source_project":42, "source_review":87, "version_id":84, "created_at":TIME,
        "base_commit_sha":sha, "start_commit_sha":sha, "head_commit_sha":sha,
        "blob":"diff.bin", "size":0, "sha256":HEXLOWER.encode(&Sha256::digest(b"")),
        "metadata":{"state":"collected","real_size":"0","files":[],"commits":[]}
    });
    fs::write(&manifest, format!("{item}\n")).unwrap();
    let check_external = |reason: &str| {
        let mut inventory = export.manifest();
        inventory["projects"][0]["relations"]["merge_request_diff_versions"] = expected(&["87:84"]);
        let result = export.audit(
            Some(&inventory),
            &["--external-diffs", manifest.to_str().unwrap()],
        );
        assert!(!result.status.success());
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        let versions = &report["reconciliation"]["relations"]["merge_request_diff_versions"];
        assert_eq!(
            versions["identities_sha256"],
            expected(&["87:84"])["identities_sha256"]
        );
        assert_eq!(versions["outcomes"]["absent"][reason], 1);
        assert_eq!(
            report["reconciliation"]["relations"]["merge_requests"]["outcomes"]["absent"][reason],
            1
        );
    };
    check_external("missing_or_invalid_external_diff_blob");
    fs::write(export.root.join("diff.bin"), b"").unwrap();
    check_external("no_import_receipt");
    external["latest_merge_request_diff_id"] = json!(85);
    export.write("merge_requests", &[external]);
    check_external("diff_version_set_differs");
    check_history("absent");
    export.import(IMPORTS[5]);
    check_history("changed");
    let first = export.passes();
    for relation in IMPORTS {
        export.import(relation);
    }
    assert_eq!(export.passes(), first, "a replay changed the report");
    let shared = String::from_utf8(first).unwrap();
    assert!(!shared.contains(SECRET_TITLE) && !shared.contains("bob"));

    let details = export.root.join("details.ndjson");
    let private = ["--details", details.to_str().unwrap()];
    let audit = export.audit(Some(&export.manifest()), &private);
    assert!(audit.status.success());
    let mode = fs::metadata(&details).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    let issue_id = sql(&export.db, "SELECT id FROM issues WHERE iid=4");
    let text = fs::read_to_string(&details).unwrap();
    let issue = text
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .find(|row| row["object"] == "issues")
        .unwrap();
    assert_eq!(issue["source_id"], json!("40"));
    assert_eq!(issue["target"], json!({"id": issue_id, "iid": 4}));
    assert_eq!(issue["action"], json!("verified"));
    assert_eq!(issue["source_sha256"].as_str().unwrap().len(), 64);
    let audit = export.audit(Some(&export.manifest()), &private);
    assert!(!audit.status.success(), "private details were overwritten");

    // Keep the MR and its IID intact. Only the author's mapping is missing.
    let file = export.tree.join("merge_requests.ndjson");
    let mut review: Value = serde_json::from_slice(&fs::read(file).unwrap()).unwrap();
    let unknown = 9_876_543_210_123_i64;
    review["author_id"] = json!(unknown);
    export.write("merge_requests", &[review]);
    let details = export.root.join("unmapped.ndjson");
    let audit = export.audit(
        Some(&export.manifest()),
        &["--details", details.to_str().unwrap()],
    );
    assert!(!audit.status.success());
    let shared = String::from_utf8(audit.stdout).unwrap();
    assert!(!shared.contains("Proposal") && !shared.contains(&unknown.to_string()));
    let report: Value = serde_json::from_str(&shared).unwrap();
    let check = &report["reconciliation"];
    assert_eq!(check["passed"], false);
    assert_eq!(check["relations"]["merge_requests"]["source"], "unreadable");
    assert_eq!(check["relations"]["merge_requests"]["records"], 0);
    assert_eq!(check["relations"]["merge_requests"]["outcomes"], json!({}));
    let reasons: Vec<_> = check["problems"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|p| p["problem"] == "source_unreadable" && p.get("reason").is_some())
        .collect();
    assert_eq!(reasons.len(), 1);
    assert_eq!(reasons[0]["relation"], "merge_requests");
    assert_eq!(reasons[0]["reason"], "unmapped_user");
    let stderr = String::from_utf8_lossy(&audit.stderr);
    assert!(!stderr.contains("Proposal") && !stderr.contains(&unknown.to_string()));
    assert_eq!(
        fs::metadata(&details).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let private = fs::read_to_string(details).unwrap();
    assert!(private.contains(&format!(
        "no local username mapped for source user {unknown}"
    )));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_rejects_wrong_targets_and_damaged_sources() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    for relation in IMPORTS {
        export.import(relation);
    }
    export.passes();
    let members = export.tree.join("project_members.ndjson");
    let undated = fs::read_to_string(&members).unwrap();
    let mut rows: Vec<Value> = undated
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    rows[1]["created_at"] = json!(TIME);
    export.write("project_members", &rows);
    let date_reason = |reason: &str| {
        let output = export.audit(None, &[]);
        assert!(output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["relations"]["project_members"]["reasons"][reason], 1);
    };
    date_reason("source_creation_time_differs");
    assert_eq!(
        export.problems(),
        ["project_members/unexplained_outcome/changed/source_changed_since_import"]
    );
    sql(
        &export.db,
        &format!(
            "UPDATE gitlab_member_imports SET source_created_at='{TIME}' WHERE username='bob'"
        ),
    );
    date_reason("target_creation_time_differs");
    assert_eq!(
        export.problems(),
        ["project_members/unexplained_outcome/changed/live_content_differs"]
    );
    sql(
        &export.db,
        "UPDATE gitlab_member_imports SET source_created_at=NULL WHERE username='bob'",
    );
    fs::write(&members, undated).unwrap();
    export.passes();

    let labels = export.tree.join("labels.ndjson");
    let original = fs::read_to_string(&labels).unwrap();

    fs::remove_file(&labels).unwrap();
    assert_eq!(export.problems(), ["labels/source_absent"]);
    fs::write(&labels, "").unwrap();
    let unexpected = "labels/unexplained_outcome/changed/unexpected_import_receipt";
    assert_eq!(export.problems(), [unexpected]);
    let first = original.lines().next().unwrap();
    fs::write(&labels, format!("{first}\n{first}\n")).unwrap();
    assert_eq!(export.problems(), ["labels/source_unreadable"]);
    // The same number of records, one of them replaced.
    fs::write(&labels, original.replace(r#""id":8"#, r#""id":9"#)).unwrap();
    assert_eq!(
        export.problems(),
        [
            "labels/record_count_differs",
            unexpected,
            "labels/unexplained_outcome/absent/no_import_receipt",
        ]
    );
    fs::write(&labels, original.replace("feature", "renamed upstream")).unwrap();
    assert_eq!(
        export.problems(),
        ["labels/unexplained_outcome/changed/source_changed_since_import"]
    );
    fs::write(&labels, &original).unwrap();

    export.write(
        "project_feature",
        &[json!({"project_id": 42, "package_registry_access_level": 77})],
    );
    assert_eq!(export.problems(), ["project_policies/source_unreadable"]);
    fs::remove_file(export.tree.join("project_feature.ndjson")).unwrap();
    export.write("boards", &[json!({"id": 1}), json!({"id": 2})]);
    assert_eq!(export.problems(), ["boards/untracked_records_differ"]);
    export.write("boards", &[json!({"id": 1})]);
    export.passes();

    // Receipts keep the count while pointing at each other's labels.
    let swap = "UPDATE gitlab_label_imports a SET label_id=b.label_id FROM gitlab_label_imports b
                WHERE a.source_label+b.source_label=15 AND a.source_label<>b.source_label";
    sql(&export.db, swap);
    assert_eq!(
        export.problems(),
        [
            "labels/unexplained_outcome/changed/live_content_differs",
            "issues/unexplained_outcome/changed/live_content_differs",
            "issue_links/unexplained_outcome/locally_deleted/imported_target_deleted",
            "merge_requests/unexplained_outcome/changed/live_content_differs",
            "merge_request_links/unexplained_outcome/locally_deleted/imported_target_deleted",
        ]
    );
    sql(&export.db, swap);
    export.passes();

    sql(
        &export.db,
        "UPDATE issue_notes SET body='edited' WHERE body='A comment'",
    );
    assert_eq!(
        export.problems(),
        ["issue_notes/unexplained_outcome/changed/live_content_differs"]
    );
    sql(
        &export.db,
        "UPDATE issue_notes SET body='A comment' WHERE body='edited'",
    );
    for role in ["maintainer", "guest", "planner"] {
        sql(
            &export.db,
            &format!("UPDATE members SET role='{role}' WHERE username='bob'"),
        );
        let output = export.audit(None, &[]);
        assert!(output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        let reasons = &report["relations"]["project_members"]["reasons"];
        assert_eq!(reasons["target_access_differs"], 1, "{role}");
        assert!(reasons.get("imported_target_deleted").is_none());
        assert_eq!(
            export.problems(),
            ["project_members/unexplained_outcome/changed/live_content_differs"],
            "{role}"
        );
    }
    sql(
        &export.db,
        "UPDATE members SET role='writer' WHERE username='bob'",
    );
    sql(&export.db, "DELETE FROM release_links");
    assert_eq!(
        export.problems(),
        ["release_links/unexplained_outcome/locally_deleted/imported_target_deleted"]
    );
    sql(&export.db, "DELETE FROM project_releases");
    let deleted = "unexplained_outcome/locally_deleted/imported_target_deleted";
    assert_eq!(
        export.problems(),
        [
            format!("releases/{deleted}"),
            format!("release_links/{deleted}")
        ]
    );
    // Start the label check from a complete copy again.
    sql(&export.db, "DELETE FROM gitlab_release_imports");
    export.import("releases");
    export.passes();
    sql(&export.db, "DELETE FROM project_labels WHERE name='bug'");
    let deleted = "unexplained_outcome/locally_deleted/imported_target_deleted";
    assert_eq!(
        export.problems(),
        [
            format!("labels/{deleted}"),
            format!("issue_links/{deleted}"),
            format!("merge_request_links/{deleted}"),
        ]
    );
    sql(&export.db, "DELETE FROM members WHERE username='bob'");
    let output = export.audit(None, &[]);
    assert!(output.status.success());
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let reasons = &report["relations"]["project_members"]["reasons"];
    assert_eq!(reasons["imported_target_deleted"], 1);
    assert!(reasons.get("target_access_differs").is_none());
    assert!(
        export
            .problems()
            .contains(&format!("project_members/{deleted}"))
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_notices_every_edited_or_added_detail() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    let requests = export.tree.join("merge_requests.ndjson");
    let mut request: Value = serde_json::from_str(&fs::read_to_string(&requests).unwrap()).unwrap();
    request["notes"][0]["discussion_id"] = json!("a".repeat(40));
    export.write("merge_requests", &[request]);
    for relation in IMPORTS {
        export.import(relation);
    }
    export.passes();
    let add_label = |record: &str, label: &str| {
        let source = if record == "issue" {
            "public.forge_issues"
        } else {
            "reviews"
        };
        format!(
            "INSERT INTO {record}_labels(project_id,{record}_iid,label_id)
             SELECT r.project_id,r.iid,l.id FROM {source} r
             JOIN project_labels l ON l.project_id=r.project_id AND l.name='{label}'"
        )
    };
    let remove_label = |record: &str, label: &str| {
        format!(
            "DELETE FROM {record}_labels WHERE label_id=
             (SELECT id FROM project_labels WHERE name='{label}')"
        )
    };
    let edit = |table: &str, column: &str, edited: &str, imported: &str| {
        let update = |value: &str| format!("UPDATE {table} SET {column}={value}");
        (update(edited), update(imported))
    };
    let labels =
        |record: &str, label: &str| (add_label(record, label), remove_label(record, label));
    // This label has no import receipt.
    sql(
        &export.db,
        "INSERT INTO project_labels(project_id,name,color)
         SELECT id,'local','#123456' FROM public.forge_projects",
    );
    let cases = [
        (
            "merge_request_notes",
            edit(
                "review_comments",
                "imported_discussion_id",
                "repeat('b',40)",
                "repeat('a',40)",
            ),
        ),
        (
            "issue_notes",
            edit("issue_notes", "internal", "true", "false"),
        ),
        (
            "merge_requests",
            edit("reviews", "title", "'Proposal'", "'Draft: Proposal'"),
        ),
        (
            "merge_requests",
            edit("reviews", "squash", "NOT squash", "NOT squash"),
        ),
        (
            "merge_requests",
            edit(
                "reviews",
                "milestone_id",
                "(SELECT id FROM project_milestones)",
                "NULL",
            ),
        ),
        (
            "release_links",
            edit(
                "release_links",
                "url",
                "'https://example.invalid/other'",
                "'https://example.invalid/guide'",
            ),
        ),
        (
            "release_links",
            edit("release_links", "link_type", "'package'", "'other'"),
        ),
        (
            "release_links",
            edit("release_links", "filepath", "'/guide'", "NULL"),
        ),
        (
            "releases",
            (
                "INSERT INTO release_links(release_id,name,url,link_type)
                 SELECT id,'Extra','https://example.invalid/extra','other' FROM project_releases"
                    .to_owned(),
                "DELETE FROM release_links WHERE name='Extra'".to_owned(),
            ),
        ),
        (
            "issues",
            edit("issues", "start_date", "'2027-01-10'", "NULL"),
        ),
        ("issues", edit("issues", "closed_by", "'bob'", "'alice'")),
        ("issues", edit("issues", "closed_by", "NULL", "'alice'")),
        (
            "issues",
            edit(
                "issues",
                "closed_at",
                "closed_at+interval '1 day'",
                "closed_at-interval '1 day'",
            ),
        ),
        (
            "merge_requests",
            edit(
                "reviews",
                "remove_source_branch",
                "NOT remove_source_branch",
                "NOT remove_source_branch",
            ),
        ),
        ("issues", labels("issue", "feature")),
        ("issues", labels("issue", "local")),
        ("merge_requests", labels("review", "feature")),
    ];
    for (relation, (change, undo)) in cases {
        sql(&export.db, &change);
        assert_eq!(
            export.problems(),
            [format!(
                "{relation}/unexplained_outcome/changed/live_content_differs"
            )],
            "{change}"
        );
        sql(&export.db, &undo);
        export.passes();
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_notices_records_imported_with_another_user_mapping() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    checked(export.db.forge().args(["create-user", "carol"]));
    let requests = export.tree.join("merge_requests.ndjson");
    let mut request: Value = serde_json::from_str(&fs::read_to_string(&requests).unwrap()).unwrap();
    request["state"] = json!("closed");
    // The topic still points at main, so its complete archived patch is empty.
    request["merge_request_diff"] = json!({
        "base_commit_sha":request["target_branch_sha"],
        "start_commit_sha":request["target_branch_sha"],
        "head_commit_sha":request["source_branch_sha"],
    });
    export.write("merge_requests", &[request]);
    let members = export.tree.join("project_members.ndjson");
    let mut text = fs::read_to_string(&members).unwrap();
    let unmapped = json!({
        "id": 3, "source_id": 42, "source_type": "Project", "user_id": 99, "access_level": 40,
    });
    text.push_str(&format!("{unmapped}\n"));
    fs::write(&members, text).unwrap();
    let mut manifest = export.manifest();
    let mut expected = expected(&["1", "2", "3"]);
    expected["accepted"] =
        json!([{"action": "unsupported", "reason": "unmapped_user", "count": 1}]);
    manifest["projects"][0]["relations"]["project_members"] = expected;
    for relation in IMPORTS {
        export.import(relation);
    }
    let audit = || export.audit(Some(&manifest), &[]);
    let output = audit();
    let report = String::from_utf8_lossy(&output.stdout);
    assert!(output.status.success(), "{report}");

    let users = export.root.join("users.tsv");
    let original = fs::read_to_string(&users).unwrap();
    // User 99 is still unmapped and has never been imported.
    export.import("merge_requests");
    let replay = |relation: &str| {
        fs::write(&users, format!("{original}99\tcarol\n")).unwrap();
        export.import(relation);
        fs::write(&users, &original).unwrap();
        let output = audit();
        assert!(!output.status.success(), "{relation}");
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        report["reconciliation"].clone()
    };
    for (relation, table, object, records) in [
        (
            "merge_requests",
            "gitlab_review_approvals",
            "merge_request_approvals",
            2,
        ),
        (
            "project_members",
            "gitlab_member_imports",
            "project_members",
            3,
        ),
    ] {
        let report = replay(relation);
        let outcomes = &report["relations"][object];
        assert_eq!(outcomes["records"], json!(records));
        assert_eq!(
            outcomes["outcomes"]["changed"],
            json!({"unexpected_import_receipt": 1})
        );
        assert!(outcomes["outcomes"]["unsupported"].is_null());
        let problems = report["problems"].as_array().unwrap();
        assert!(
            problems
                .iter()
                .all(|problem| problem["relation"] == json!(object))
        );
        if relation == "merge_requests" {
            let reject = || {
                for preview in [true, false] {
                    let mut command = export.import_command(relation);
                    if preview {
                        command.arg("--dry-run");
                    }
                    let result = command.output().unwrap();
                    assert!(!result.status.success());
                    let error = String::from_utf8_lossy(&result.stderr);
                    assert!(
                        error.contains("missing user mapping for a previously imported approval")
                    );
                    assert!(!error.contains("carol"));
                }
            };
            reject();
            let saved = fs::read(&requests).unwrap();
            let mut changed: Value = serde_json::from_slice(&saved).unwrap();
            // An export without approval history makes no claim about past votes.
            let mut partial = changed.clone();
            partial.as_object_mut().unwrap().remove("approvals");
            export.write("merge_requests", &[partial]);
            export.import(relation);

            // A missing mapping must not hide a changed vote on replay.
            changed["approvals"][1]["created_at"] = json!("2024-01-02T00:00:01Z");
            export.write("merge_requests", &[changed]);
            reject();
            fs::write(&requests, saved).unwrap();
            assert_eq!(
                sql(
                    &export.db,
                    "SELECT count(*) FROM gitlab_review_approvals
                     WHERE source_user=99 AND username='carol' AND approved_at='2024-01-02T00:00:00Z'"
                ),
                "1"
            );
            // Retrying the original export with its original mapping still works.
            replay(relation);
        }
        sql(
            &export.db,
            &format!("DELETE FROM {table} WHERE source_user=99"),
        );
        assert!(audit().status.success(), "{relation}");
    }
    // A missing archive is a different failure from a changed identity mapping.
    sql(&export.db, "UPDATE gitlab_review_history SET patch=NULL");
    let missing = audit();
    assert!(!missing.status.success());
    let report: Value = serde_json::from_slice(&missing.stdout).unwrap();
    assert_eq!(
        report["reconciliation"]["relations"]["merge_requests"]["outcomes"]["changed"]["incomplete_archived_history"],
        1
    );
}

/// Records of every type from a second export, which the reviewed source does not mention.
#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_notices_records_from_a_separate_import() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    for relation in IMPORTS {
        export.import(relation);
    }
    export.passes();
    let read = |relation: &str| {
        let path = export.tree.join(format!("{relation}.ndjson"));
        let text = fs::read_to_string(&path).unwrap();
        let first = text.lines().next().unwrap().to_owned();
        (path, text, serde_json::from_str::<Value>(&first).unwrap())
    };
    let added = |relation: &str, change: &dyn Fn(&mut Value)| {
        let (path, original, mut record) = read(relation);
        change(&mut record);
        export.write(relation, &[record]);
        export.import(relation);
        fs::write(path, original).unwrap();
    };
    let expect = |relation: &str, objects: &[&str]| {
        let found = export.problems();
        for object in objects {
            let problem = format!("{object}/unexplained_outcome/changed/unexpected_import_receipt");
            assert!(found.contains(&problem), "{relation}: {found:?}");
        }
        let known = |problem: &String| {
            objects
                .iter()
                .any(|object| problem.split('/').next() == Some(*object))
        };
        assert!(found.iter().all(known), "{relation}: {found:?}");
    };

    added("labels", &|label| {
        label["id"] = json!(70);
        label["title"] = json!("extra");
    });
    expect("labels", &["labels"]);
    sql(&export.db, "DELETE FROM project_labels WHERE name='extra'");
    // The receipt of a record that is gone does not matter.
    export.passes();

    added("milestones", &|milestone| {
        milestone["id"] = json!(330);
        milestone["iid"] = json!(30);
        milestone["title"] = json!("Extra");
    });
    expect("milestones", &["milestones"]);
    sql(&export.db, "DELETE FROM project_milestones WHERE iid=30");
    export.passes();

    added("issues", &|issue| {
        issue["id"] = json!(41);
        issue["iid"] = json!(41);
        issue["label_links"] = json!([]);
        issue["milestone_id"] = Value::Null;
        for (note, id) in [(0, 410), (1, 411)] {
            issue["notes"][note]["id"] = json!(id);
            issue["notes"][note]["noteable_id"] = json!(41);
        }
        issue["resource_state_events"][0]["id"] = json!(501);
        issue["resource_state_events"][0]["issue_id"] = json!(41);
    });
    expect("issues", &["issues", "issue_notes", "issue_state_events"]);
    sql(&export.db, "DELETE FROM issues WHERE iid=41");
    export.passes();

    added("merge_requests", &|request| {
        request["id"] = json!(88);
        request["iid"] = json!(6);
        request["state"] = json!("closed");
        request["label_links"] = json!([]);
        request["notes"][0]["id"] = json!(880);
        request["notes"][0]["noteable_id"] = json!(88);
    });
    expect(
        "merge_requests",
        &[
            "merge_requests",
            "merge_request_notes",
            "merge_request_approvals",
        ],
    );
    sql(&export.db, "DELETE FROM reviews WHERE iid=6");
    export.passes();

    added("releases", &|release| {
        release["tag"] = json!("v2");
        release["links"] = json!([]);
        release["milestone_releases"] = json!([]);
    });
    expect("releases", &["releases"]);
    sql(
        &export.db,
        "DELETE FROM project_releases WHERE tag_name='v2'",
    );
    export.passes();

    // The same source ID in another project is another record.
    let (_, _, mut label) = read("labels");
    label["project_id"] = json!(99);
    label["title"] = json!("foreign");
    let foreign = export.root.join("foreign.ndjson");
    fs::write(&foreign, format!("{label}\n")).unwrap();
    let mut import = export.db.forge();
    import.args(["import-labels", "--owner", "alice", "--name", "demo"]);
    import
        .args(["--source-project", "99", "--source"])
        .arg(&foreign);
    checked(&mut import);
    expect("foreign", &["labels"]);
    sql(
        &export.db,
        "DELETE FROM project_labels WHERE name='foreign'",
    );
    export.passes();

    // An absent file does not hide the records that an import left behind.
    let (path, _, _) = read("labels");
    fs::remove_file(path).unwrap();
    let mut manifest = export.manifest();
    let relations = manifest["projects"][0]["relations"]
        .as_object_mut()
        .unwrap();
    relations.remove("labels");
    let output = export.audit(Some(&manifest), &[]);
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(!output.status.success());
    assert_eq!(
        report["reconciliation"]["relations"]["labels"]["outcomes"],
        json!({"changed": {"unexpected_import_receipt": 2}})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_checks_members_and_votes_even_without_source_files() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    let files = ["project_members", "merge_requests"];
    for relation in IMPORTS {
        if !files.contains(&relation) {
            export.import(relation);
        }
    }
    let mut manifest = export.manifest();
    for relation in [
        "project_members",
        "merge_requests",
        "merge_request_links",
        "merge_request_notes",
        "merge_request_approvals",
    ] {
        manifest["projects"][0]["relations"][relation] = expected(&[]);
    }
    let paths = files.map(|name| export.tree.join(format!("{name}.ndjson")));
    let original = paths.each_ref().map(|path| fs::read(path).unwrap());
    let audit = || export.audit(Some(&manifest), &[]);
    for path in &paths {
        fs::remove_file(path).unwrap();
    }
    assert!(audit().status.success());
    for ((name, path), rows) in files.into_iter().zip(&paths).zip(original) {
        fs::write(path, rows).unwrap();
        export.import(name);
        fs::remove_file(path).unwrap();
    }

    for absent in [true, false] {
        if !absent {
            for path in &paths {
                fs::write(path, b"").unwrap();
            }
        }
        let output = audit();
        assert!(!output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        for object in ["project_members", "merge_request_approvals"] {
            let relation = &report["reconciliation"]["relations"][object];
            if absent {
                assert_eq!(relation["source"], "absent");
            }
            assert_eq!(
                relation["outcomes"]["changed"],
                json!({"unexpected_import_receipt": 1}),
                "{object}"
            );
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_checks_the_source_project_of_a_fork_merge_request() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    let token = checked(export.db.forge().args(["rotate-token", "alice"]));
    let token = String::from_utf8(token).unwrap();
    let (app, base) = serve(export.db.forge(), root.path());
    let alice = GitAccount::with_token(root.path(), &base, "alice", token.trim());
    let api = Api::new(&base, &alice);
    // Both forks have the exported branch.
    for path in ["fork", "other"] {
        api.post("/api/v4/projects/alice%2Fdemo/fork", json!({"path": path}));
    }
    drop(app);
    let requests = export.tree.join("merge_requests.ndjson");
    let text = fs::read_to_string(&requests).unwrap();
    let mut request: Value = serde_json::from_str(&text).unwrap();
    request["source_project_id"] = json!(72);
    request["author_id"] = json!(1);
    let projects = export.root.join("projects.tsv");
    fs::write(&projects, "42\talice/demo\n72\talice/fork\n").unwrap();
    let projects = projects.to_str().unwrap();
    for relation in &IMPORTS[..5] {
        export.import(relation);
    }
    let import = || {
        let mut command = export.command("import-merge-requests");
        command
            .arg(&requests)
            .arg("--users")
            .arg(export.root.join("users.tsv"))
            .arg("--repos")
            .arg(export.root.join("repos"))
            .args(["--actor", "alice", "--projects", projects]);
        command
    };
    let audit = || export.audit(Some(&export.manifest()), &["--projects", projects]);
    // Missing branch data must not hide a project or history restriction.
    for (source, reason) in [
        (Value::Null, "deleted_source_project"),
        (json!(73), "unmapped_source_project"),
        (json!(72), "unsupported inline diff history for a fork"),
    ] {
        let mut row = request.clone();
        row["source_project_id"] = source;
        row["source_branch_sha"] = Value::Null;
        export.write("merge_requests", &[row]);
        let result = import()
            .args(["--inline-diffs", "--dry-run"])
            .output()
            .unwrap();
        assert!(!result.status.success());
        let error = String::from_utf8_lossy(&result.stderr);
        assert!(error.contains(reason));
        assert!(!error.contains("Proposal"));
    }
    let check_history = |action: &str| {
        let mut row = request.clone();
        row["inline_diff_ids"] = json!([84, 87]);
        export.write("merge_requests", &[row]);
        let result = import().output().unwrap();
        assert!(!result.status.success());
        assert!(
            String::from_utf8_lossy(&result.stderr)
                .contains("unsupported inline diff history for a fork")
        );
        let result = audit();
        assert!(!result.status.success());
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        let reviews = &report["reconciliation"]["relations"]["merge_requests"];
        assert_eq!(reviews["records"], 1);
        assert_eq!(
            reviews["outcomes"][action]["unsupported_fork_inline_history"],
            1
        );
        export.write("merge_requests", std::slice::from_ref(&request));
    };
    check_history("unsupported");
    // A verified manual close must not obscure the fork history blocker.
    let mut closed = request.clone();
    closed["state"] = json!("closed");
    closed["metrics"] = json!({"latest_closed_by_id":1,"latest_closed_at":TIME});
    closed["resource_state_events"] = json!([{
        "id":93,"merge_request_id":87,"issue_id":null,"user_id":1,"created_at":TIME,"state":"closed",
        "source_commit":null,"source_merge_request_id":null,
        "close_after_error_tracking_resolve":false,"close_auto_resolve_prometheus_alert":false
    }]);
    closed["latest_merge_request_diff_id"] = json!(87);
    closed["inline_diff_ids"] = json!([84, 87]);
    let mut manifest = export.manifest();
    manifest["projects"][0]["relations"]["merge_request_state_events"] = expected(&["93"]);
    let inspect = |record: &Value| {
        export.write("merge_requests", std::slice::from_ref(record));
        let result = export.audit(Some(&manifest), &["--projects", projects]);
        assert!(!result.status.success());
        let report: Value = serde_json::from_slice(&result.stdout).unwrap();
        report["reconciliation"]["relations"].clone()
    };
    let mut invalid = closed.clone();
    invalid["resource_state_events"][0]["merge_request_id"] = json!(88);
    assert_eq!(
        inspect(&invalid)["merge_request_state_events"]["source"],
        "unreadable"
    );
    let mut unmapped = closed.clone();
    unmapped["metrics"]["latest_closed_by_id"] = json!(77);
    unmapped["resource_state_events"][0]["user_id"] = json!(77);
    assert_eq!(
        inspect(&unmapped)["merge_request_state_events"]["source"],
        "unreadable"
    );
    let relations = inspect(&closed);
    for kind in ["merge_requests", "merge_request_state_events"] {
        let relation = &relations[kind];
        assert_eq!(relation["source"], "present");
        assert_eq!(relation["records"], 1);
        assert_eq!(
            relation["outcomes"]["unsupported"]["unsupported_fork_inline_history"],
            1
        );
    }
    let refused = import().output().unwrap();
    assert!(!refused.status.success());
    assert!(
        String::from_utf8_lossy(&refused.stderr)
            .contains("unsupported inline diff history for a fork")
    );
    export.write("merge_requests", std::slice::from_ref(&request));
    checked(&mut import());
    check_history("changed");

    let changed = || {
        let output = audit();
        assert!(!output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        let problems = report["reconciliation"]["problems"].as_array().unwrap();
        assert_eq!(problems.len(), 1, "{problems:?}");
        assert_eq!(problems[0]["relation"], json!("merge_requests"));
        assert_eq!(problems[0]["action"], json!("changed"));
    };
    assert!(audit().status.success());
    let project =
        |name: &str| format!("(SELECT id FROM public.forge_projects WHERE name='{name}')");
    let source = |name: &str| {
        let project = project(name);
        sql(
            &export.db,
            &format!("UPDATE review_sources SET source_project_id={project}"),
        );
    };
    source("other");
    changed();
    source("fork");
    assert!(audit().status.success());
    sql(&export.db, "DELETE FROM review_sources");
    changed();
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_keeps_the_id_of_a_membership_outside_the_project() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    for relation in IMPORTS {
        export.import(relation);
    }
    let members = export.tree.join("project_members.ndjson");
    let inherited = json!({
        "id": 99, "source_id": 7, "source_type": "Namespace", "user_id": 20, "access_level": 30,
    });
    let text = fs::read_to_string(&members).unwrap();
    fs::write(&members, format!("{text}{inherited}\n")).unwrap();
    let mut manifest = export.manifest();
    let mut relation = expected(&["1", "2", "99"]);
    relation["accepted"] =
        json!([{"action": "skipped", "reason": "outside_source_project", "count": 1}]);
    manifest["projects"][0]["relations"]["project_members"] = relation;
    let output = export.audit(Some(&manifest), &[]);
    let report = String::from_utf8_lossy(&output.stdout);
    assert!(output.status.success(), "{report}");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn strict_audit_rejects_manifests_nobody_can_check() {
    let root = tempfile::tempdir().unwrap();
    let export = Export::create(root.path());
    let rejects = |manifest: &Value, reason: &str| {
        let output = export.audit(Some(manifest), &[]);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!output.status.success() && output.stdout.is_empty());
        assert!(stderr.contains(reason), "expected {reason:?} in {stderr}");
    };
    let mut manifest = export.manifest();
    manifest["projects"][0]["relations"]["epics"] = expected(&[]);
    rejects(&manifest, "unknown variant `epics`");
    let mut manifest = export.manifest();
    manifest["projects"][0]["source_project"] = json!(43);
    rejects(&manifest, "does not list project 42");
    let mut manifest = export.manifest();
    manifest["format_version"] = json!(2);
    rejects(&manifest, "unsupported source manifest version 2");
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn ce_review_inventory_uses_target_projects_and_regular_versions() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let export = |project: &str, change: &str| {
        let setup = "
            CREATE TEMP TABLE projects(id bigint PRIMARY KEY);
            CREATE TEMP TABLE merge_requests(id bigint PRIMARY KEY, source_project_id bigint, target_project_id bigint);
            CREATE TEMP TABLE merge_request_diffs(id bigint PRIMARY KEY, merge_request_id bigint,
                project_id bigint, diff_type smallint, stored_externally boolean);
            INSERT INTO projects VALUES (8), (9), (10);
            INSERT INTO merge_requests VALUES (2,8,8),(11,9,8),(12,9,9);
            INSERT INTO merge_request_diffs VALUES
                (9,2,8,1,false),(101,2,8,1,true),(87,11,8,1,false),
                (102,11,8,2,false),(103,12,9,1,true);";
        Command::new("psql")
            .args(["-XAtqw", "-d", db.dsn.as_str(), "-v"])
            .arg(format!("project_id={project}"))
            .args([
                "-c",
                setup,
                "-c",
                change,
                "-f",
                "scripts/export-review-versions.sql",
            ])
            .output()
            .unwrap()
    };
    for (project, ids) in [
        ("8", &["2:9", "2:101", "11:87"][..]),
        ("9", &["12:103"][..]),
        ("10", &[][..]),
    ] {
        let result = export(project, "SET default_transaction_read_only=on");
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let inventory: Value = serde_json::from_slice(&result.stdout).unwrap();
        assert_eq!(inventory, expected(ids));
    }
    for (project, change) in [
        ("404", "SET default_transaction_read_only=on"),
        (
            "8",
            "UPDATE merge_request_diffs SET diff_type=NULL WHERE id=9",
        ),
        ("8", "UPDATE merge_request_diffs SET diff_type=3 WHERE id=9"),
        (
            "8",
            "UPDATE merge_request_diffs SET project_id=9 WHERE id=9",
        ),
        (
            "8",
            "UPDATE merge_request_diffs SET merge_request_id=999 WHERE id=9",
        ),
    ] {
        let result = export(project, change);
        assert!(!result.status.success());
        assert!(result.stdout.is_empty());
    }
}
