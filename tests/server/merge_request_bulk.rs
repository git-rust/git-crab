use super::{
    Api, GitAccount, Postgres, serve, wait_for,
    webhook_queue::{Receipt, queue_state},
};
use serde_json::{Value, json};
use std::{net::TcpListener, thread};

const ACTION: &str = "/owner/bulk/-/merge_requests/bulk_update";

fn with_project(check: impl FnOnce(Api<'_>, Api<'_>, &str, &TcpListener, &Postgres)) {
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
    check(owner, developer, &scope, &receiver, &db);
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
    with_project(|owner, developer, scope, receiver, db| {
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
        let mut missing = reopen.clone();
        missing["issuable_ids"] = json!(two);
        bulk(owner, missing, 422);
        assert_eq!(queue_state(db), "0|0");

        // The worker locks the hook until our reply. The metadata transaction
        // can need that same hook before the bulk HTTP request returns.
        let events: [Value; 3] = thread::scope(|scope| {
            let deliveries = scope.spawn(|| {
                std::array::from_fn(|_| {
                    let mut receipt = Receipt::receive(receiver);
                    receipt.respond("200 OK");
                    assert_eq!(receipt.headers["x-gitlab-event"], "Merge Request Hook");
                    serde_json::from_slice(&receipt.body).unwrap()
                })
            });
            bulk(owner, reopen.clone(), 422);
            deliveries.join().unwrap()
        });
        let done = owner.get(&first);
        assert_eq!(done["state"], "opened");
        assert_eq!(done["milestone"]["id"], milestone["id"]);
        assert_eq!(done["subscribed"], false);
        let failed = owner.get(&second);
        assert_eq!(failed["state"], "closed");
        assert!(failed["milestone"].is_null());
        assert_eq!(failed["subscribed"], true);

        // GitCrab serializes deliveries per hook. The state event and its
        // companion update must both precede the milestone change.
        for (event, action) in events.iter().zip(["reopen", "update", "update"]) {
            let attrs = &event["object_attributes"];
            assert_eq!(attrs["id"], done["id"]);
            assert_eq!(attrs["state"], "opened");
            assert_eq!(attrs["action"], action);
        }
        for event in &events[..2] {
            assert_eq!(
                event["object_attributes"].get("milestone_id"),
                Some(&Value::Null)
            );
            assert!(event["changes"].get("milestone_id").is_none());
            assert_eq!(
                event["changes"]["state_id"],
                json!({"previous":2,"current":1})
            );
        }
        assert_eq!(
            events[2]["object_attributes"]["milestone_id"],
            milestone["id"]
        );
        assert!(events[2]["changes"].get("state_id").is_none());
        assert_eq!(
            events[2]["changes"]["milestone_id"],
            json!({"previous":null,"current":milestone["id"]})
        );
        wait_for(5, "only the successful edit's three deliveries", || {
            (queue_state(db) == "0|3").then_some(())
        });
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
    with_project(|owner, developer, scope, _, _| {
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
