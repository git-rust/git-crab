use super::{Api, GitAccount, Postgres, serve, webhook_queue::Receipt};
use serde_json::{Value, json};
use std::net::TcpListener;

const ACTION: &str = "/owner/bulk/-/merge_requests/bulk_update";

fn with_project(check: impl FnOnce(Api<'_>, Api<'_>, &str, &TcpListener)) {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let receiver = TcpListener::bind("127.0.0.1:0").unwrap();
    receiver.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", receiver.local_addr().unwrap());
    let mut command = db.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let developer = GitAccount::create(&db, root.path(), &base, "developer");
    let owner = Api::new(&base, &owner);
    let developer = Api::new(&base, &developer);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"bulk","visibility":"private","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    owner.post(
        &format!("{scope}/members"),
        json!({"user_id":developer.get("/api/v4/user")["id"],"access_level":30}),
    );
    check(owner, developer, &scope, &receiver);
}

fn branch(owner: Api<'_>, scope: &str, name: &str) {
    owner.post(
        &format!("{scope}/repository/files/change"),
        json!({"branch":name,"start_branch":"main","content":name,"commit_message":name}),
    );
}

fn review(owner: Api<'_>, scope: &str, name: &str) -> (String, String) {
    branch(owner, scope, name);
    let item = owner.post(
        &format!("{scope}/merge_requests"),
        json!({"source_branch":name,"target_branch":"main","title":name}),
    );
    (
        format!("{scope}/merge_requests/{}", item["iid"]),
        item["id"].to_string(),
    )
}

fn bulk(api: Api<'_>, fields: Value, status: u16) -> String {
    api.expect("POST", ACTION, Some(json!({"update":fields})), status)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn reopen_precedes_metadata_and_failed_items_can_be_retried() {
    with_project(|owner, developer, scope, receiver| {
        let (first, one) = review(owner, scope, "first");
        let (second, two) = review(owner, scope, "second");
        let ids = format!("{one},{two}");
        let milestone = owner.post(&format!("{scope}/milestones"), json!({"title":"Launch"}));
        let notice = json!({"notice":"2 merge_requests updated"});
        let close = json!({"issuable_ids":ids,"state_event":"close"});
        bulk(developer, close.clone(), 404);
        let mut duplicate = close.clone();
        duplicate["issuable_ids"] = json!(format!("{one},{one}"));
        bulk(owner, duplicate, 404);
        for (field, invalid) in [
            ("milestone_id", json!("987654321")),
            ("assignee_ids", json!(["987654321"])),
            ("subscription_event", json!("bad")),
        ] {
            let mut input = close.clone();
            input[field] = invalid;
            bulk(owner, input, 400);
        }
        for item in [&first, &second] {
            assert_eq!(owner.get(item)["state"], "opened");
        }
        let result = bulk(owner, close, 200);
        assert_eq!(serde_json::from_str::<Value>(&result).unwrap(), notice);
        owner.expect(
            "DELETE",
            &format!("{scope}/repository/branches/second"),
            None,
            204,
        );
        let url = format!("http://{}/hooks", receiver.local_addr().unwrap());
        let hook = owner.post(
            &format!("{scope}/hooks"),
            json!({"url":url,"merge_requests_events":true,"push_events":false}),
        );
        let reopen = json!({
            "issuable_ids":ids,"state_event":"reopen","subscription_event":"unsubscribe",
            "milestone_id":milestone["id"].to_string()
        });
        bulk(owner, reopen.clone(), 422);
        let done = owner.get(&first);
        assert_eq!(done["state"], "opened");
        assert_eq!(done["milestone"]["id"], milestone["id"]);
        assert_eq!(done["subscribed"], false);
        let failed = owner.get(&second);
        assert_eq!(failed["state"], "closed");
        assert!(failed["milestone"].is_null());
        assert_eq!(failed["subscribed"], true);

        // GitCrab emits a state hook, a companion update and a metadata update.
        let mut actions = Vec::new();
        for _ in 0..3 {
            let mut receipt = Receipt::receive(receiver);
            let event: Value = serde_json::from_slice(&receipt.body).unwrap();
            receipt.respond("200 OK");
            let attrs = &event["object_attributes"];
            assert_eq!(attrs["id"], done["id"]);
            assert_eq!(attrs["state"], "opened");
            if attrs["milestone_id"].is_null() {
                actions.push(attrs["action"].as_str().unwrap().to_owned());
            } else {
                assert_eq!(attrs["action"], "update");
                assert_eq!(event["changes"]["milestone_id"]["current"], milestone["id"]);
            }
        }
        actions.sort();
        assert_eq!(actions, ["reopen", "update"]);
        owner.expect(
            "DELETE",
            &format!("{scope}/hooks/{}", hook["id"]),
            None,
            204,
        );

        branch(owner, scope, "second");
        let result = bulk(owner, reopen, 200);
        assert_eq!(serde_json::from_str::<Value>(&result).unwrap(), notice);
        for item in [&first, &second] {
            let data = owner.get(item);
            assert_eq!(data["state"], "opened");
            assert_eq!(data["milestone"]["id"], milestone["id"]);
            assert_eq!(data["subscribed"], false);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn explicit_unsubscribe_survives_assignment_and_lost_write_access() {
    with_project(|owner, developer, scope, _| {
        let (item, id) = review(owner, scope, "topic");
        let user = developer.get("/api/v4/user")["id"].clone();
        assert_eq!(developer.get(&item)["subscribed"], false);
        let input = json!({"issuable_ids":id,"subscription_event":"unsubscribe"});
        let result = bulk(developer, input, 200);
        assert_eq!(
            serde_json::from_str::<Value>(&result).unwrap(),
            json!({"notice":"1 merge_request updated"})
        );
        owner.put(&item, json!({"assignee_id":user}));
        let assigned = developer.get(&item);
        assert_eq!(assigned["assignee"]["id"], user);
        assert_eq!(assigned["subscribed"], false);
        assert_eq!(owner.get(&item)["subscribed"], true);
        owner.put(
            &format!("{scope}/members/{user}"),
            json!({"access_level":20}),
        );
        let subscribe = json!({"issuable_ids":id,"subscription_event":"subscribe"});
        bulk(developer, subscribe, 404);
        assert_eq!(developer.get(&item)["subscribed"], false);
    });
}
