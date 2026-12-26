use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve, wait_for,
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use hmac::{Hmac, KeyInit, Mac};
use serde_json::{Value, json};
use sha2_hmac::Sha256;
use std::{
    collections::BTreeMap,
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    process::Command,
    thread,
    time::Duration,
};

pub(super) struct Receipt {
    stream: TcpStream,
    pub(super) headers: BTreeMap<String, String>,
    pub(super) body: Vec<u8>,
}

impl Receipt {
    pub(super) fn receive(listener: &TcpListener) -> Self {
        Self::receive_at(listener, "/hooks")
    }

    pub(super) fn receive_at(listener: &TcpListener, path: &str) -> Self {
        Self::receive_method(listener, "POST", path)
    }

    pub(super) fn receive_method(listener: &TcpListener, method: &str, path: &str) -> Self {
        let (stream, _) = wait_for(15, "the webhook receiver", || listener.accept().ok());
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut reader = BufReader::new(&stream);
        let mut request = String::new();
        reader.read_line(&mut request).unwrap();
        assert_eq!(request, format!("{method} {path} HTTP/1.1\r\n"));
        let mut headers = BTreeMap::new();
        loop {
            let mut line = String::new();
            assert_ne!(reader.read_line(&mut line).unwrap(), 0);
            if line == "\r\n" {
                break;
            }
            let (name, value) = line.split_once(':').unwrap();
            headers.insert(name.to_ascii_lowercase(), value.trim().to_owned());
        }
        let length = if matches!(method, "GET" | "HEAD") {
            assert!(!headers.contains_key("content-length"));
            assert!(!headers.contains_key("transfer-encoding"));
            0
        } else {
            headers["content-length"].parse().unwrap()
        };
        let mut body = vec![0; length];
        reader.read_exact(&mut body).unwrap();
        Self {
            stream,
            headers,
            body,
        }
    }

    pub(super) fn respond_json(&mut self, data: &Value) {
        let body = data.to_string();
        write!(self.stream,"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len()).unwrap();
    }

    pub(super) fn respond(&mut self, status: &str) {
        write!(
            self.stream,
            "HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
    }

    fn verify(&self, signing_key: &[u8; 32]) {
        let key = &self.headers["webhook-id"];
        assert_eq!(&self.headers["idempotency-key"], key);
        assert_eq!(self.headers["x-gitlab-event"], "Issue Hook");
        let mut mac = Hmac::<Sha256>::new_from_slice(signing_key).unwrap();
        mac.update(format!("{key}.{}.", self.headers["webhook-timestamp"]).as_bytes());
        mac.update(&self.body);
        assert_eq!(
            self.headers["webhook-signature"],
            format!("v1,{}", STANDARD.encode(mac.finalize().into_bytes()))
        );
    }
}

pub(super) fn queue_state(postgres: &Postgres) -> String {
    let bytes = checked(Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-Anqt",
        "-c",
        "SELECT (SELECT count(*) FROM pipeline_webhook_deliveries),
                (SELECT count(*) FROM project_webhook_events)",
    ]));
    String::from_utf8(bytes).unwrap().trim().to_owned()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_events_follow_lifecycle_and_source_revision() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "hook-owner");
    let developer = auth_for(&postgres, "hook-developer");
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
        Some(json!({"name":"mr-hook","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let member = api(&base, "/api/v4/user", &developer, "GET", None, 200);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":member["id"],"access_level":30})),
        201,
    );
    api(
        &base,
        &format!("{path}/hooks"),
        &owner,
        "POST",
        Some(json!({
            "url":format!("{origin}/hooks"),"merge_requests_events":true,"push_events":true,
            "branch_filter_strategy":"wildcard","push_events_branch_filter":"releases/*",
        })),
        201,
    );
    let publish = |file: &str, start_branch: Option<&str>| {
        api(
            &base,
            &format!("{path}/repository/files/{file}"),
            &owner,
            "POST",
            Some(json!({
                "branch":"topic","start_branch":start_branch,"content":"synthetic file","commit_message":format!("Add {file}"),
            })),
            201,
        );
        api(
            &base,
            &format!("{path}/repository/branches/topic"),
            &owner,
            "GET",
            None,
            200,
        )["commit"]["id"]
            .clone()
    };
    let first = publish("first.txt", Some("main"));
    let mr = api(
        &base,
        &format!("{path}/merge_requests"),
        &owner,
        "POST",
        Some(json!({
            "source_branch":"topic","target_branch":"main","title":"Synthetic change",
        })),
        201,
    );
    let mr_path = format!("{path}/merge_requests/{}", mr["iid"]);
    let observe = |action: &str, state: &str| {
        let mut receipt = Receipt::receive(&listener);
        assert_eq!(receipt.headers["x-gitlab-event"], "Merge Request Hook");
        let body: Value = serde_json::from_slice(&receipt.body).unwrap();
        let attrs = &body["object_attributes"];
        assert_eq!(body["object_kind"], "merge_request");
        assert_eq!(body["event_type"], "merge_request");
        assert_eq!(
            body["project"]["path_with_namespace"],
            project["path_with_namespace"]
        );
        assert_eq!(attrs["id"], mr["id"]);
        assert_eq!(attrs["iid"], mr["iid"]);
        assert_eq!(attrs["action"], action);
        assert_eq!(attrs["state"], state);
        assert_eq!(attrs["system"], false);
        receipt.respond("200 OK");
        body
    };
    assert_eq!(
        observe("open", "opened")["object_attributes"]["last_commit"]["id"],
        first
    );
    api(
        &base,
        &mr_path,
        &owner,
        "PUT",
        Some(json!({"title":"Synthetic edit"})),
        200,
    );
    let updated = observe("update", "opened");
    assert_eq!(
        updated["changes"]["title"],
        json!({"previous":"Synthetic change","current":"Synthetic edit"})
    );
    for (state_event, state) in [("close", "closed"), ("reopen", "opened")] {
        api(
            &base,
            &mr_path,
            &owner,
            "PUT",
            Some(json!({"state_event":state_event})),
            200,
        );
        let changed = observe(state_event, state);
        assert_eq!(
            changed["object_attributes"]["last_edited_by_id"],
            updated["object_attributes"]["last_edited_by_id"]
        );
        assert_eq!(
            observe("update", state)["changes"]["state_id"],
            changed["changes"]["state_id"]
        );
    }
    for (endpoint, action) in [("approve", "approved"), ("unapprove", "unapproved")] {
        api(
            &base,
            &format!("{mr_path}/{endpoint}"),
            &developer,
            "POST",
            Some(json!({"sha":first})),
            201,
        );
        let changed = observe("update", "opened");
        assert_eq!(
            changed["changes"]["reviewers"]["current"][0]["state"],
            action
        );
        let voted = observe(action, "opened");
        assert_eq!(voted["user"]["id"], member["id"]);
        assert_eq!(
            voted["object_attributes"]["reviewer_ids"],
            json!([member["id"]])
        );
    }
    let second = publish("second.txt", None);
    let pushed = &observe("update", "opened")["object_attributes"];
    assert_eq!(pushed["oldrev"], first);
    assert_eq!(pushed["last_commit"]["id"], second);
    let merged = api(
        &base,
        &format!("{mr_path}/merge"),
        &owner,
        "PUT",
        Some(json!({"sha":second})),
        200,
    );
    let hook = observe("merge", "merged");
    assert_eq!(
        hook["object_attributes"]["merge_commit_sha"],
        merged["merge_commit_sha"]
    );
    assert_eq!(
        hook["changes"]["state_id"],
        json!({"previous":1,"current":3})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn replays_uncommitted_delivery_once_and_resends_recorded_http_failure_on_request() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "hook-owner");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let start = |public_url: &str| {
        let mut command = postgres.forge();
        command
            .env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin)
            .env("FORGE_PUBLIC_URL", public_url);
        serve(command, root)
    };
    let (app, base) = start("http://forge.example.test");
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"queue-rehearsal","initialize_with_readme":true})),
        201,
    );
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    let signing_key = rand::random::<[u8; 32]>();
    let hook = api(
        &base,
        &format!("{project_path}/hooks"),
        &owner,
        "POST",
        Some(json!({
            "url": format!("{origin}/hooks"), "issues_events": true, "push_events": false,
            "signing_token": format!("whsec_{}", STANDARD.encode(signing_key)),
        })),
        201,
    );
    let journal = format!("{project_path}/hooks/{}/events", hook["id"]);
    api(
        &base,
        &format!("{project_path}/issues"),
        &owner,
        "POST",
        Some(json!({"title":"Synthetic issue"})),
        201,
    );
    let first = Receipt::receive(&listener);
    first.verify(&signing_key);
    // The receiver accepted the complete request while the sender still waits for the response.
    assert_eq!(queue_state(&postgres), "1|0");
    drop(app);
    drop(first.stream);

    let (_app, base) = start("http://restored.example.test");
    let mut replay = Receipt::receive(&listener);
    replay.verify(&signing_key);
    assert_eq!(
        first.headers["x-gitlab-instance"],
        "http://forge.example.test"
    );
    assert_eq!(
        replay.headers["x-gitlab-instance"],
        "http://restored.example.test"
    );
    assert_eq!(first.body, replay.body);
    assert_eq!(first.headers["webhook-id"], replay.headers["webhook-id"]);
    assert_ne!(
        first.headers["x-gitlab-webhook-uuid"],
        replay.headers["x-gitlab-webhook-uuid"]
    );
    replay.respond("503 Service Unavailable");
    wait_for(5, "the recorded 503 and empty queue", || {
        (queue_state(&postgres) == "0|1").then_some(())
    });
    let [failed]: [Value; 1] =
        serde_json::from_value(api(&base, &journal, &owner, "GET", None, 200)).unwrap();
    assert_eq!(failed["response_status"], "503");

    let resend = format!("{journal}/{}/resend", failed["id"]);
    thread::scope(|scope| {
        let destination = scope.spawn(|| {
            let mut delivery = Receipt::receive(&listener);
            delivery.verify(&signing_key);
            assert_eq!(delivery.headers["webhook-id"], replay.headers["webhook-id"]);
            assert_eq!(delivery.body, replay.body);
            delivery.respond("200 OK");
        });
        assert_eq!(
            api(&base, &resend, &owner, "POST", None, 201)["response_status"],
            200
        );
        destination.join().unwrap();
    });
    assert_eq!(queue_state(&postgres), "0|2");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn note_hooks_keep_internal_and_confidential_issue_comments_private() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "note-hook-owner");
    let listener = || {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        (listener, origin)
    };
    let (ordinary, ordinary_origin) = listener();
    let (private, private_origin) = listener();
    let mut command = postgres.forge();
    command.env(
        "FORGE_WEBHOOK_LOCAL_ORIGINS",
        format!("{ordinary_origin},{private_origin}"),
    );
    let (_app, base) = serve(command, root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"note-hook-privacy"})),
        201,
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    for (origin, flag) in [
        (&ordinary_origin, "note_events"),
        (&private_origin, "confidential_note_events"),
    ] {
        let mut settings = json!({"url":format!("{origin}/hooks"),"push_events":false});
        settings[flag] = json!(true);
        api(
            &base,
            &format!("{project}/hooks"),
            &owner,
            "POST",
            Some(settings),
            201,
        );
    }
    let issue = |confidential| {
        let created = api(
            &base,
            &format!("{project}/issues"),
            &owner,
            "POST",
            Some(json!({"title":"Synthetic issue","confidential":confidential})),
            201,
        );
        format!("{project}/issues/{}", created["iid"])
    };
    let public_issue = issue(false);
    let confidential_issue = issue(true);
    api(
        &base,
        &public_issue,
        &owner,
        "PUT",
        Some(json!({"state_event":"close"})),
        200,
    );
    for (target, receiver, header, body, internal) in [
        (
            &public_issue,
            &ordinary,
            "Note Hook",
            "Public note on closed issue",
            false,
        ),
        (
            &public_issue,
            &private,
            "Confidential Note Hook",
            "Internal note",
            true,
        ),
        (
            &confidential_issue,
            &private,
            "Confidential Note Hook",
            "Confidential issue note",
            false,
        ),
    ] {
        let note = api(
            &base,
            &format!("{target}/notes"),
            &owner,
            "POST",
            Some(json!({"body":body,"internal":internal})),
            201,
        );
        let mut receipt = Receipt::receive(receiver);
        assert_eq!(receipt.headers["x-gitlab-event"], header);
        let payload: Value = serde_json::from_slice(&receipt.body).unwrap();
        assert_eq!(payload["object_attributes"]["id"], note["id"]);
        assert_eq!(payload["object_attributes"]["note"], body);
        assert_eq!(payload["object_attributes"]["internal"], internal);
        if header == "Note Hook" {
            assert_eq!(payload["issue"]["state"], "closed");
        }
        receipt.respond("200 OK");
    }
    wait_for(15, "all note webhook deliveries to finish", || {
        queue_state(&postgres).starts_with("0|").then_some(())
    });
    assert_eq!(
        ordinary.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    assert_eq!(
        private.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}
