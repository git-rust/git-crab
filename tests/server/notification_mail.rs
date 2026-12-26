use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    integration_commands::login,
    request, serve, wait_for,
};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use hmac::{Hmac, KeyInit, Mac};
use serde_json::json;
use sha2_hmac::Sha256;
use std::{fs, io::Write, os::unix::fs::PermissionsExt, process::Command};
use tempfile::NamedTempFile;

const MAIL_ROOM: &str = "/api/v4/internal/mail_room/incoming_email";

fn unsubscribe_path<'a>(mail: &'a str, base: &str) -> &'a str {
    mail.lines()
        .find_map(|s| s.strip_prefix("List-Unsubscribe: <"))
        .unwrap()
        .strip_prefix(base)
        .unwrap()
        .trim_end_matches('>')
}

fn confirmation(base: &str, path: &str, cookie: Option<&str>, expected: u16) -> String {
    let mut options = vec!["-i", "-H", "Accept: text/html"];
    if let Some(jar) = cookie {
        options.extend(["--cookie", jar]);
    }
    let (status, page) = request(base, path, &options);
    assert_eq!(status, expected);
    let (headers, page) = page.split_once("\r\n\r\n").unwrap();
    let headers = headers.to_ascii_lowercase();
    assert!(headers.contains("referrer-policy: no-referrer"));
    assert!(headers.contains("cache-control: no-store"));
    let token = path.split('/').nth(3).unwrap();
    assert!(!page.contains(token));
    if status == 200 {
        assert!(page.contains(r#"data-page="sent_notifications:unsubscribe""#));
        assert!(page.contains(r#"<meta name="referrer" content="no-referrer">"#));
        assert!(page.contains(r#"<form method="post">"#));
        assert!(page.contains(">Unsubscribe</span>"));
        assert!(page.contains(">Cancel</span>"));
    }
    page.to_owned()
}

fn incoming(base: &str, to: &str, from: &str, id: &str, key: &[u8], iat: i64) -> u16 {
    let mut headers = NamedTempFile::new().unwrap();
    let data = format!(
        "{}.{}",
        URL_SAFE_NO_PAD.encode(br#"{"alg":"HS256","typ":"JWT"}"#),
        URL_SAFE_NO_PAD.encode(json!({"iss":"gitlab-mailroom","iat":iat}).to_string())
    );
    let mut mac = Hmac::<Sha256>::new_from_slice(key).unwrap();
    mac.update(data.as_bytes());
    writeln!(
        headers,
        "Gitlab-Mailroom-Api-Request: {data}.{}",
        URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
    )
    .unwrap();
    let mut message = NamedTempFile::new().unwrap();
    write!(message,"From: {from}\r\nTo: {to}\r\nSubject: Re: Test\r\nMessage-ID: <{id}@example.invalid>\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\nThanks via mail\r\n\r\nOn Monday someone wrote:\r\n> old text\r\n").unwrap();
    request(
        base,
        MAIL_ROOM,
        &[
            "-H",
            &format!("@{}", headers.path().display()),
            "-H",
            "Content-Type: text/plain",
            "--data-binary",
            &format!("@{}", message.path().display()),
        ],
    )
    .0
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_mentions_recover_and_replies_are_idempotent() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let outsider = auth_for(&db, "outsider");
    checked(db.forge().args(["grant-instance-admin", "owner"]));
    let address = "peer@example.invalid";
    for user in ["peer", "outsider"] {
        checked(db.forge().args([
            "set-primary-email",
            user,
            &format!("{user}@example.invalid"),
        ]));
    }
    let sql = |query: &str| {
        String::from_utf8(checked(Command::new("psql").args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            query,
        ])))
        .unwrap()
    };
    let sendmail = root.path().join("capture");
    let mailbox = root.path().join("out");
    let offline = root.path().join("offline");
    let secret = root.path().join("secret");
    let key = rand::random::<[u8; 32]>();
    fs::write(&secret, STANDARD.encode(key)).unwrap();
    fs::create_dir(&mailbox).unwrap();
    fs::write(&offline, []).unwrap();
    fs::write(
        &sendmail,
        r#"#!/bin/sh
set -eu
[ "$*" = "-i -t" ]
[ -f "$FORGE_TEST_OFFLINE" ] && exit 75
cat > "$FORGE_TEST_MAIL/$$.tmp"
mv "$FORGE_TEST_MAIL/$$.tmp" "$FORGE_TEST_MAIL/$$.eml"
"#,
    )
    .unwrap();
    fs::set_permissions(&sendmail, fs::Permissions::from_mode(0o700)).unwrap();
    let start = || {
        let mut cmd = db.forge();
        cmd.env("FORGE_SENDMAIL", &sendmail)
            .env("FORGE_TEST_MAIL", &mailbox)
            .env("FORGE_TEST_OFFLINE", &offline)
            .env("FORGE_INCOMING_EMAIL", "reply+%{key}@notify.invalid")
            .env("FORGE_MAILROOM_SECRET_FILE", &secret)
            .env_remove("FORGE_PUBLIC_URL");
        serve(cmd, root.path())
    };
    let messages = || {
        fs::read_dir(&mailbox)
            .unwrap()
            .map(|p| p.unwrap().path())
            .filter(|p| p.extension().is_some_and(|s| s == "eml"))
            .map(|p| fs::read_to_string(p).unwrap())
            .collect::<Vec<_>>()
    };
    let idle =
        |count| {
            wait_for(30, "mail handoff", || {
                (sql("SELECT count(*) FROM notification_deliveries WHERE next_attempt IS NOT NULL")
                    == "0\n")
                    .then_some(())
            });
            let mail = messages();
            assert_eq!(mail.len(), count);
            assert!(mail.iter().all(|m| m.contains(&format!("To: {address}\n"))
                && !m.contains("outsider@example.invalid")));
            mail
        };
    let (app, base) = start();
    let user = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"scope","path":"scope"})),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(
            json!({"name":"notifications","namespace_id":group["id"],"visibility":"private","initialize_with_readme":true}),
        ),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let target = format!("{path}/issues/1");
    let member = format!("{path}/members/{}", user["id"]);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":30})),
        201,
    );
    api(
        &base,
        &format!("{path}/issues"),
        &owner,
        "POST",
        Some(json!({
            "title":"E6 private issue","description":"Hi @peer @peer, see @outsider."
        })),
        201,
    );
    let failed = || {
        wait_for(20, "durable failed mail", || {
            (sql("SELECT count(*) FROM notification_deliveries WHERE attempts>0 AND next_attempt IS NOT NULL")=="1\n").then_some(())
        })
    };
    failed();
    assert!(messages().is_empty());
    drop(app);
    fs::remove_file(&offline).unwrap();
    let (app, base) = start();
    let mail = idle(1);
    // Replay the same committed event at the durable queue boundary. A duplicate
    // must not reopen an already delivered row, even across a process restart.
    let replay=sql("INSERT INTO notification_deliveries(project_id,issue_iid,author,username,event,revision,mentioned)
        SELECT project_id,issue_iid,author,username,event,revision,mentioned FROM notification_deliveries
        WHERE event='new_issue' ON CONFLICT DO NOTHING RETURNING id");
    assert!(replay.is_empty());
    assert_eq!(
        sql("SELECT count(*) FROM notification_deliveries WHERE sent_at IS NOT NULL"),
        "1\n"
    );
    idle(1);
    let first = &mail[0];
    assert!(
        first.contains("E6 private issue")
            && first.contains("X-GitLab-NotificationReason: mentioned")
    );
    let to = first
        .lines()
        .find_map(|s| s.strip_prefix("Reply-To: "))
        .unwrap();
    let unsubscribe = unsubscribe_path(first, &base);
    let todos = format!("/api/v4/todos?project_id={}", project["id"]);
    let list = |user| api(&base, &todos, user, "GET", None, 200);
    assert_eq!(list(&outsider), json!([]));
    let inbox = list(&peer);
    assert_eq!(inbox.as_array().unwrap().len(), 1);
    assert_eq!(inbox[0]["action_name"], "mentioned");
    assert_eq!(inbox[0]["body"], "E6 private issue");
    assert_eq!(
        api(&base, &target, &peer, "GET", None, 200)["subscribed"],
        true
    );
    api(
        &base,
        &format!("{target}/subscribe"),
        &outsider,
        "POST",
        None,
        404,
    );
    let now = || chrono::Utc::now().timestamp();
    let mut wrong_key = key;
    wrong_key[0] ^= 1;
    assert_eq!(incoming(&base, to, address, "one", &wrong_key, now()), 401);
    assert_eq!(incoming(&base, to, address, "one", &key, now() - 400), 401);
    assert_eq!(
        incoming(&base, to, "outsider@example.invalid", "one", &key, now()),
        404
    );
    assert_eq!(incoming(&base, to, address, "one", &key, now()), 200);
    assert_eq!(list(&peer), json!([]));
    let done = api(
        &base,
        &format!("{todos}&state=done"),
        &peer,
        "GET",
        None,
        200,
    );
    assert_eq!(done[0]["state"], "done");
    let recipient = root.path().join("peer.jar");
    let recipient = recipient.to_str().unwrap();
    let stranger = root.path().join("outsider.jar");
    let stranger = stranger.to_str().unwrap();
    login(&db, &base, "peer", recipient);
    login(&db, &base, "outsider", stranger);
    for cookie in [None, Some(stranger)] {
        let hidden = confirmation(&base, unsubscribe, cookie, 200);
        assert!(hidden.contains("Unsubscribe from issue"));
        assert!(hidden.contains(r#"<a href="/">#1</a>"#));
        assert!(!hidden.contains("E6 private issue") && !hidden.contains("scope/notifications"));
    }
    let visible = confirmation(&base, unsubscribe, Some(recipient), 200);
    assert!(
        visible.contains(r#"href="/scope/notifications/-/issues/1">E6 private issue (#1)</a>"#)
    );
    let expired = "/-/sent_notifications/invalid-mail-token/unsubscribe";
    assert!(confirmation(&base, expired, None, 404).contains("Expired link"));
    // Chromium omits the referrer and sends a null Origin for this form.
    // A cookie must never authorize the same action without the delivery token.
    let post = ["--cookie", recipient, "-H", "Origin: null", "-X", "POST"];
    assert_eq!(request(&base, expired, &post).0, 404);
    assert_eq!(
        request(&base, &format!("{target}/unsubscribe"), &post).0,
        403
    );
    assert_eq!(
        api(&base, &target, &peer, "GET", None, 200)["subscribed"],
        true
    );
    for (act, code, state) in [
        ("subscribe", 304, true),
        ("unsubscribe", 201, false),
        ("unsubscribe", 304, false),
        ("subscribe", 201, true),
        ("subscribe", 304, true),
    ] {
        let value = api(&base, &format!("{target}/{act}"), &peer, "POST", None, code);
        if code == 201 {
            assert_eq!(value["subscribed"], state)
        }
    }
    assert_eq!(request(&base, unsubscribe, &post).0, 303);
    assert_eq!(
        api(&base, &target, &peer, "GET", None, 200)["subscribed"],
        false
    );
    assert_eq!(request(&base, unsubscribe, &["-X", "POST"]).0, 303);
    drop(app);
    let (_app, base) = start();
    assert_eq!(incoming(&base, to, address, "one", &key, now()), 200);
    let notes = format!("{target}/notes");
    let saved = api(&base, &notes, &owner, "GET", None, 200);
    assert_eq!(saved.as_array().unwrap().len(), 1);
    assert_eq!(saved[0]["author"]["username"], "peer");
    assert!(
        saved[0]["body"]
            .as_str()
            .unwrap()
            .starts_with("Thanks via mail")
    );
    let comment = |text: &str| {
        api(
            &base,
            &notes,
            &owner,
            "POST",
            Some(json!({"body":text})),
            201,
        )
    };
    comment("Ordinary note");
    idle(1);
    comment("@peer please review");
    let mention = comment("Again @peer");
    idle(3);
    let list = || api(&base, &todos, &peer, "GET", None, 200);
    let pending = list();
    assert_eq!(pending.as_array().unwrap().len(), 2);
    assert_eq!(pending[0]["action_name"], "mentioned");
    assert_eq!(pending[1]["action_name"], "directly_addressed");
    assert_eq!(pending[0]["body"], "Again @peer");
    assert!(
        pending[0]["target_url"]
            .as_str()
            .unwrap()
            .ends_with(&format!("#note_{}", mention["id"]))
    );
    api(
        &base,
        &format!("{notes}/{}", mention["id"]),
        &owner,
        "PUT",
        Some(json!({"body":"Again @peer"})),
        200,
    );
    idle(3);
    api(
        &base,
        "/api/v4/todos/mark_as_done",
        &peer,
        "POST",
        None,
        204,
    );
    assert_eq!(list(), json!([]));
    api(
        &base,
        &format!("{path}/notification_settings"),
        &peer,
        "PUT",
        Some(json!({"level":"disabled"})),
        200,
    );
    comment("Still @peer");
    idle(3);
    assert_eq!(list().as_array().unwrap().len(), 1);
    api(
        &base,
        &format!("{target}/subscribe"),
        &peer,
        "POST",
        None,
        201,
    );
    comment("Manual subscription");
    idle(4);
    let internal_note = api(
        &base,
        &notes,
        &owner,
        "POST",
        Some(json!({"body":"Secret @peer","internal":true})),
        201,
    );
    let mail = idle(5);
    let internal = mail.iter().find(|m| m.contains("Secret @peer")).unwrap();
    let internal_to = internal
        .lines()
        .find_map(|s| s.strip_prefix("Reply-To: "))
        .unwrap();
    let reminder = list();
    assert_eq!(reminder[0]["body"], internal_note["body"]);
    let internal_todo = format!("/api/v4/todos/{}/mark_as_done", reminder[0]["id"]);
    api(
        &base,
        &member,
        &owner,
        "PUT",
        Some(json!({"access_level":10})),
        200,
    );
    assert!(!list().to_string().contains("Secret"));
    api(&base, &internal_todo, &peer, "POST", None, 404);
    assert_eq!(
        incoming(&base, internal_to, address, "secret", &key, now()),
        404
    );
    api(
        &base,
        &member,
        &owner,
        "PUT",
        Some(json!({"access_level":30})),
        200,
    );
    assert_eq!(
        incoming(&base, internal_to, address, "secret", &key, now()),
        200
    );
    let reply = api(&base, &notes, &owner, "GET", None, 200);
    assert_eq!(reply[0]["internal"], true);
    assert_eq!(reply[0]["author"]["username"], "peer");

    api(
        &base,
        &format!("{path}/notification_settings"),
        &peer,
        "PUT",
        Some(json!({"level":"participating"})),
        200,
    );
    api(
        &base,
        &format!("{path}/issues"),
        &owner,
        "POST",
        Some(json!({
            "title":"Edit mention","description":"No mention"
        })),
        201,
    );
    for text in ["Added @peer", "Kept @peer"] {
        api(
            &base,
            &format!("{path}/issues/2"),
            &owner,
            "PUT",
            Some(json!({"description":text})),
            200,
        );
    }
    idle(6);
    api(
        &base,
        &format!("{path}/issues/2"),
        &owner,
        "PUT",
        Some(json!({"state_event":"close"})),
        200,
    );
    idle(7);
    api(
        &base,
        &format!("{path}/repository/commits"),
        &owner,
        "POST",
        Some(json!({
            "branch":"topic","start_branch":"main","commit_message":"Feature",
            "actions":[{"action":"create","file_path":"feature.txt","content":"feature"}]
        })),
        201,
    );
    api(
        &base,
        &format!("{path}/merge_requests"),
        &owner,
        "POST",
        Some(json!({
            "source_branch":"topic","target_branch":"main","title":"Review request","description":"Review @peer"
        })),
        201,
    );
    let mr = format!("{path}/merge_requests/1");
    let mail = idle(8);
    let notification = mail.iter().find(|m| m.contains("Review @peer")).unwrap();
    let mr_path = unsubscribe_path(notification, &base);
    let hidden = confirmation(&base, mr_path, None, 200);
    assert!(hidden.contains("Unsubscribe from merge request"));
    assert!(!hidden.contains("Review request") && !hidden.contains("scope/notifications"));
    let visible = confirmation(&base, mr_path, Some(recipient), 200);
    assert!(
        visible
            .contains(r#"href="/scope/notifications/-/merge_requests/1">Review request (!1)</a>"#)
    );
    let mr_to = notification
        .lines()
        .find_map(|s| s.strip_prefix("Reply-To: "))
        .unwrap();
    assert_eq!(list()[0]["target_type"], "MergeRequest");
    assert_eq!(incoming(&base, mr_to, address, "mr", &key, now()), 200);
    let reply = api(&base, &format!("{mr}/notes"), &owner, "GET", None, 200);
    assert_eq!(reply[0]["author"]["username"], "peer");
    api(
        &base,
        &format!("{mr}/unsubscribe"),
        &peer,
        "POST",
        None,
        201,
    );
    api(
        &base,
        &format!("{mr}/notes"),
        &owner,
        "POST",
        Some(json!({"body":"Not subscribed"})),
        201,
    );
    idle(8);
    api(&base, &format!("{mr}/subscribe"), &peer, "POST", None, 201);
    api(
        &base,
        &format!("{mr}/notes"),
        &owner,
        "POST",
        Some(json!({"body":"Subscribed"})),
        201,
    );
    idle(9);
    // An accepted notification waits in the queue while the transport is offline.
    // Hiding its thread must suppress the pending retry and all earlier reply links.
    let account = format!("/api/v4/users/{}", user["id"]);
    let group_path = format!("/api/v4/groups/{}", group["id"]);
    for (reason, resource) in [
        ("block", &account),
        ("tracker", &path),
        ("project", &path),
        ("group", &group_path),
    ] {
        fs::write(&offline, []).unwrap();
        comment(&format!("Pending @peer {reason}"));
        failed();
        assert!(list().to_string().contains("Pending @peer"));
        let restrict = |inactive: bool| match reason {
            "block" => {
                let action = if inactive { "block" } else { "unblock" };
                api(
                    &base,
                    &format!("{resource}/{action}"),
                    &owner,
                    "POST",
                    None,
                    201,
                )
            }
            "tracker" => {
                let level = if inactive { "disabled" } else { "enabled" };
                api(
                    &base,
                    resource,
                    &owner,
                    "PUT",
                    Some(json!({"issues_access_level":level})),
                    200,
                )
            }
            _ if inactive => api(&base, resource, &owner, "DELETE", None, 202),
            _ => api(
                &base,
                &format!("{resource}/restore"),
                &owner,
                "POST",
                None,
                201,
            ),
        };
        restrict(true);
        fs::remove_file(&offline).unwrap();
        idle(9);
        assert_eq!(incoming(&base, to, address, reason, &key, now()), 404);
        if reason != "tracker" {
            assert_eq!(incoming(&base, mr_to, address, reason, &key, now()), 404);
        }
        if reason == "block" {
            api(&base, &todos, &peer, "GET", None, 403);
        } else {
            assert_eq!(list(), json!([]));
            api(&base, &internal_todo, &peer, "POST", None, 404);
            if reason == "tracker" {
                api(
                    &base,
                    &format!("{target}/subscribe"),
                    &peer,
                    "POST",
                    None,
                    404,
                );
            }
        }
        restrict(false);
        assert!(
            list()
                .to_string()
                .contains(&format!("Pending @peer {reason}"))
        );
    }
    fs::write(&offline, []).unwrap();
    comment("Pending full revoke");
    failed();
    api(&base, &member, &owner, "DELETE", None, 204);
    fs::remove_file(&offline).unwrap();
    idle(9);
    assert_eq!(incoming(&base, to, address, "two", &key, now()), 404);
    assert_eq!(list(), json!([]));
    api(&base, &target, &peer, "GET", None, 404);
    assert_eq!(sql("SELECT count(*) FROM incoming_note_messages"), "3\n");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn lost_sendmail_acknowledgement_is_parked_across_restart() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    checked(
        db.forge()
            .args(["set-primary-email", "peer", "peer@example.invalid"]),
    );
    let out = root.join("out");
    let transport = root.join("transport");
    fs::create_dir(&out).unwrap();
    fs::write(
        &transport,
        r#"#!/bin/sh
set -eu
cat > "$FORGE_TEST_MAIL/$$.eml"
kill -TERM "$$"
"#,
    )
    .unwrap();
    fs::set_permissions(&transport, fs::Permissions::from_mode(0o700)).unwrap();
    let start = || {
        let mut command = db.forge();
        command
            .env("FORGE_SENDMAIL", &transport)
            .env("FORGE_TEST_MAIL", &out);
        serve(command, root)
    };
    let (app, base) = start();
    let guest = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"hold","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    api(
        &base,
        &format!("{path}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":guest["id"],"access_level":30})),
        201,
    );
    let post = |base: &str, title: &str| {
        api(
            base,
            &format!("{path}/issues"),
            &owner,
            "POST",
            Some(json!({"title":title,"description":"Hello @peer"})),
            201,
        )
    };
    let ready = |count: usize| {
        wait_for(15, "the uncertain mail claim", || {
            let raw=checked(Command::new("psql").args(["-XAtq",db.dsn.as_str(),"-c",
              "SELECT encode(e.payload_sha256,'hex') FROM delivery_effects e JOIN notification_deliveries d ON d.id=e.queue_id
               WHERE e.destination='mail' AND e.state='uncertain' AND d.attempts=1 AND d.next_attempt IS NULL ORDER BY d.id"]));
            let hashes = String::from_utf8(raw).unwrap();
            (hashes.lines().count() == count).then_some(hashes)
        })
    };
    post(&base, "Accepted by sink");
    let receipt = ready(1);
    let file = fs::read_dir(&out).unwrap().next().unwrap().unwrap().path();
    use sha2::Digest;
    assert_eq!(
        format!("{:x}", sha2::Sha256::digest(fs::read(file).unwrap())),
        receipt.trim()
    );
    drop(app);
    let (_app, base) = start();
    post(&base, "A different mail");
    assert!(ready(2).starts_with(&receipt));
    assert_eq!(fs::read_dir(&out).unwrap().count(), 2);
}
