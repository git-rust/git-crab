use super::super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    paired::with_project,
    serve, wait_for,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::BTreeMap, fs, process::Command};
use tempfile::NamedTempFile;

struct Client<'a> {
    base: &'a str,
    owner: &'a NamedTempFile,
    project_id: i64,
}

// Ignore asynchronous diff statistics. A refused or conflicting rebase
// must preserve both branch tips and every version's identity and refs.
#[derive(Debug, Deserialize, PartialEq, Eq)]
struct Version {
    id: i64,
    base_commit_sha: String,
    start_commit_sha: String,
    head_commit_sha: String,
}

fn files(tree: &Value) -> Option<BTreeMap<&str, &str>> {
    let mut files = BTreeMap::new();
    for row in tree.as_array()? {
        let path = row["path"].as_str()?;
        let id = row["id"].as_str()?;
        if row["type"] != "blob"
            || row["mode"] != "100644"
            || id.is_empty()
            || files.insert(path, id).is_some()
        {
            return None;
        }
    }
    Some(files)
}

fn clean_replay(source: &Value, target: &Value, result: &Value, ci: bool) -> bool {
    let (Some(source), Some(target), Some(result)) = (files(source), files(target), files(result))
    else {
        return false;
    };
    let mut expected = vec!["README.md", "guide.txt"];
    if ci {
        expected.insert(0, ".gitlab-ci.yml");
    }
    source.keys().copied().eq(expected)
        && target.keys().copied().eq(["README.md", "extra.txt"])
        && result.len() == source.len() + 1
        && source
            .iter()
            .chain(&target)
            .all(|(path, id)| result.get(*path) == Some(id))
}

fn setup_pushes_seen(events: &Value, project_id: i64, source: &str, target: &str) -> bool {
    let rows = events.as_array().unwrap();
    [("topic", source), ("development", target)]
        .into_iter()
        .all(|(branch, sha)| {
            rows.iter().any(|row| {
                let push = &row["push_data"];
                row["project_id"] == project_id
                    && row["action_name"] == "pushed new"
                    && push["action"] == "created"
                    && push["ref_type"] == "branch"
                    && push["ref"] == branch
                    && push["commit_to"] == sha
            })
        })
}

#[test]
fn rebase_setup_requires_both_branch_pushes_at_the_expected_tips() {
    fn push(name: &str, sha: &str) -> Value {
        json!({
            "project_id":42,"action_name":"pushed new",
            "push_data":{"action":"created","ref_type":"branch","ref":name,"commit_to":sha}
        })
    }
    let topic = push("topic", "source");
    let target = push("development", "target");
    let ready = |events| setup_pushes_seen(&events, 42, "source", "target");
    assert!(ready(json!([target, topic])));
    assert!(!ready(json!([target])));
    assert!(!ready(json!([topic, topic])));
    for (field, wrong) in [
        ("/project_id", json!(43)),
        ("/action_name", json!("deleted")),
        ("/push_data/action", json!("removed")),
        ("/push_data/ref_type", json!("tag")),
        ("/push_data/ref", json!("main")),
        ("/push_data/commit_to", json!("old")),
    ] {
        let mut other = topic.clone();
        *other.pointer_mut(field).unwrap() = wrong;
        assert!(!ready(json!([other, target])), "{field}");
    }
}

impl Client<'_> {
    fn endpoint(&self, path: &str) -> String {
        format!("/api/v4/projects/{}{path}", self.project_id)
    }
    fn call(&self, path: &str, method: &str, body: Option<Value>, status: u16) -> Value {
        api(
            self.base,
            &self.endpoint(path),
            self.owner,
            method,
            body,
            status,
        )
    }
    fn get(&self, path: &str) -> Value {
        self.call(path, "GET", None, 200)
    }
    fn create(&self, path: &str, body: Value) -> Value {
        self.call(path, "POST", Some(body), 201)
    }
    fn tip(&self, branch: &str) -> Value {
        self.get(&format!("/repository/branches/{branch}"))["commit"]["id"].clone()
    }
    fn versions(&self, path: &str) -> Vec<Version> {
        serde_json::from_value(self.get(&format!("{path}/versions"))).unwrap()
    }
    fn topic_pipelines(&self) -> BTreeMap<i64, String> {
        let rows = self.get("/pipelines?ref=topic");
        let mut pipelines = BTreeMap::new();
        for row in rows.as_array().unwrap() {
            assert_eq!(row["ref"], "topic");
            assert_eq!(row["source"], "push");
            let id = row["id"].as_i64().unwrap();
            let sha = row["sha"].as_str().unwrap().to_owned();
            assert!(pipelines.insert(id, sha).is_none());
        }
        pipelines
    }
    fn diverge(&self, conflict: bool, ci: bool) -> (String, Value, Value) {
        let mut actions =
            vec![json!({"action":"create","file_path":"guide.txt","content":"Topic text\n"})];
        if ci {
            actions.push(json!({"action":"create","file_path":".gitlab-ci.yml","content":"check:\n  script: echo verified\n"}));
        }
        let source=self.create("/repository/commits",json!({
            "branch":"topic","start_branch":"main","commit_message":"Add guide",
            "author_name":"Fixture Writer","author_email":"writer@example.invalid","actions":actions,
        }));
        let target=self.create("/repository/commits",json!({
            "branch":"development","start_branch":"main","commit_message":"Advance development",
            "actions":[{"action":"create","file_path":if conflict {"guide.txt"} else {"extra.txt"},"content":"Target text\n"}],
        }));
        // CE checks for affected MRs before recording each push event. Opening
        // the MR earlier can queue a diff refresh for the initial topic push.
        wait_for(15, "both setup branch pushes", || {
            setup_pushes_seen(
                &self.get("/events?action=pushed"),
                self.project_id,
                source["id"].as_str().unwrap(),
                target["id"].as_str().unwrap(),
            )
            .then_some(())
        });
        let mr = self.create(
            "/merge_requests",
            json!({"source_branch":"topic","target_branch":"development","title":"Update guide"}),
        );
        let path = format!("/merge_requests/{}", mr["iid"]);
        wait_for(30, "the initial diff snapshot", || {
            let row = self.get(&path);
            (row["diff_refs"]["head_sha"] == source["id"]
                && row["diff_refs"]["start_sha"] == target["id"])
                .then_some(())
        });
        (path, source, target)
    }
    fn status(&self, path: &str) -> Value {
        self.get(&format!("{path}?include_rebase_in_progress=true"))
    }
    fn request_rebase(&self, path: &str, skip_ci: bool) -> bool {
        let body = self.call(
            &format!("{path}/rebase"),
            "PUT",
            Some(json!({"skip_ci":skip_ci})),
            202,
        );
        body["rebase_in_progress"].as_bool().unwrap()
    }
    fn enqueue(&self, path: &str, skip_ci: bool) {
        assert!(self.request_rebase(path, skip_ci));
    }
    fn finish(&self, path: &str) -> Value {
        wait_for(45, "the REST rebase status to become idle", || {
            let row = self.status(path);
            (row["rebase_in_progress"] == false).then_some(row)
        })
    }
    fn verify_change(&self, path: &str, source: &Value, target: &Value) -> Value {
        let row = self.finish(path);
        assert_eq!(row.get("merge_error"), Some(&Value::Null));
        let after = self.get("/repository/commits/topic");
        assert!(after["id"].as_str().is_some_and(|id| !id.is_empty()));
        assert_eq!(self.tip("topic"), after["id"]);
        assert_ne!(after["id"], source["id"]);
        assert_eq!(after["parent_ids"], json!([target["id"]]));
        for field in ["title", "author_name", "author_email", "authored_date"] {
            assert!(source[field].as_str().is_some_and(|s| !s.is_empty()));
            assert_eq!(after[field], source[field], "{field}");
        }
        assert_eq!(self.tip("development"), target["id"]);
        for (file, original) in [("guide.txt", &source["id"]), ("extra.txt", &target["id"])] {
            let at = |reference: &str| {
                self.get(&format!("/repository/files/{file}?ref={reference}"))["content"].clone()
            };
            let content = at(original.as_str().unwrap());
            assert!(content.as_str().is_some_and(|s| !s.is_empty()));
            assert_eq!(at("topic"), content);
        }
        wait_for(30, "the rebased merge request version", || {
            let versions = self.get(&format!("{path}/versions"));
            (versions[0]["head_commit_sha"] == after["id"]
                && versions[0]["start_commit_sha"] == target["id"]
                && versions[0]["base_commit_sha"] == target["id"])
                .then_some(())
        });
        let current = self.status(path);
        assert_eq!(current["rebase_in_progress"], false);
        assert_eq!(current["sha"], after["id"]);
        assert_eq!(current["diff_refs"]["head_sha"], after["id"]);
        after["id"].clone()
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn failed_rebase_error_survives_edits_but_not_close_and_reopen() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"lifecycle","default_branch":"main","initialize_with_readme":true})),
        201,
    );
    let client = Client {
        base: &base,
        owner: &owner,
        project_id: project["id"].as_i64().unwrap(),
    };
    let (path, source, target) = client.diverge(true, false);
    client.enqueue(&path, true);
    let failed = client.finish(&path);
    let error = &failed["merge_error"];
    assert!(error.is_string());
    let edit = |change: Value, state: &str, expected: &Value| {
        let updated = client.call(&path, "PUT", Some(change), 200);
        for row in [updated, client.get(&path)] {
            assert_eq!(row["state"], state);
            assert_eq!(row.get("merge_error"), Some(expected));
            assert!(row.get("rebase_in_progress").is_none());
        }
    };
    edit(json!({"title":"Updated after failure"}), "opened", error);
    edit(json!({"state_event":"close"}), "closed", &Value::Null);
    edit(json!({"state_event":"reopen"}), "opened", &Value::Null);
    assert_eq!(client.status(&path).get("merge_error"), Some(&Value::Null));
    // The conflict is unchanged. A new failed job must still be reported.
    client.enqueue(&path, true);
    assert_eq!(client.finish(&path).get("merge_error"), Some(error));
    assert_eq!(client.tip("topic"), source["id"]);
    assert_eq!(client.tip("development"), target["id"]);
}

// CE reads the Sidekiq status separately from the MR. An idle response can
// still contain the pre-worker fields. Require fresh evidence after checking refs.
fn confirmed_conflict(ce: bool, queued: bool, first: &Value, current: &Value) -> bool {
    let Some(error) = current["merge_error"].as_str() else {
        return false;
    };
    (queued || ce)
        && error.starts_with("Rebase failed")
        && (first["merge_error"] == error || ce && first.get("merge_error") == Some(&Value::Null))
}

#[test]
fn idle_conflict_requires_an_explicit_rebase_error_on_readback() {
    let idle = json!({"merge_error":null});
    let error = json!({"merge_error":"Rebase failed"});
    let other = json!({"merge_error":"Merge failed"});
    assert!(confirmed_conflict(false, true, &error, &error));
    assert!(confirmed_conflict(true, false, &error, &error));
    assert!(confirmed_conflict(true, true, &idle, &error));
    assert!(!confirmed_conflict(false, false, &error, &error));
    assert!(!confirmed_conflict(false, true, &idle, &error));
    for (first, current) in [
        (&idle, &idle),
        (&error, &idle),
        (&other, &error),
        (&idle, &other),
        (&json!({}), &error),
    ] {
        assert!(!confirmed_conflict(true, false, first, current));
    }
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with two users"]
fn paired_rebase_replays_the_topic_or_reports_conflict_without_moving_refs() {
    for (case, conflict, ci) in [
        ("clean", false, false),
        ("conflict", true, false),
        ("ci", false, true),
    ] {
        with_project(
            json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
            |base, owner, peer, project| {
                let client = Client {
                    base,
                    owner,
                    project_id: project["id"].as_i64().unwrap(),
                };
                let (path, source, target) = client.diverge(conflict, ci);
                let pipelines = ci.then(|| {
                    let rows = wait_for(45, "the original topic pipeline", || {
                        let rows = client.topic_pipelines();
                        (!rows.is_empty()).then_some(rows)
                    });
                    assert_eq!(rows.len(), 1);
                    assert_eq!(
                        rows.values().next().unwrap(),
                        source["id"].as_str().unwrap()
                    );
                    rows
                });
                let initial = client.versions(&path);
                assert_eq!(source["id"], initial[0].head_commit_sha);
                assert_eq!(target["id"], initial[0].start_commit_sha);
                assert_eq!(client.tip("main"), initial[0].base_commit_sha);
                let unchanged = || {
                    assert_eq!(client.tip("topic"), source["id"]);
                    assert_eq!(client.tip("development"), target["id"]);
                    assert_eq!(client.versions(&path), initial);
                    let current = client.status(&path);
                    assert_eq!(current["rebase_in_progress"], false);
                    assert_eq!(current["sha"], source["id"]);
                    if let Some(rows) = &pipelines {
                        assert_eq!(&client.topic_pipelines(), rows);
                    }
                    current
                };
                let tree = |branch: &str| client.get(&format!("/repository/tree?ref={branch}"));
                let before = (!conflict).then(|| (tree("topic"), tree("development")));
                let endpoint = client.endpoint(&format!("{path}/rebase"));
                api(base, &endpoint, peer, "PUT", None, 404);
                let denied = unchanged();
                assert_eq!(denied.get("merge_error"), Some(&Value::Null));
                println!("\nCE_CASE rebase.{case}-denied");
                if let Some((topic, development)) = before {
                    client.enqueue(&path, !ci);
                    let head = client.verify_change(&path, &source, &target);
                    assert!(clean_replay(&topic, &development, &tree("topic"), ci));
                    if let Some(original) = &pipelines {
                        let mut rows = wait_for(45, "the rebased topic pipeline", || {
                            let rows = client.topic_pipelines();
                            (rows.len() >= 2).then_some(rows)
                        });
                        for (id, sha) in original {
                            assert_eq!(rows.remove(id).as_ref(), Some(sha));
                        }
                        assert_eq!(rows.len(), 1);
                        assert_eq!(rows.values().next().unwrap(), head.as_str().unwrap());
                    }
                } else {
                    let ce = std::env::var("FORGE_TEST_CE_URL")
                        .is_ok_and(|url| url.trim_end_matches('/') == base);
                    println!("\nCE_CONFLICT submit");
                    let queued = client.request_rebase(&path, true);
                    // A fast CE worker may finish before PUT serializes its 202.
                    println!(
                        "\nCE_CONFLICT {}",
                        if queued { "queued" } else { "already-idle" }
                    );
                    let first = client.finish(&path);
                    assert_eq!(first["sha"], source["id"]);
                    println!("\nCE_CONFLICT idle");
                    let current = unchanged();
                    println!("\nCE_CONFLICT refs");
                    assert!(confirmed_conflict(ce, queued, &first, &current));
                }
                println!("\nCE_CASE rebase.{case}");
            },
        );
    }
}

#[test]
fn clean_replay_rejects_a_lost_changed_or_duplicated_file() {
    let file = |path: &str, id: &str| json!({"path":path,"id":id,"type":"blob","mode":"100644"});
    let readme = file("README.md", "base");
    let guide = file("guide.txt", "source");
    let extra = file("extra.txt", "target");
    let source = json!([readme, guide]);
    let target = json!([readme, extra]);
    let check = |tree| clean_replay(&source, &target, &tree, false);
    assert!(check(json!([extra, guide, readme])));
    assert!(!check(json!([extra, guide])));
    assert!(!check(json!([extra, guide, file("README.md", "changed")])));
    assert!(!check(json!([extra, guide, readme, guide])));
    assert!(!check(json!([extra, guide, readme, file("other", "new")])));
    let config = file(".gitlab-ci.yml", "config");
    let with_ci = json!([readme, guide, config]);
    let rebased = json!([extra, guide, readme, config]);
    assert!(clean_replay(&with_ci, &target, &rebased, true));
    assert!(!clean_replay(&with_ci, &target, &rebased, false));
    assert!(!clean_replay(&source, &target, &rebased, true));
    let mut executable = guide.clone();
    executable["mode"] = json!("100755");
    assert!(!check(json!([extra, executable, readme])));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rebase_survives_restart_respects_policy_and_updates_ci_and_approvals_once() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let other = auth_for(&db, "reader");
    let (app, base) = serve(db.forge(), root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"rebase","default_branch":"main","initialize_with_readme":true})),
        201,
    );
    let project_id = project["id"].as_i64().unwrap();
    let client = Client {
        base: &base,
        owner: &owner,
        project_id,
    };
    let (path, source, target) = client.diverge(false, true);
    let peer = api(&base, "/api/v4/user", &other, "GET", None, 200);
    client.create("/members", json!({"user_id":peer["id"],"access_level":20}));
    api(
        &base,
        &client.endpoint(&format!("{path}/rebase")),
        &other,
        "PUT",
        None,
        403,
    );
    client.create(
        "/protected_branches",
        json!({"name":"topic","push_access_level":40,"allow_force_push":false}),
    );
    client.call(&format!("{path}/rebase"), "PUT", None, 403);
    assert_eq!(client.tip("topic"), source["id"]);
    client.call("/protected_branches/topic", "DELETE", None, 204);
    let votes = client.create(&format!("{path}/approve"), json!({"sha":source["id"]}));
    assert_eq!(votes["approved"], true);
    let pipelines = "/pipelines?ref=topic";
    wait_for(20, "the original pipeline", || {
        (client.get(pipelines).as_array().unwrap().len() == 1).then_some(())
    });
    let repo = fs::read_dir(root.path().join("repos"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .find(|p| p.extension().is_some_and(|ext| ext == "git"))
        .unwrap();
    let gate = fs::File::open(repo.join("forge-ref-publication.lock")).unwrap();
    gate.lock().unwrap();
    client.enqueue(&path, false);
    assert_eq!(client.status(&path)["rebase_in_progress"], true);
    drop(app);
    drop(gate);
    let (_app, base) = serve(db.forge(), root.path());
    let client = Client {
        base: &base,
        owner: &owner,
        project_id,
    };
    let rebased = client.verify_change(&path, &source, &target);
    assert_eq!(
        client.get(&format!("{path}/approvals"))["approved_by"],
        json!([])
    );
    let pipeline_count = || client.get(pipelines).as_array().unwrap().len();
    assert_eq!(pipeline_count(), 2);
    client.enqueue(&path, false);
    assert_eq!(client.finish(&path)["merge_error"], Value::Null);
    assert_eq!(client.tip("topic"), rebased);
    assert_eq!(pipeline_count(), 2);
    let advance = |name: &str| {
        client.create(
            "/repository/commits",
            json!({
                "branch":"development","commit_message":"Advance target",
                "actions":[{"action":"create","file_path":name,"content":"latest"}]
            }),
        )
    };
    let advanced = advance("more.txt");
    client.call(&format!("{path}/rebase?skip_ci=true"), "PUT", None, 202);
    assert_eq!(client.finish(&path)["merge_error"], Value::Null);
    assert_eq!(
        client.get("/repository/commits/topic")["parent_ids"],
        json!([advanced["id"]])
    );
    assert_eq!(pipeline_count(), 2);

    // Hold the gate until the worker has computed its result against the
    // original tips. This forces the race after the worker's initial checks.
    let race = |branch: &str, old: &Value, winner: &Value| {
        let gate = fs::File::open(repo.join("forge-ref-publication.lock")).unwrap();
        gate.lock().unwrap();
        client.enqueue(&path, false);
        wait_for(10, "the prepared rebase waiting to publish", || {
            let pending = checked(Command::new("psql").args([
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                db.dsn.as_str(),
                "-c",
                "SELECT count(*) FROM review_rebases
                 WHERE completed_at IS NULL AND result_sha IS NOT NULL",
            ]));
            (pending == b"1\n").then_some(())
        });
        checked(Command::new("git").current_dir(&repo).args([
            "update-ref",
            &format!("refs/heads/{branch}"),
            winner.as_str().unwrap(),
            old.as_str().unwrap(),
        ]));
        drop(gate);
        assert!(client.finish(&path)["merge_error"].is_string());
        assert_eq!(pipeline_count(), 2);
    };

    let topic = client.tip("topic");
    let versions = client.versions(&path);
    let stale = advance("stale.txt");
    race("development", &stale["id"], &advanced["id"]);
    assert_eq!(client.tip("topic"), topic);
    assert_eq!(client.tip("development"), advanced["id"]);
    assert_eq!(client.versions(&path), versions);

    let latest = advance("last.txt");
    race("topic", &topic, &latest["id"]);
    assert_eq!(client.tip("topic"), latest["id"]);
    assert_eq!(client.tip("development"), latest["id"]);
}
