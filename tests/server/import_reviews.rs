use crate::{Api, GitAccount, Postgres, checked, serve, wait_for};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::Duration,
};

/// Stops the blocked importer and releases its advisory lock so the waiting
/// push can finish, even when a check panics before the normal cleanup runs.
struct ImporterGuard<'a> {
    child: &'a mut std::process::Child,
    lock_in: &'a mut std::process::ChildStdin,
    released: bool,
}

impl ImporterGuard<'_> {
    fn release(&mut self) {
        self.stop();
        self.released = true;
    }
    fn stop(&mut self) {
        if matches!(self.child.try_wait(), Ok(None)) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
        // Releasing the session-level advisory lock lets the killed importer's
        // backend finish its blocked insert, notice the dead client and abort,
        // releasing the open transaction the waiting push is blocked on.
        let _ = self
            .lock_in
            .write_all(b"SELECT pg_advisory_unlock(7251309);\n");
        let _ = self.lock_in.flush();
    }
}

impl Drop for ImporterGuard<'_> {
    fn drop(&mut self) {
        if !self.released {
            self.stop();
        }
    }
}

fn restore(postgres: &Postgres, root: &Path) -> (Postgres, PathBuf) {
    let snapshot = root.join("backup");
    let mut backup = postgres.forge();
    backup
        .args(["backup", "--repos"])
        .arg(root.join("repos"))
        .arg("--destination")
        .arg(&snapshot);
    checked(&mut backup);
    let fresh = root.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let fresh_db = Postgres::start(&fresh);
    let mut restore = fresh_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&snapshot)
        .arg("--repos")
        .arg(fresh.join("repos"));
    checked(&mut restore);
    (fresh_db, fresh)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_live_reviews_for_exact_branch_history_with_lock_retries_and_restore() {
    let temp = tempfile::Builder::new()
        .prefix("forge-import-reviews-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (app, base) = serve(postgres.forge(), root);
    // Alice's raw token is reused on the restored cluster.
    let alice_token = String::from_utf8(checked(postgres.forge().args(["create-user", "alice"])))
        .unwrap()
        .trim()
        .to_owned();
    let alice = GitAccount::with_token(root, &base, "alice", &alice_token);
    checked(postgres.forge().args(["create-user", "bob"]));
    let api = Api::new(&base, &alice);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "reviews", "initialize_with_readme": true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    api.expect(
        "PUT",
        "/api/projects/alice/reviews/members/bob",
        Some(json!({"role": "writer"})),
        204,
    );
    let work = root.join("clone");
    checked(
        alice
            .git(root)
            .args(["clone", project["http_url_to_repo"].as_str().unwrap()])
            .arg(&work),
    );
    let git = |args: &[&str]| -> String {
        String::from_utf8(checked(alice.git(&work).args(args)))
            .unwrap()
            .trim()
            .to_owned()
    };
    let old = git(&["rev-parse", "HEAD"]);
    git(&["checkout", "-b", "topic"]);
    fs::write(work.join("notes"), "new work\n").unwrap();
    git(&["add", "notes"]);
    git(&["commit", "-m", "Changes"]);
    git(&["push", "origin", "topic"]);
    let new = git(&["rev-parse", "HEAD"]);
    let users = root.join("users.tsv");
    fs::write(&users, "1\talice\n20\tbob\n").unwrap();
    let source = root.join("reviews.ndjson");
    let time0 = "2024-01-01T12:00:00Z";
    let info = json!({
        "source_project_id": 8,
        "target_project_id": 8,
        "state": "opened",
        "source_branch": "topic",
        "source_branch_sha": new,
        "target_branch": "main",
        "target_branch_sha": old,
        "author_id": 20,
        "created_at": time0,
        "updated_at": time0,
    });
    let note = json!({
        "id": 200,
        "project_id": 8,
        "noteable_type": "MergeRequest",
        "noteable_id": 87,
        "system": false,
        "author_id": 1,
        "note": "Check this change",
        "created_at": time0,
        "updated_at": time0,
    });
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
    let record = merge(
        &info,
        json!({
            "id": 87,
            "iid": 15,
            "title": "Fix regression",
            "discussion_locked": false,
            "resource_state_events": (["closed", "reopened"].map(|state| json!({
                "user_id": 20, "state": state, "created_at": time0, "source_commit": null,
                "close_after_error_tracking_resolve": false, "close_auto_resolve_prometheus_alert": false
            }))),
            "description": "",
            "squash": true,
            "draft": true,
            "assignee_id": 20,
            "milestone_id": 33,
            "label_links": [{"label_id": 44, "target_type": "MergeRequest", "target_id": 87}],
            "notes": [
                note.clone(),
                merge(&note, json!({"id": 201, "type": "DiffNote"})),
                merge(&note, json!({"id": 202, "internal": true})),
            ],
        }),
    );
    let skipped_fields = [
        json!({"state": "closed", "source_project_id": null}),
        json!({"state": "merged", "source_project_id": null}),
        json!({"source_project_id": 7}),
        json!({"confidential": true}),
        json!({"discussion_locked": true}),
        json!({"source_project_id": null}),
        json!({"approvals_before_merge": 1}),
        json!({"merge_when_pipeline_succeeds": true}),
    ];
    let skipped: Vec<Value> = skipped_fields
        .iter()
        .enumerate()
        .map(|(index, fields)| {
            merge(
                &merge(&info, json!({"iid": 25 + index as i64})),
                fields.clone(),
            )
        })
        .collect();
    let all_rows = || {
        let mut rows = vec![record.clone()];
        rows.extend(skipped.iter().cloned());
        rows
    };
    let write = |rows: &[Value]| {
        fs::write(
            &source,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    let users_arg = users.to_str().unwrap().to_owned();
    let relations_arg = source.to_str().unwrap().to_owned();
    let repos_arg = root.join("repos").to_str().unwrap().to_owned();
    let import = || {
        let mut command = postgres.forge();
        command.args([
            "import-merge-requests",
            "--owner",
            "alice",
            "--name",
            "reviews",
            "--source-project",
            "8",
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
    let query_db = |postgres: &Postgres, query: &str| -> String {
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
    let sql = |query: &str| query_db(&postgres, query);
    let label = root.join("labels.ndjson");
    fs::write(
        &label,
        json!({"project_id": 8, "id": 44, "title": "fix", "color": "#fedcba"}).to_string(),
    )
    .unwrap();
    let mut command = postgres.forge();
    command.args([
        "import-labels",
        "--owner",
        "alice",
        "--name",
        "reviews",
        "--source-project",
        "8",
        "--source",
    ]);
    command.arg(&label);
    checked(&mut command);
    let milestone = root.join("milestones.ndjson");
    fs::write(
        &milestone,
        json!({"project_id": 8, "id": 33, "iid": 3, "title": "Ship", "state": "active",
               "created_at": time0, "updated_at": time0})
        .to_string(),
    )
    .unwrap();
    let mut command = postgres.forge();
    command.args([
        "import-milestones",
        "--owner",
        "alice",
        "--name",
        "reviews",
        "--source-project",
        "8",
        "--source",
    ]);
    command.arg(&milestone);
    checked(&mut command);
    let uuid = sql("SELECT id FROM public.forge_projects WHERE name='reviews'");
    let repo_dir = root.join("repos").join(format!("{uuid}.git"));
    // After a push returns, the server still records its event and holds the
    // repository lock meanwhile, during which imports are rejected as busy.
    let settle = |oid: &str| {
        let last = "SELECT new_oid FROM push_events WHERE branch='topic'
                    ORDER BY created_at DESC LIMIT 1";
        wait_for(30, "the push event", || (sql(last) == oid).then_some(()));
        let dir = fs::File::open(&repo_dir).unwrap();
        wait_for(10, "the repository lock to be released", || {
            dir.try_lock().ok()
        });
    };
    settle(&new);
    // A stale target SHA must roll the whole batch back before any review exists.
    write(&[
        record.clone(),
        merge(
            &info,
            json!({"title": "Wrong SHA", "id": 90, "iid": 17, "target_branch_sha": new}),
        ),
    ]);
    fails("does not match the exported SHA");
    assert!(
        api.get(&format!("{scope}/merge_requests"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    // An external shared lock on the repository directory blocks the import.
    write(&all_rows());
    let lock = fs::File::open(&repo_dir).unwrap();
    lock.lock_shared().unwrap();
    fails("repository is busy");
    drop(lock);
    // Stop the importer after it checked both branch tips and inserted its
    // uncommitted receipt; a real receive-pack must wait for the directory lock.
    let paused = merge(
        &info,
        json!({"id": 77, "iid": 8, "title": "Interrupted import"}),
    );
    write(&[paused]);
    let trigger = "CREATE FUNCTION wait_for_import() RETURNS trigger LANGUAGE plpgsql AS $$\n\
BEGIN IF NEW.source_review=77 THEN PERFORM pg_advisory_xact_lock(7251309); END IF; RETURN NEW; END; $$;\n\
CREATE TRIGGER wait_for_import AFTER INSERT ON gitlab_review_imports\n\
FOR EACH ROW EXECUTE FUNCTION wait_for_import();";
    let mut psql = Command::new("psql");
    psql.args(["-XAt", "-d", postgres.dsn.as_str(), "-c", trigger]);
    checked(&mut psql);
    let mut session = Command::new("psql")
        .args(["-XAtq", "-d", postgres.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut lock_in = session.stdin.take().unwrap();
    lock_in
        .write_all(b"SELECT pg_advisory_lock(7251309);\n\\echo READY\n")
        .unwrap();
    lock_in.flush().unwrap();
    let mut lock_out = BufReader::new(session.stdout.take().unwrap());
    let mut ready = false;
    for _ in 0..150 {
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
    let mut child_command = import();
    child_command.stdout(Stdio::null()).stderr(Stdio::null());
    let mut child = child_command.spawn().unwrap();
    let mut waiting = String::new();
    for _ in 0..150 {
        let mut query = Command::new("psql");
        query.args([
            "-XAt",
            "-d",
            postgres.dsn.as_str(),
            "-c",
            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=7251309 AND NOT granted",
        ]);
        waiting = String::from_utf8(checked(&mut query))
            .unwrap()
            .trim()
            .to_owned();
        if waiting == "1" {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert_eq!(
        waiting, "1",
        "the importer never waited on the advisory lock"
    );
    let tree = git(&["rev-parse", "HEAD^{tree}"]);
    let incoming = git(&[
        "commit-tree",
        tree.as_str(),
        "-p",
        new.as_str(),
        "-m",
        "Concurrent client",
    ]);
    let repo_inode = {
        use std::os::unix::fs::MetadataExt;
        fs::metadata(&repo_dir).unwrap().ino()
    };
    thread::scope(|pool| {
        let push = pool.spawn(|| {
            checked(alice.git(&work).args([
                "push",
                "origin",
                &format!("{incoming}:refs/heads/topic"),
            ]));
        });
        // The guard lives inside the scope, so it stops the importer and
        // releases the advisory lock before thread::scope joins the push
        // thread; a failed check cannot leave the push blocked forever.
        let mut importer = ImporterGuard {
            child: &mut child,
            lock_in: &mut lock_in,
            released: false,
        };
        if cfg!(target_os = "linux") {
            // A slow or unstarted push would also satisfy the checks below,
            // so require proof that the client queues on the repository lock.
            let waiting = format!(":{repo_inode} ");
            let mut observed = false;
            for _ in 0..250 {
                let locks = fs::read_to_string("/proc/locks")
                    .unwrap_or_else(|error| panic!("cannot read /proc/locks: {error}"));
                observed = locks.lines().any(|line| {
                    line.contains("->") && line.contains("FLOCK") && line.contains(&waiting)
                });
                if observed {
                    break;
                }
                thread::sleep(Duration::from_millis(20));
            }
            assert!(
                observed,
                "the push never waited for the repository lock on inode {repo_inode}"
            );
        } else {
            thread::sleep(Duration::from_millis(300));
        }
        assert!(
            !push.is_finished(),
            "the push completed while the import held the repository lock"
        );
        assert!(
            api.get(&format!("{scope}/merge_requests"))
                .as_array()
                .unwrap()
                .is_empty()
        );
        assert_eq!(
            api.get(&format!("{scope}/repository/branches/topic"))["commit"]["id"],
            json!(new)
        );
        importer.release();
        push.join().unwrap();
    });
    drop(lock_out);
    drop(lock_in);
    session.wait().unwrap();
    assert_eq!(
        api.get(&format!("{scope}/repository/branches/topic"))["commit"]["id"],
        json!(incoming)
    );
    settle(&incoming);
    fails("does not match the exported SHA");
    git(&["push", "origin", &format!("+{new}:refs/heads/topic")]);
    settle(&new);
    // Simultaneous retries: one import commits, the other recognizes the receipt.
    write(&all_rows());
    let (first, second) = thread::scope(|pool| {
        let first = pool.spawn(run);
        let second = pool.spawn(run);
        (first.join().unwrap(), second.join().unwrap())
    });
    let imported = |log: &str| {
        log.contains("1 merge requests imported") && log.contains("8 unsupported requests, 2 notes")
    };
    assert!(imported(&first) || imported(&second));
    for report in [&first, &second] {
        assert!(report.contains("2 merge request state events skipped"));
    }
    assert_eq!(
        api.get(&format!("{scope}/merge_requests/15/resource_state_events")),
        json!([])
    );
    assert!(
        first.contains("0 merge requests imported, 1 previously imported")
            || second.contains("0 merge requests imported, 1 previously imported")
    );
    let mr = api.get(&format!("{scope}/merge_requests/15"));
    assert_eq!(mr["description"], "");
    assert_ne!(mr["imported"], false);
    assert_ne!(mr["imported_from"], "none");
    assert!(mr.get("merge_after").is_none());
    assert!(mr.get("closed_by").is_none());
    assert_eq!(mr["squash"], json!(true));
    assert!(
        mr.get("discussion_locked")
            .is_none_or(|v| v.as_bool() == Some(false))
    );
    assert_eq!(mr["squash_on_merge"], json!(true));
    assert_eq!(mr["draft"], json!(true));
    assert!(mr.get("head_pipeline").is_none());
    assert_eq!(mr["title"], json!("Draft: Fix regression"));
    assert_eq!(mr["author"]["username"], json!("bob"));
    assert!(mr.get("merge_user").is_none());
    assert!(mr.get("merged_by").is_none());
    assert_eq!(mr["assignee"]["username"], json!("bob"));
    assert_eq!(mr["labels"], json!(["fix"]));
    assert_eq!(mr["milestone"]["iid"], json!(3));
    let notes = api.get(&format!("{scope}/merge_requests/15/notes"));
    let bodies: Vec<&str> = notes
        .as_array()
        .unwrap()
        .iter()
        .map(|note| note["body"].as_str().unwrap())
        .collect();
    assert_eq!(bodies, ["Check this change"]);
    assert_ne!(notes[0]["imported"], false);
    assert_ne!(notes[0]["imported_from"], "none");
    // Merging a draft is rejected; once ready the stale SHA is rejected.
    assert_eq!(
        api.send(
            "PUT",
            &format!("{scope}/merge_requests/15/merge"),
            Some(json!({"sha": new}))
        )
        .0,
        405
    );
    let note_id = notes[0]["id"].as_i64().unwrap();
    api.expect(
        "DELETE",
        &format!("{scope}/merge_requests/15/notes/{note_id}"),
        None,
        204,
    );
    // A deleted import leaves a receipt with no comment ID.
    let path = format!("{scope}/merge_requests/15/notes");
    let local = api.post(&path, json!({"body":"New comment on an imported review"}));
    assert_eq!(local["imported"], false);
    assert_eq!(local["imported_from"], "none");
    assert_eq!(api.get(&path), json!([local]));
    api.expect("DELETE", &format!("{path}/{}", local["id"]), None, 204);
    api.expect(
        "PUT",
        &format!("{scope}/merge_requests/15"),
        Some(json!({"title": "Ready"})),
        200,
    );
    // The imported review already holds the topic→main pair, so a second open MR
    // for the same branches is rejected (review_sources::check_open_pair).
    api.expect(
        "POST",
        &format!("{scope}/merge_requests"),
        Some(json!({"title": "Local", "source_branch": "topic", "target_branch": "main"})),
        409,
    );
    // The import reserved the skipped reviews' iids through 32; the rejected
    // creation left the counter untouched, so the next MR would be 33.
    assert_eq!(
        sql(&format!(
            "SELECT last_iid FROM review_counters WHERE project_id='{uuid}'"
        )),
        "32"
    );
    // Upstream edits after the import are detected as stale.
    write(&[merge(&record, json!({"squash": false}))]);
    fails("changed since import");
    api.expect(
        "PUT",
        &format!("{scope}/merge_requests/15"),
        Some(json!({"squash": false})),
        200,
    );
    write(&[merge(&record, json!({"description": null}))]);
    fails("changed since import");
    write(&[merge(&record, json!({"title": "changed upstream"}))]);
    fails("changed since import");
    write(&all_rows());
    git(&["commit", "--allow-empty", "-m", "Subsequent work"]);
    git(&["push", "origin", "topic"]);
    assert!(run().contains("0 merge requests imported"));
    let mr = api.get(&format!("{scope}/merge_requests/15"));
    assert_eq!(mr["squash"], json!(false));
    assert_eq!(mr["title"], json!("Ready"));
    assert!(
        api.get(&format!("{scope}/merge_requests/15/notes"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        api.send(
            "PUT",
            &format!("{scope}/merge_requests/15/merge"),
            Some(json!({"sha": new}))
        )
        .0,
        409
    );
    checked(alice.git(&work).args(["fsck", "--full"]));
    drop(app);
    let (fresh_db, fresh) = restore(&postgres, root);
    let (_app, base2) = serve(fresh_db.forge(), &fresh);
    let restored = GitAccount::with_token(&fresh, &base2, "alice", &alice_token);
    let restored_api = Api::new(&base2, &restored);
    // Check the source IDs on the live MR before a retry could mask lost receipts.
    let check_links = |mr: &Value| {
        assert_eq!(mr["labels"], json!(["fix"]));
        assert_eq!(mr["milestone"]["iid"], json!(3));
        let links = format!(
            "SELECT i.source_review,l.source_label,m.source_milestone
             FROM gitlab_review_imports i
             JOIN reviews r ON r.id=i.review_id AND r.project_id=i.target_project
             JOIN review_labels a ON a.project_id=r.project_id AND a.review_iid=r.iid
             LEFT JOIN gitlab_label_imports l ON l.label_id=a.label_id
                AND l.target_project=i.target_project AND l.source_project=i.source_project
             JOIN gitlab_milestone_imports m ON m.milestone_id=r.milestone_id
                AND m.target_project=i.target_project AND m.source_project=i.source_project
             WHERE i.target_project='{uuid}' AND i.source_project=8 AND r.iid=15"
        );
        assert_eq!(query_db(&fresh_db, &links), "87|44|33");
    };
    let mr = restored_api.get(&format!("{scope}/merge_requests/15"));
    assert_eq!(mr["description"], "");
    assert_eq!(mr["title"], json!("Ready"));
    assert!(mr.get("head_pipeline").is_none());
    check_links(&mr);
    assert!(mr.get("merge_user").is_none());
    assert!(mr.get("merged_by").is_none());
    assert!(
        restored_api
            .get(&format!("{scope}/merge_requests/15/notes"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    let mut retry = fresh_db.forge();
    retry.args([
        "import-merge-requests",
        "--owner",
        "alice",
        "--name",
        "reviews",
        "--source-project",
        "8",
        "--users",
        users_arg.as_str(),
        "--source",
        relations_arg.as_str(),
    ]);
    retry.arg("--repos").arg(fresh.join("repos"));
    assert!(
        String::from_utf8(checked(&mut retry))
            .unwrap()
            .contains("0 merge requests imported, 1 previously imported")
    );

    // Only a successful local acceptance supplies an actor for the imported review.
    let path = format!("{scope}/merge_requests/15");
    let current = restored_api.get(&path);
    check_links(&current);
    assert!(current.get("merge_user").is_none());
    assert!(current.get("merged_by").is_none());
    let actor = restored_api.get("/api/v4/user");
    let head = current["sha"].as_str().unwrap();
    let merged = restored_api.put(&format!("{path}/merge"), json!({"sha":head}));
    for row in [merged, restored_api.get(&path)] {
        assert_eq!(row["state"], "merged");
        assert_eq!(row["author"]["username"], "bob");
        assert_eq!(row["merge_user"]["id"], actor["id"]);
        assert_eq!(row["merge_user"]["username"], "alice");
        assert_eq!(row["merged_by"], row["merge_user"]);
        assert!(row["merged_at"].is_string());
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn individual_review_note_keeps_its_discussion_address_through_reply_and_replay() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let (server, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let outsider = GitAccount::create(&db, root, &base, "outsider");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let project=api.post("/api/v4/projects",json!({
        "name":"thread-links","visibility":"private","default_branch":"main","initialize_with_readme":true
    }));
    let scope = format!("/api/v4/projects/{}", project["id"]);
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":peer.get("/api/v4/user")["id"],"access_level":20}),
    );
    let main = api.get(&format!("{scope}/repository/commits/main"));
    let head = api.post(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Review",
            "actions":[{"action":"create","file_path":"guide","content":"one"}]
        }),
    );
    let users = root.join("users.tsv");
    fs::write(&users, "1\towner\n20\treader\n").unwrap();
    let source = root.join("reviews.ndjson");
    let stamp = "2020-01-02T03:04:05Z";
    let note = |id: i64, kind: Option<&str>, address: Option<&str>| {
        json!({
            "id":id,"project_id":8,"noteable_type":"MergeRequest","noteable_id":87,"author_id":20,
            "type":kind,"discussion_id":address,"note":format!("Message {id}"),
            "system":false,"created_at":stamp,"updated_at":stamp
        })
    };
    let address = "a".repeat(40);
    let nested = "b".repeat(40);
    let explicit = "c".repeat(40);
    let position = json!({
        "position_type":"file","old_path":"guide","new_path":"guide",
        "base_sha":main["id"],"start_sha":main["id"],"head_sha":head["id"]
    });
    let mut anchor = note(70, Some("DiffNote"), Some(&nested));
    anchor["author_id"] = json!(1);
    anchor["position"] = position.clone();
    anchor["original_position"] = position.clone();
    let load = |(db, root): (&Postgres, &Path),
                first: &str,
                dry_run: bool,
                rejection: Option<&str>| {
        let row = json!({
            "source_project_id":8,"target_project_id":8,"author_id":1,"id":87,"iid":15,
            "state":"opened","title":"Review","source_branch":"topic","source_branch_sha":head["id"],
            "target_branch":"main","target_branch_sha":main["id"],"created_at":stamp,"updated_at":stamp,
            "notes":[anchor,note(71,None,Some(first)),note(72,Some("DiscussionNote"),Some(&nested)),
                  note(73,Some("Note"),Some(&explicit)),note(74,None,None)]
        });
        fs::write(&source, format!("{row}\n")).unwrap();
        let mut cmd = db.forge();
        cmd.arg("import-merge-requests");
        if dry_run {
            cmd.arg("--dry-run");
        }
        cmd.args([
            "--owner",
            "owner",
            "--name",
            "thread-links",
            "--source-project",
            "8",
            "--users",
        ])
        .arg(&users)
        .arg("--source")
        .arg(&source)
        .arg("--repos")
        .arg(root.join("repos"));
        // The push worker can still hold the branch policy lock after the commit response.
        let output = wait_for(5, "the repository to become idle", || {
            let output = cmd.output().unwrap();
            if !output.status.success()
                && String::from_utf8_lossy(&output.stderr)
                    .contains("repository is busy; retry the import")
            {
                return None;
            }
            Some(output)
        });
        assert_eq!(
            output.status.success(),
            rejection.is_none(),
            "dry_run={dry_run}, expected rejection={rejection:?}"
        );
        if let Some(reason) = rejection {
            assert!(String::from_utf8_lossy(&output.stderr).contains(reason));
        }
    };
    let review = format!("{scope}/merge_requests/15");
    let discussions = format!("{review}/discussions");
    let url = format!("{discussions}/{address}");
    let initial = (&db, root);
    load(initial, &address, true, None);
    load(initial, "bad", true, Some("invalid source discussion ID"));
    load(
        initial,
        &nested,
        true,
        Some("individual note conflicts with a source discussion"),
    );
    load(
        initial,
        &explicit,
        true,
        Some("duplicate individual discussion ID"),
    );
    api.expect("GET", &url, None, 404);
    load(initial, &address, false, None);
    assert_eq!(api.get(&review).get("description"), Some(&Value::Null));
    let before = api.get(&discussions);
    assert_eq!(before.as_array().unwrap().len(), 4);
    let first = peer.get(&url);
    assert_eq!(first["id"], address);
    assert_eq!(first["individual_note"], true);
    assert_eq!(first["resolvable"], false);
    assert!(first.get("resolved").is_none());
    assert_eq!(first["notes"][0]["body"], "Message 71");
    assert_eq!(first["notes"][0]["author"]["username"], "reader");
    assert_eq!(first["notes"][0]["resolvable"], false);
    assert_eq!(
        api.get(&format!("{discussions}/{nested}"))["individual_note"],
        false
    );
    assert_eq!(
        api.get(&format!("{discussions}/{explicit}"))["individual_note"],
        true
    );
    let fallback = before
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["notes"][0]["body"] == "Message 74")
        .unwrap();
    let generated = format!("{discussions}/{}", fallback["id"].as_str().unwrap());
    assert_eq!(api.get(&generated)["individual_note"], true);
    Api::new(&base, &outsider).expect("GET", &url, None, 404);
    drop(server);
    let (fresh_db, fresh) = restore(&db, root);
    let (server, base) = serve(fresh_db.forge(), &fresh);
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let outside = Api::new(&base, &outsider);
    // Read the backup before any replay can replace missing rows.
    for actor in [api, peer] {
        assert_eq!(actor.get(&review).get("description"), Some(&Value::Null));
        assert_eq!(actor.get(&discussions), before);
        assert_eq!(actor.get(&url), first);
        assert_eq!(&actor.get(&generated), fallback);
    }
    assert_eq!(outside.get("/api/v4/user")["username"], "outsider");
    for path in [&review, &discussions, &url, &generated] {
        outside.expect("GET", path, None, 404);
    }
    let changed = "d".repeat(40);
    let replay = || {
        let restored = (&fresh_db, fresh.as_path());
        load(restored, &address, false, None);
        load(restored, &changed, false, Some("changed since import"));
    };
    replay();
    assert_eq!(api.get(&discussions), before);

    // The importer stores plain notes before diff notes. Equal creation times
    // must keep the source order, even if the local IDs run backwards.
    let tied = format!("{discussions}/{nested}/notes");
    let notes = peer.get(&tied);
    assert_eq!(notes[0]["created_at"], notes[1]["created_at"]);
    assert_eq!(notes[0]["body"], "Message 70");
    assert_eq!(notes[1]["body"], "Message 72");
    assert!(notes[0]["id"].as_i64().unwrap() > notes[1]["id"].as_i64().unwrap());

    // The chronology inside a thread does not change the local page keys.
    let page = api.get(&format!("{discussions}?per_page=1&page=2"));
    assert_eq!(page[0]["id"], nested);
    assert_eq!(page[0]["notes"], notes);
    if std::env::var_os("FORGE_STOCK_ASSETS_DIR").is_some() {
        use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
        let after = |note: &Value| {
            let key = json!([stamp, note["id"]]);
            let cursor = URL_SAFE_NO_PAD.encode(key.to_string());
            api.get(&format!(
                "/owner/thread-links/-/merge_requests/15/discussions.json?cursor={cursor}"
            ))
        };
        let second = after(&first["notes"][0]);
        assert_eq!(second[0]["id"], nested);
        assert_eq!(second[0]["diff_discussion"], true);
        // Previously issued cursors identify the least local ID at this timestamp.
        let rest = after(&notes[1]);
        assert_eq!(rest.as_array().unwrap().len(), 2);
        assert_eq!(rest[0]["id"], explicit);
        assert_eq!(rest[1]["id"], fallback["id"]);
    }
    let mutation = "mutation($input: DiscussionToggleResolveInput!) {
        discussionToggleResolve(input: $input) { errors discussion { notes { nodes { body } } } }
    }";
    let result: Value = serde_json::from_str(&api.expect(
        "POST",
        "/api/graphql",
        Some(json!({"query":mutation,"variables":{"input":{
            "id":format!("gid://gitlab/Discussion/{nested}"),"resolve":false
        }}})),
        200,
    ))
    .unwrap();
    let payload = &result["data"]["discussionToggleResolve"];
    assert_eq!(payload["errors"], json!([]));
    let nodes = &payload["discussion"]["notes"]["nodes"];
    assert_eq!(nodes[0]["body"], notes[0]["body"]);
    assert_eq!(nodes[1]["body"], notes[1]["body"]);
    let reply = api.post(&tied, json!({"body":"Reply to file"}));
    assert_eq!(reply["type"], "DiffNote");
    assert_eq!(reply["position"], position);

    api.post(&format!("{url}/notes"), json!({"body":"Reply"}));
    let after = peer.get(&url);
    assert_eq!(after["id"], address);
    assert_eq!(after["individual_note"], false);
    assert_eq!(after["notes"].as_array().unwrap().len(), 2);
    assert_eq!(after["notes"][0]["id"], first["notes"][0]["id"]);
    assert_eq!(after["notes"][1]["body"], "Reply");
    replay();
    assert_eq!(peer.get(&tied), json!([notes[0], notes[1], reply]));
    assert_eq!(peer.get(&url), after);
    drop(server);
    let (_server, restarted) = serve(fresh_db.forge(), &fresh);
    let restarted_api = Api::new(&restarted, &reader);
    assert_eq!(
        restarted_api.get(&review).get("description"),
        Some(&Value::Null)
    );
    let saved = restarted_api.get(&url);
    assert_eq!(saved["id"], address);
    assert_eq!(saved["individual_note"], false);
    assert_eq!(saved["notes"].as_array().unwrap().len(), 2);
    assert_eq!(saved["notes"][0]["id"], first["notes"][0]["id"]);
    assert_eq!(saved["notes"][1]["body"], "Reply");
    assert_eq!(
        restarted_api.get(&generated)["notes"][0]["id"],
        fallback["notes"][0]["id"]
    );
    Api::new(&restarted, &outsider).expect("GET", &url, None, 404);
    let deleted = format!("{discussions}/{explicit}");
    let id = restarted_api.get(&deleted)["notes"][0]["id"].clone();
    let note = format!("{scope}/merge_requests/15/notes/{id}");
    Api::new(&restarted, &owner).expect("DELETE", &note, None, 204);
    let remaining = restarted_api.get(&discussions);
    assert_eq!(remaining.as_array().unwrap().len(), 3);
    replay();
    assert_eq!(restarted_api.get(&discussions), remaining);
    for path in [&deleted, &note] {
        restarted_api.expect("GET", path, None, 404);
    }
}
