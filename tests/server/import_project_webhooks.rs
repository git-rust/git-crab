use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve, wait_for,
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use hmac::{Hmac, KeyInit, Mac};
use serde_json::{Value, json};
use sha2_hmac::Sha256;
use std::{
    collections::BTreeMap,
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    process::{Command, Output, Stdio},
    thread,
    time::Duration,
};

fn invoke(command: &mut Command, input: &Value) -> Output {
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    serde_json::to_writer(child.stdin.take().unwrap(), input).unwrap();
    child.wait_with_output().unwrap()
}

fn observation(command: &mut Command, input: &Value) -> Value {
    let output = invoke(command, input);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let mut results: Vec<Value> = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(results.len(), 1);
    results.pop().unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_scoped_webhook_and_preserves_delivery_and_local_changes() {
    let sandbox = tempfile::tempdir().unwrap();
    let root = sandbox.path();
    let postgres = Postgres::start(root);
    let owner = auth_for(&postgres, "webhook-owner");
    let (app, base) = serve(postgres.forge(), root);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({
            "name": "migration-hook", "initialize_with_readme": true, "visibility": "private",
        })),
        201,
    );
    drop(app);

    let receiver = TcpListener::bind("127.0.0.1:0").unwrap();
    let origin = format!("http://{}", receiver.local_addr().unwrap());
    let url = format!("{origin}/receiver");
    let source_url = "https://webhook.example.invalid/migration";
    let source = root.join("hook.ndjson");
    let mut snapshot = json!({
        "id": 27, "project_id": 9, "url": source_url, "name": "Migration fixture", "description": null,
        "created_at": "2026-01-02T03:04:05.000Z", "alert_status": "executable", "disabled_until": null,
        "url_variables": [], "custom_headers": [], "custom_webhook_template": null,
        "push_events_branch_filter": "release/*", "branch_filter_strategy": "wildcard", "push_events": true,
        "confidential_note_events": null,
        "token_present": true, "signing_token_present": true, "enable_ssl_verification": false,
        "pipeline_events": true, "job_events": false, "deployment_events": true,
        "issues_events": true, "confidential_issues_events": false,
    });
    let write = |snapshot: &Value| fs::write(&source, format!("{snapshot}\n")).unwrap();
    write(&snapshot);
    let token = "fixture-generated-auth";
    let signing = rand::random::<[u8; 32]>();
    let mut mapping = json!([{
        "id": 27, "source_url": source_url, "target_url": &url, "token": token,
        "signing_token": format!("whsec_{}", STANDARD.encode(signing)),
    }]);
    let cli = || {
        let mut command = postgres.forge();
        command
            .args([
                "import-project-webhooks",
                "--owner",
                "webhook-owner",
                "--name",
                "migration-hook",
                "--source-project",
                "9",
                "--source-instance",
                "webhook-fixture",
                "--source",
            ])
            .arg(&source)
            .arg("--repos")
            .arg(root.join("repos"));
        command
    };
    let authorized = || {
        let mut command = cli();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
        command
    };
    let denied = invoke(cli().env_remove("FORGE_WEBHOOK_LOCAL_ORIGINS"), &mapping);
    assert!(!denied.status.success());
    assert!(!String::from_utf8_lossy(&denied.stderr).contains(token));
    snapshot["wiki_page_events"] = json!(true);
    write(&snapshot);
    assert!(!invoke(&mut authorized(), &mapping).status.success());
    snapshot.as_object_mut().unwrap().remove("wiki_page_events");
    write(&snapshot);
    mapping[0]["source_url"] = json!("https://webhook.example.invalid/other-project");
    assert!(!invoke(&mut authorized(), &mapping).status.success());
    mapping[0]["source_url"] = json!(source_url);
    let imported = observation(&mut authorized(), &mapping);
    let id = imported["target_id"].as_i64().unwrap();
    assert_eq!(
        imported,
        json!({"source_id":27, "target_id":id, "action":"created"})
    );
    assert_eq!(
        observation(&mut authorized(), &mapping),
        json!({"source_id":27, "target_id":id, "action":"matched"})
    );

    receiver.set_nonblocking(true).unwrap();
    let inbound = thread::spawn(move || {
        let (mut stream, _) = wait_for(30, "the imported webhook", || receiver.accept().ok());
        stream
            .set_read_timeout(Some(Duration::from_secs(8)))
            .unwrap();
        let mut reader = BufReader::new(&stream);
        let mut lines = reader.by_ref().lines();
        assert_eq!(lines.next().unwrap().unwrap(), "POST /receiver HTTP/1.1");
        let headers: BTreeMap<_, _> = lines
            .map(|line| line.unwrap())
            .take_while(|line| !line.is_empty())
            .map(|line| {
                let (name, value) = line.split_once(':').unwrap();
                (name.to_ascii_lowercase(), value.trim().to_owned())
            })
            .collect();
        let mut body = vec![0; headers["content-length"].parse().unwrap()];
        reader.read_exact(&mut body).unwrap();
        stream
            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            .unwrap();
        (headers, body)
    });
    let app = || {
        let mut command = postgres.forge();
        command.env("FORGE_WEBHOOK_LOCAL_ORIGINS", &origin);
        serve(command, root)
    };
    let (server, base) = app();
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    let hooks = format!("{project_path}/hooks");
    let [hook]: [Value; 1] =
        serde_json::from_value(api(&base, &hooks, &owner, "GET", None, 200)).unwrap();
    assert_eq!(hook["id"], id);
    assert_eq!(hook["url"], url);
    for field in [
        "name",
        "created_at",
        "pipeline_events",
        "job_events",
        "deployment_events",
        "issues_events",
        "confidential_issues_events",
        "push_events",
        "push_events_branch_filter",
        "branch_filter_strategy",
        "enable_ssl_verification",
        "token_present",
        "signing_token_present",
    ] {
        assert_eq!(hook[field], snapshot[field], "{field}");
    }
    assert!(hook.get("token").is_none() && hook.get("signing_token").is_none());
    api(
        &base,
        &format!("{project_path}/issues"),
        &owner,
        "POST",
        Some(json!({"title":"Delivery proof"})),
        201,
    );
    let (headers, body) = inbound.join().unwrap();
    assert_eq!(headers["x-gitlab-event"], "Issue Hook");
    assert_eq!(headers["x-gitlab-token"], token);
    let mut mac = Hmac::<Sha256>::new_from_slice(&signing).unwrap();
    mac.update(
        format!(
            "{}.{}.",
            headers["webhook-id"], headers["webhook-timestamp"]
        )
        .as_bytes(),
    );
    mac.update(&body);
    let expected = format!("v1,{}", STANDARD.encode(mac.finalize().into_bytes()));
    assert_eq!(headers["webhook-signature"], expected);
    assert_eq!(
        serde_json::from_slice::<Value>(&body).unwrap()["object_kind"],
        "issue"
    );
    let detail = format!("{hooks}/{id}");
    api(
        &base,
        &detail,
        &owner,
        "PUT",
        Some(json!({"description":"Edited locally","issues_events":false})),
        200,
    );
    drop(server);
    assert_eq!(
        observation(&mut authorized(), &mapping)["action"],
        "locally_modified"
    );
    let (server, base) = app();
    let edited = api(&base, &detail, &owner, "GET", None, 200);
    assert_eq!(edited["description"], "Edited locally");
    assert_eq!(edited["issues_events"], false);
    api(&base, &detail, &owner, "DELETE", None, 204);
    drop(server);
    assert_eq!(
        observation(&mut authorized(), &mapping)["action"],
        "locally_removed"
    );
    let (_server, base) = app();
    assert_eq!(api(&base, &hooks, &owner, "GET", None, 200), json!([]));
}
