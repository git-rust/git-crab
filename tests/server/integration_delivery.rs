use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve, wait_for,
    webhook_queue::Receipt,
};
use serde_json::{Value, json};
use std::{net::TcpListener, process::Command, thread, time::Duration};

fn message(receipt: &Receipt) -> Value {
    assert_eq!(
        receipt.headers["content-type"],
        "application/x-www-form-urlencoded"
    );
    let payload = url::form_urlencoded::parse(&receipt.body)
        .find(|(k, _)| k == "payload")
        .unwrap();
    serde_json::from_str(&payload.1).unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn campfire_hides_credentials_and_revokes_queued_pushes() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "campfire-owner");
    let (_app, base) = serve(postgres.forge(), root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"campfire"})),
        201,
    );
    let path = format!("/api/v4/projects/{}/integrations/campfire", project["id"]);
    let put = |body, status| api(&base, &path, &owner, "PUT", Some(body), status);
    let (status, error) = super::request(
        &base,
        &path,
        &[
            "-X",
            "PUT",
            "-H",
            &format!("@{}", owner.path().display()),
            "-H",
            "Content-Type: application/json",
            "--data",
            r#"{"subdomain":"bad.test","room":"text","token":""}"#,
        ],
    );
    assert_eq!(status, 400);
    assert_eq!(
        serde_json::from_str::<Value>(&error).unwrap()["message"],
        "Failed to update integration. {:token=>[\"can't be blank\"], :room=>[\"is not a number\"], :subdomain=>[\"is invalid\"]}"
    );
    for domain in ["1example", "example-", "x/y", "x:8080", &"a".repeat(64)] {
        put(json!({"subdomain":domain,"token":"synthetic"}), 400);
    }
    for room in ["-3", "0", "1.5"] {
        put(json!({"room":room,"token":"synthetic"}), 400);
    }
    let saved = put(
        json!({"subdomain":"Forum-two","room":12,"token":"synthetic-secret"}),
        200,
    );
    for value in [saved, api(&base, &path, &owner, "GET", None, 200)] {
        assert_eq!(value["push_events"], true);
        assert_eq!(
            value["properties"],
            json!({"subdomain":"Forum-two","room":"12"})
        );
        assert!(!value.to_string().contains("synthetic-secret"));
    }
    // Hold the scheduled event in the future so the worker never contacts
    // Campfire. The loopback test covers the actual GET and POST.
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Anqt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]))
    };
    sql("BEGIN;
         SELECT enqueue_integration_event(id,'push','{\"ref\":\"main\"}','{\"private\":true}') FROM public.forge_projects;
         UPDATE integration_deliveries SET available_at=now()+interval '1 day';
         COMMIT;");
    assert_eq!(
        sql("SELECT event_type,payload FROM integration_deliveries"),
        b"push|{\"ref\": \"main\"}\n"
    );
    api(&base, &path, &owner, "DELETE", None, 204);
    let deleted = api(&base, &path, &owner, "GET", None, 200);
    assert_eq!(deleted["active"], false);
    assert!(deleted["properties"]["room"].is_null());
    assert_eq!(sql("SELECT count(*) FROM integration_deliveries"), b"0\n");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn matrix_put_is_idempotent_and_telegram_retries_html_as_plain_text() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "bot-owner");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = postgres.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"chat-bots","initialize_with_readme":true})),
        201,
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let route = |slug: &str| format!("{scope}/integrations/{slug}");
    let configure = |slug: &str, data: Value| {
        let response = api(&base, &route(slug), &owner, "PUT", Some(data), 200);
        let saved = api(&base, &route(slug), &owner, "GET", None, 200);
        for value in [response, saved] {
            assert!(value["properties"].get("token").is_none());
            assert!(!value.to_string().contains("synthetic-secret"));
        }
    };
    let telegram = json!({"token":"123:synthetic-secret","room":"@local","thread":"42","hostname":format!("{origin}/relay/")});
    let mut invalid = telegram.clone();
    invalid["thread"] = json!("not-an-integer");
    api(&base, &route("telegram"), &owner, "PUT", Some(invalid), 400);
    configure("telegram", telegram);
    api(
        &base,
        &format!("{scope}/issues"),
        &owner,
        "POST",
        Some(json!({"title":"Untrusted <tag> & [test]"})),
        201,
    );
    let telegram_path = "/relay/bot123:synthetic-secret/sendMessage";
    let mut first = Receipt::receive_at(&listener, telegram_path);
    assert!(!first.headers.contains_key("authorization"));
    let html: Value = serde_json::from_slice(&first.body).unwrap();
    first.respond("400 Bad Request");
    assert_eq!(html["chat_id"], "@local");
    assert_eq!(html["message_thread_id"], "42");
    assert_eq!(html["parse_mode"], "HTML");
    assert!(
        html["text"]
            .as_str()
            .unwrap()
            .contains("#1 Untrusted &lt;tag&gt; &amp; [test]</a>")
    );
    let mut retry = Receipt::receive_at(&listener, telegram_path);
    let plain: Value = serde_json::from_slice(&retry.body).unwrap();
    retry.respond("200 OK");
    assert!(plain.get("parse_mode").is_none());
    assert!(
        plain["text"]
            .as_str()
            .unwrap()
            .contains("#1 Untrusted <tag> & [test] (http")
    );
    assert_eq!(plain["message_thread_id"], "42");
    api(&base, &route("telegram"), &owner, "DELETE", None, 204);

    configure(
        "matrix",
        json!({"hostname":origin,"token":"synthetic-secret","room":"!room:localhost"}),
    );
    api(
        &base,
        &format!("{scope}/repository/files/chat.txt"),
        &owner,
        "POST",
        Some(json!({"branch":"main","content":"synthetic","commit_message":"Test Matrix"})),
        201,
    );
    let bytes = wait_for(15, "the committed Matrix event", || {
        let rows = checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Anqt",
            "-c",
            "SELECT event_id,payload FROM integration_deliveries",
        ]));
        (!rows.is_empty()).then_some(rows)
    });
    let queue = String::from_utf8(bytes).unwrap();
    assert!(!queue.contains("synthetic-secret"));
    let transaction = uuid::Uuid::parse_str(queue.split_once('|').unwrap().0)
        .unwrap()
        .as_u128();
    let path =
        format!("/_matrix/client/v3/rooms/!room:localhost/send/m.room.message/{transaction}");
    let mut first = Receipt::receive_method(&listener, "PUT", &path);
    assert_eq!(first.headers["authorization"], "Bearer synthetic-secret");
    let matrix: Value = serde_json::from_slice(&first.body).unwrap();
    first.respond("503 Service Unavailable");
    assert_eq!(matrix["msgtype"], "m.notice");
    assert_eq!(matrix["format"], "org.matrix.custom.html");
    assert!(
        matrix["body"]
            .as_str()
            .unwrap()
            .contains("pushed to branch [main](")
    );
    assert!(
        matrix["formatted_body"]
            .as_str()
            .unwrap()
            .contains("rel=\"nofollow noreferrer noopener\"")
    );
    let mut retry = Receipt::receive_method(&listener, "PUT", &path);
    assert_eq!(retry.body, first.body);
    retry.respond("200 OK");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn chat_discussions_filter_labels_and_isolate_private_events_without_project_hooks() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "review-owner");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = postgres.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"chat-discussions","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let post = |route: &str, data: Value| {
        api(
            &base,
            &format!("{path}/{route}"),
            &owner,
            "POST",
            Some(data),
            201,
        )
    };
    let put = |route: &str, data: Value| {
        api(
            &base,
            &format!("{path}/{route}"),
            &owner,
            "PUT",
            Some(data),
            200,
        )
    };
    let settings = |private: bool, labels: &str, behavior: &str| {
        put(
            "integrations/mattermost",
            json!({
                "webhook":format!("{origin}/hooks"),"push_events":false,"pipeline_events":false,
                "issues_events":true,"note_events":true,"merge_requests_events":true,
                "confidential_issues_events":private,"confidential_note_events":private,
                "issue_channel":"issues","confidential_issue_channel":"private-issues",
                "note_channel":"comments","confidential_note_channel":"private-comments",
                "merge_request_channel":"reviews","labels_to_be_notified":labels,
                "labels_to_be_notified_behavior":behavior
            }),
        )
    };
    let receive = |channel: &str, summary: &str, status: &str| {
        let mut receipt = Receipt::receive(&listener);
        let body = message(&receipt);
        receipt.respond(status);
        assert_eq!(body["channel"], channel, "{body}");
        assert!(body["text"].as_str().unwrap().contains(summary), "{body}");
        body
    };
    let issue = |title: &str, labels: &str, private: bool| {
        let item = post(
            "issues",
            json!({"title":title,"labels":labels,"confidential":private,
                                    "description":"first <line> & details"}),
        );
        format!("issues/{}", item["iid"])
    };
    let comment = |route: &str, text: &str, internal: bool| {
        post(
            &format!("{route}/notes"),
            json!({"body":text,"internal":internal}),
        )
    };
    settings(true, "~alpha, ~beta", "match_all");
    let unrelated = issue("Only one label", "alpha", false);
    comment(&unrelated, "Parent labels do not match", false);
    let regular = issue("Public [issue]", "alpha,beta", false);
    let opened = receive("issues", "Public issue> opened by", "200 OK");
    assert_eq!(
        opened["attachments"][0]["text"],
        "first &lt;line&gt; &amp; details"
    );
    put(&regular, json!({"title":"Edited title"}));
    comment(&regular, "A <comment>", false);
    let note = receive("comments", "commented on issue #", "200 OK");
    assert_eq!(note["attachments"][0]["text"], "A &lt;comment&gt;");
    assert!(!note.to_string().contains("details"));
    comment(&regular, "Internal comment", true);
    let internal = receive("private-comments", "commented on issue #", "200 OK");
    assert_eq!(internal["attachments"][0]["text"], "Internal comment");
    let confidential = issue("Private issue", "alpha,beta", true);
    receive("private-issues", "Private issue> opened by", "200 OK");
    comment(&confidential, "Private comment", false);
    receive("private-comments", "commented on issue #", "200 OK");

    // Disabling private events must not route them to the ordinary channels.
    settings(false, "~alpha, ~beta", "match_any");
    comment(&regular, "Private again", true);
    comment(&confidential, "Private parent", false);
    issue("Not subscribed", "alpha", true);
    put(&unrelated, json!({"state_event":"close"}));
    let closed = receive("issues", "Only one label> closed by", "200 OK");
    assert_eq!(closed["attachments"], json!([]));

    // Reclassifying the issue invalidates even the already scheduled public retry.
    comment(&regular, "Previous public content", false);
    receive("comments", "commented on issue #", "429 Too Many Requests");
    let pending = || {
        checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Anqt",
            "-c",
            "SELECT attempts FROM integration_deliveries",
        ]))
    };
    wait_for(5, "a scheduled note retry", || {
        (pending() == b"1\n").then_some(())
    });
    put(&regular, json!({"confidential":true}));
    assert!(pending().is_empty());

    settings(false, "", "match_any");
    post(
        "repository/files/topic.txt",
        json!({"branch":"topic","start_branch":"main",
         "content":"synthetic","commit_message":"Create topic"}),
    );
    let mr = post(
        "merge_requests",
        json!({"source_branch":"topic","target_branch":"main",
                                    "title":"Review [example]"}),
    );
    let opened = receive("reviews", "opened merge request", "200 OK");
    assert!(
        opened["text"]
            .as_str()
            .unwrap()
            .contains("*Review example*")
    );
    let review = format!("merge_requests/{}", mr["iid"]);
    put(&review, json!({"title":"Edited review"}));
    post(&format!("{review}/notes"), json!({"body":"Review comment"}));
    receive("comments", "commented on merge request !", "200 OK");
    put(&review, json!({"state_event":"close"}));
    receive("reviews", "closed merge request", "200 OK");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn chat_delivery_filters_pushes_retries_one_channel_and_revokes_pending_pipeline() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "chat-owner");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let mut command = postgres.forge();
    command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
    let (_app, base) = serve(command, root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"chat-notifications","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let settings = format!("{path}/integrations/mattermost");
    api(
        &base,
        &settings,
        &owner,
        "PUT",
        Some(json!({
            "webhook":format!("{origin}/hooks"), "username":"Sender",
            "push_events":true, "pipeline_events":true, "branches_to_be_notified":"default",
            "notify_only_when_pipeline_status_changes":true, "notify_only_broken_pipelines":true,
            "channel":"default", "push_channel":"one, two, one", "pipeline_channel":"builds",
        })),
        200,
    );
    let file = |name: &str, branch: &str, start: Option<&str>| {
        api(
            &base,
            &format!("{path}/repository/files/{name}"),
            &owner,
            "POST",
            Some(json!({
                "branch":branch, "start_branch":start, "content":"synthetic file",
                "commit_message":"<title> [bad] | hi\n\nsensitive body"
            })),
            201,
        )
    };
    file("topic.txt", "topic", Some("main"));
    file("main.txt", "main", None);
    let mut first = Receipt::receive(&listener);
    let push = message(&first);
    assert_eq!(push["username"], "Sender");
    assert_eq!(push["channel"], "one");
    assert_eq!(push["text"], push["fallback"]);
    let text = push["text"].as_str().unwrap();
    assert!(
        text.contains("pushed to branch") && text.contains("/-/commits/main|main>"),
        "{text}"
    );
    let changes = push["attachments"][0]["text"].as_str().unwrap();
    assert!(changes.contains(">: title bad  hi - "), "{changes}");
    assert!(!changes.contains("sensitive body"));
    assert!(!first.headers.contains_key("x-gitlab-token"));
    first.respond("503 Service Unavailable");
    let mut retry = Receipt::receive(&listener);
    assert_eq!(
        first.headers["idempotency-key"],
        retry.headers["idempotency-key"]
    );
    assert_eq!(first.body, retry.body);
    retry.respond("200 OK");
    let mut second = Receipt::receive(&listener);
    assert_eq!(message(&second)["channel"], "two");
    assert_ne!(
        first.headers["idempotency-key"],
        second.headers["idempotency-key"]
    );
    second.respond("204 No Content");

    let tip = api(
        &base,
        &format!("{path}/repository/commits/main"),
        &owner,
        "GET",
        None,
        200,
    );
    let url = format!("{path}/statuses/{}", tip["id"].as_str().unwrap());
    // A retry can turn the same pipeline from passing to broken.
    for state in ["running", "success", "running", "failed"] {
        api(
            &base,
            &url,
            &owner,
            "POST",
            Some(json!({"name":"check","ref":"main","state":state})),
            201,
        );
    }
    let mut failed = Receipt::receive(&listener);
    let pipeline = message(&failed);
    assert_eq!(pipeline["channel"], "builds");
    assert_eq!(pipeline["attachments"][0]["color"], "danger");
    let fallback = pipeline["fallback"].as_str().unwrap();
    assert!(
        fallback.contains("/-/pipelines/") && fallback.contains("has failed"),
        "{fallback}"
    );
    failed.respond("429 Too Many Requests");
    let pending = || {
        checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Anqt",
            "-c",
            "SELECT attempts FROM integration_deliveries",
        ]))
    };
    wait_for(5, "a scheduled pipeline retry", || {
        (pending() == b"1\n").then_some(())
    });
    api(&base, &settings, &owner, "DELETE", None, 204);
    assert!(pending().is_empty());
    file("later.txt", "main", None);
    thread::sleep(Duration::from_millis(2300));
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );

    for slug in ["webex-teams", "unify-circuit"] {
        api(
            &base,
            &format!("{path}/integrations/{slug}"),
            &owner,
            "PUT",
            Some(json!({"webhook":format!("{origin}/hooks"), "push_events":true})),
            200,
        );
    }
    file("markdown.txt", "main", None);
    let mut messages = [Value::Null, Value::Null];
    for _ in 0..2 {
        let mut receipt = Receipt::receive(&listener);
        assert_eq!(receipt.headers["content-type"], "application/json");
        let body: Value = serde_json::from_slice(&receipt.body).unwrap();
        let index = usize::from(body["markdown"] == true);
        messages[index] = body;
        receipt.respond("204 No Content");
    }
    let [webex, circuit] = messages;
    assert!(
        webex["markdown"]
            .as_str()
            .unwrap()
            .contains("pushed to branch [main](")
    );
    assert_eq!(circuit["subject"], "chat-owner / chat-notifications");
    assert_eq!(circuit["text"], webex["markdown"]);
}
