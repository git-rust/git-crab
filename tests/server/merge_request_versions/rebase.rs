use super::super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    paired::with_project,
    serve, wait_for,
};
use serde_json::{Value, json};
use std::{fs, process::Command};
use tempfile::NamedTempFile;

struct Client<'a> {
    base: &'a str,
    owner: &'a NamedTempFile,
    scope: String,
}

impl Client<'_> {
    fn call(&self, path: &str, method: &str, body: Option<Value>, status: u16) -> Value {
        api(
            self.base,
            &format!("{}{path}", self.scope),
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
    fn enqueue(&self, path: &str, skip_ci: bool) {
        let body = self.call(
            &format!("{path}/rebase"),
            "PUT",
            Some(json!({"skip_ci":skip_ci})),
            202,
        );
        assert_eq!(body["rebase_in_progress"], true);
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
        assert_ne!(after["id"], source["id"]);
        assert_eq!(after["parent_ids"], json!([target["id"]]));
        for field in ["title", "author_name", "author_email", "authored_date"] {
            assert_eq!(after[field], source[field], "{field}");
        }
        assert_eq!(self.tip("development"), target["id"]);
        for (file, original) in [("guide.txt", &source["id"]), ("extra.txt", &target["id"])] {
            let at = |reference: &str| {
                self.get(&format!("/repository/files/{file}?ref={reference}"))["content"].clone()
            };
            assert_eq!(at("topic"), at(original.as_str().unwrap()));
        }
        wait_for(30, "the rebased merge request version", || {
            let versions = self.get(&format!("{path}/versions"));
            (versions[0]["head_commit_sha"] == after["id"]
                && versions[0]["base_commit_sha"] == target["id"])
                .then_some(())
        });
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
        scope: format!("/api/v4/projects/{}", project["id"]),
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

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with two users"]
fn paired_rebase_replays_the_topic_or_reports_conflict_without_moving_refs() {
    for conflict in [false, true] {
        with_project(
            json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
            |base, owner, peer, project| {
                let client = Client {
                    base,
                    owner,
                    scope: format!("/api/v4/projects/{}", project["id"]),
                };
                let (path, source, target) = client.diverge(conflict, false);
                let endpoint = format!("{}{path}/rebase", client.scope);
                api(base, &endpoint, peer, "PUT", None, 404);
                assert_eq!(client.status(&path)["rebase_in_progress"], false);
                let case = if conflict { "conflict" } else { "clean" };
                println!("\nCE_CASE rebase.{case}-denied");
                client.enqueue(&path, true);
                if conflict {
                    let failed = client.finish(&path);
                    assert!(
                        failed["merge_error"]
                            .as_str()
                            .is_some_and(|error| error.to_lowercase().contains("rebase"))
                    );
                    assert_eq!(client.tip("topic"), source["id"]);
                    assert_eq!(client.tip("development"), target["id"]);
                } else {
                    client.verify_change(&path, &source, &target);
                }
                println!("\nCE_CASE rebase.{case}");
            },
        );
    }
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
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let client = Client {
        base: &base,
        owner: &owner,
        scope: scope.clone(),
    };
    let (path, source, target) = client.diverge(false, true);
    let peer = api(&base, "/api/v4/user", &other, "GET", None, 200);
    client.create("/members", json!({"user_id":peer["id"],"access_level":20}));
    api(
        &base,
        &format!("{scope}{path}/rebase"),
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
        scope,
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

    // Hold the same gate as a competing push while the worker is preparing.
    // Install a different source ref before releasing it. Neither the stale
    // worker nor a duplicate request may overwrite the winning update.
    let latest = advance("last.txt");
    let gate = fs::File::open(repo.join("forge-ref-publication.lock")).unwrap();
    gate.lock().unwrap();
    client.enqueue(&path, true);
    let winner = latest["id"].as_str().unwrap();
    checked(Command::new("git").current_dir(&repo).args([
        "update-ref",
        "refs/heads/topic",
        winner,
    ]));
    drop(gate);
    assert!(client.finish(&path)["merge_error"].is_string());
    assert_eq!(client.tip("topic"), winner);
    assert_eq!(client.tip("development"), winner);
    assert_eq!(pipeline_count(), 2);
}
