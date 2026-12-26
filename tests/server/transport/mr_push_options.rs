use super::{git_ssh, revision};
use crate::{Api, GitAccount, Postgres, checked, serve, serve_with_args};
use serde_json::{Value, json};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn persists_merge_requests_created_and_modified_by_real_git_push_options() {
    let temp = tempfile::Builder::new()
        .prefix("forge-mr-push-options-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, writer] =
        ["owner", "writer"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"options","initialize_with_readme":true}),
    );
    api.expect(
        "PUT",
        "/api/projects/owner/options/members/writer",
        Some(json!({"role":"writer"})),
        204,
    );
    let key = git_ssh::SshKey::register(root, "writer", Api::new(&base, &writer));
    let (_, known_hosts) = git_ssh::listen_info(root);
    let http = project["http_url_to_repo"].as_str().unwrap();
    let ssh = project["ssh_url_to_repo"].as_str().unwrap();
    let work = root.join("checkout");
    checked(owner.git(root).args(["clone", http]).arg(&work));

    let commit = |message| {
        fs::write(work.join("change"), message).unwrap();
        checked(owner.git(&work).args(["add", "change"]));
        checked(owner.git(&work).args(["commit", "-m", message]));
        revision(&owner, &work, "HEAD")
    };
    let push = |mut command: Command, remote, reference, options: &[&str]| {
        command.arg("push");
        for option in options {
            command.args(["-o", option]);
        }
        checked(command.args([remote, reference]));
    };
    let push_http = |account: &GitAccount, reference, options: &[&str]| {
        push(account.git(&work), http, reference, options);
    };
    let push_ssh = |reference, options: &[&str]| {
        push(
            key.git(&writer, &work, &known_hosts),
            ssh,
            reference,
            options,
        );
    };

    let first = commit("Add option coverage");
    push_http(
        &writer,
        "HEAD:topic",
        &[
            "merge_request.create",
            "merge_request.title=Reviewed over HTTP",
            "merge_request.label=Backend",
            "merge_request.label=Issue triage",
            r"merge_request.description=First\nSecond",
            "merge_request.remove_source_branch",
        ],
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let merge_requests = format!("{scope}/merge_requests");
    let initial = api.get(&merge_requests);
    let [mr] = initial.as_array().unwrap().as_slice() else {
        panic!("expected exactly one merge request, found {initial}");
    };
    assert_eq!(mr["author"]["username"], "writer");
    assert_eq!(mr["description"], "First\nSecond");
    assert_eq!(mr["title"], "Reviewed over HTTP");
    assert_eq!(mr["target_branch"], "main");
    assert_labels(mr, ["Backend", "Issue triage"]);
    assert_eq!(mr["assignee"]["username"], "writer");
    let details = format!("{merge_requests}/{}", mr["iid"]);
    assert_eq!(api.get(&details)["detailed_merge_status"], "mergeable");
    api.put(&details, json!({"title":"Draft: Check state"}));
    assert_eq!(api.get(&details)["detailed_merge_status"], "draft_status");
    api.put(&details, json!({"title":"Reviewed over HTTP"}));

    let second = commit("Update review from SSH");
    push_ssh(
        "HEAD:topic",
        &[
            "mr.title=Updated over SSH",
            "mr.unlabel=Backend",
            "mr.label=Ready",
        ],
    );
    let updated = api.get(&merge_requests);
    assert_eq!(updated[0]["iid"], mr["iid"]);
    assert_eq!(updated[0]["title"], "Updated over SSH");
    assert_eq!(updated[0]["description"], "First\nSecond");
    assert_labels(&updated[0], ["Issue triage", "Ready"]);

    let third = commit("Request a missing target");
    push_http(
        &writer,
        "HEAD:topic",
        &[
            "merge_request.target=absent",
            "merge_request.title=Invalid edit",
        ],
    );
    assert_eq!(api.get(&merge_requests)[0]["title"], updated[0]["title"]);
    assert_eq!(
        api.get(&format!("{scope}/repository/branches/topic"))["commit"]["id"],
        third,
    );
    assert_ne!(first, second);
    assert_ne!(second, third);

    api.post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"owner-topic","ref":"main"}),
    );
    commit("Owned review");
    push_http(
        &owner,
        "HEAD:owner-topic",
        &["mr.create", "mr.title=Owner review"],
    );
    let rows = api.get(&merge_requests);
    let owner_review = by_title(&rows, "Owner review");
    assert_eq!(owner_review.get("description"), Some(&Value::Null));
    let path = format!("{merge_requests}/{}", owner_review["iid"]);
    commit("Developer push");
    push_ssh("HEAD:owner-topic", &["mr.title=Unauthorized edit"]);
    let unchanged = api.get(&path);
    assert_eq!(unchanged["title"], "Owner review");
    assert_eq!(unchanged.get("description"), Some(&Value::Null));

    // Replay a recorded push after shutdown to model a lost filesystem acknowledgement.
    let query = format!(
        "SELECT json_build_object('project_id',project_id,'id',receipt,'actor',actor,'at',created_at,\
         'branch',branch,'default',false,'before',old_oid,'after',new_oid,'base',old_oid) \
         FROM push_events WHERE branch='topic' AND new_oid='{second}'"
    );
    let raw = checked(Command::new("psql").args([
        "-XAt",
        postgres.dsn.as_str(),
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        &query,
    ]));
    let mut replay: Value = serde_json::from_slice(&raw).unwrap();
    let project_id = replay
        .as_object_mut()
        .unwrap()
        .remove("project_id")
        .unwrap();
    replay["merge_request"] = json!({
        "create":true,"title":"Replayed stale title","description":null,"target":null,
        "target_project":null,"draft":null,"remove_source_branch":null,"squash":null,"labels":[],"unlabel":[],
    });
    let pending = root
        .join("repos")
        .join(format!("{}.git", project_id.as_str().unwrap()))
        .join("forge-pending-pushes")
        .join(replay["id"].as_str().unwrap());
    assert!(!pending.exists());
    drop(app);
    fs::write(&pending, serde_json::to_vec(&replay).unwrap()).unwrap();

    let (_app, restarted_base) = serve(postgres.forge(), root);
    assert!(!pending.exists());
    let api = Api::new(&restarted_base, &owner);
    let rows = api.get(&merge_requests);
    assert_eq!(rows.as_array().unwrap().len(), 2);
    assert_eq!(by_title(&rows, "Updated over SSH")["iid"], mr["iid"]);
    assert_eq!(api.get(&path).get("description"), Some(&Value::Null));
    let edited = api.put(&path, json!({"description":""}));
    assert_eq!(edited["description"], "");
    let peer = Api::new(&restarted_base, &writer);
    assert_eq!(peer.get(&path)["description"], "");
}

fn assert_labels(merge_request: &Value, expected: [&str; 2]) {
    let mut labels: Vec<_> = merge_request["labels"]
        .as_array()
        .unwrap()
        .iter()
        .map(|label| label.as_str().unwrap())
        .collect();
    labels.sort_unstable();
    assert_eq!(labels, expected);
}

fn by_title<'a>(rows: &'a Value, title: &str) -> &'a Value {
    rows.as_array()
        .unwrap()
        .iter()
        .find(|row| row["title"] == title)
        .unwrap()
}
