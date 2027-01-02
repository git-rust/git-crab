use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::{Value, json};
use std::{
    io::{Seek, Write},
    process::Command,
};
use tempfile::NamedTempFile;
use uuid::Uuid;

const INDEX: &str = "/-/user_settings/integration_accounts";
const LOGIN: &str = "/users/sign_in";

pub(super) fn field<'a>(page: &'a str, prefix: &str) -> &'a str {
    page.split_once(prefix)
        .expect("missing form field")
        .1
        .split('"')
        .next()
        .unwrap()
}

// Keep credentials out of argv and out of assertions, including failed requests.
pub(super) fn body(values: &[(&str, &str)]) -> NamedTempFile {
    let mut file = NamedTempFile::new().unwrap();
    let form = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(values)
        .finish();
    file.write_all(form.as_bytes()).unwrap();
    file
}

pub(super) fn form(
    base: &str,
    path: &str,
    jar: &str,
    origin: &str,
    values: &[(&str, &str)],
) -> u16 {
    let file = body(values);
    request(
        base,
        path,
        &[
            "--cookie",
            jar,
            "--cookie-jar",
            jar,
            "-H",
            &format!("Origin: {origin}"),
            "--data-binary",
            &format!("@{}", file.path().display()),
        ],
    )
    .0
}

pub(super) fn login(db: &Postgres, base: &str, user: &str, jar: &str) {
    let password = Uuid::new_v4().simple().to_string();
    let mut input = tempfile::tempfile().unwrap();
    writeln!(input, "{password}").unwrap();
    input.rewind().unwrap();
    checked(db.forge().args(["set-password", user]).stdin(input));
    let (status, page) = request(base, LOGIN, &["--cookie-jar", jar]);
    assert_eq!(status, 200);
    let csrf = field(&page, r#"name="csrf-token" content=""#);
    assert_eq!(
        form(
            base,
            LOGIN,
            jar,
            base,
            &[
                ("authenticity_token", csrf),
                ("user[login]", user),
                ("user[password]", &password)
            ]
        ),
        303
    );
}

fn command(base: &str, route: &str, token: &str, text: &str, expected: u16) -> String {
    let value = response(base, route, token, text, expected);
    if expected != 200 {
        return String::new();
    }
    assert_eq!(value["response_type"], "ephemeral");
    value["text"].as_str().unwrap().to_owned()
}

fn response(base: &str, route: &str, token: &str, text: &str, expected: u16) -> Value {
    let file = body(&[
        ("token", token),
        ("team_id", "test-team"),
        ("channel_id", "test-channel"),
        ("response_url", "http://127.0.0.1:9/synthetic-return"),
        ("team_domain", "synthetic"),
        ("user_id", "test-user"),
        ("user_name", "reviewer"),
        ("command", "/forge"),
        ("text", text),
    ]);
    let (status, answer) = request(
        base,
        route,
        &["--data-binary", &format!("@{}", file.path().display())],
    );
    assert_eq!(status, expected);
    if expected != 200 {
        return Value::Null;
    }
    let value: Value = serde_json::from_str(&answer).unwrap();
    assert_eq!(value["status"], 200);
    assert!(!answer.contains(token));
    value
}

fn challenge(base: &str, route: &str, token: &str, jar: &str) -> (String, String) {
    let reply = command(base, route, token, "help", 200);
    assert!(!reply.contains("private-chat"));
    let url = reply
        .split_once("](")
        .expect("expected authorization link")
        .1
        .split(')')
        .next()
        .unwrap();
    let path = url.strip_prefix(base).expect("local URL");
    let nonce = path
        .strip_prefix(&format!("{INDEX}/new?token="))
        .expect("local settings route");
    let (status, page) = request(base, path, &["--cookie", jar]);
    assert_eq!(status, 200);
    assert!(page.contains("reviewer") && page.contains("private-chat"));
    assert!(
        page.contains("manual deployments")
            && page.contains("close issues")
            && page.contains("CI jobs")
    );
    let csrf = field(&page, r#"name="authenticity_token" value=""#);
    (nonce.to_owned(), csrf.to_owned())
}

fn deployed_pipeline(db: &Postgres, base: &str, path: &str, owner: &NamedTempFile) -> i64 {
    let branch = api(
        base,
        &format!("{path}/repository/branches/main"),
        owner,
        "GET",
        None,
        200,
    );
    let sha = branch["commit"]["id"].as_str().unwrap();
    assert!(sha.bytes().all(|c| c.is_ascii_hexdigit()));
    let fixture = format!(
        r#"WITH project AS (
          SELECT id FROM public.forge_projects WHERE name='private-chat'
        ), env AS (
          INSERT INTO ci_environments(project_id,name,slug,tier)
          SELECT p.id,tier,tier,tier FROM project p CROSS JOIN (VALUES ('staging'),('production')) e(tier)
          RETURNING id,name
        ), pipeline AS (
          INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
          SELECT 1,id,'{sha}','main','owner','manual','api',gen_random_uuid() FROM project
          RETURNING id,project_id
        ), jobs AS (
          INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,manual_job,
            environment_id,environment,finished_at)
          SELECT p.id,e.name,'deploy',0,ARRAY['echo fixture'],'{{}}','{{}}',
            CASE WHEN e.name='staging' THEN 'success' ELSE 'manual' END,e.name='production',e.id,
            jsonb_build_object('name',e.name,'action','start'),
            CASE WHEN e.name='staging' THEN clock_timestamp() END
          FROM pipeline p CROSS JOIN env e RETURNING id,environment_id,name
        ), pipeline_counter AS (
          INSERT INTO ci_pipeline_counters(project_id,last_iid) SELECT id,1 FROM project
        ), counter AS (
          INSERT INTO ci_deployment_counters(project_id,last_iid) SELECT id,2 FROM project
        ), deployments AS (
          INSERT INTO ci_deployments(iid,project_id,environment_id,job_id)
          SELECT CASE WHEN j.name='staging' THEN 1 ELSE 2 END,p.id,j.environment_id,j.id FROM jobs j CROSS JOIN project p
        ) SELECT id FROM jobs WHERE name='production'"#
    );
    let id = checked(Command::new("psql").args([
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-Atq",
        "-c",
        &fixture,
    ]));
    std::str::from_utf8(&id).unwrap().trim().parse().unwrap()
}

fn run_commands(
    base: &str,
    path: &str,
    trigger: &str,
    token: &str,
    owner: &NamedTempFile,
    project: &Value,
) {
    // All jobs except "skipped" would be selected for an ordinary chat
    // pipeline. The trigger must only persist the requested standalone job.
    let config = r#"workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "chat"'
report:
  rules:
    - if: '$CHAT_CHANNEL == "test-channel"'
  tags: [chat-test]
  script: echo report
other:
  only: [chat]
  script: echo other
skipped:
  except: [chat]
  script: echo skipped
dependent:
  stage: deploy
  needs: [other]
  script: echo dependent
child:
  trigger:
    include:
      - local: child.yml
"#;
    api(
        base,
        &format!("{path}/repository/files/.gitlab-ci.yml"),
        owner,
        "POST",
        Some(json!({"branch":"main","content":config,"commit_message":"Add ChatOps config"})),
        201,
    );
    let list = || {
        api(
            base,
            &format!("{path}/pipelines?source=chat"),
            owner,
            "GET",
            None,
            200,
        )
    };
    let invoke = |text: &str| command(base, trigger, token, text, 200);
    for text in ["run missing", "run dependent", "run skipped", "run child"] {
        assert!(invoke(text).contains("could not be scheduled"), "{text}");
    }
    let policy = |role: &str| {
        api(
            base,
            path,
            owner,
            "PUT",
            Some(json!({"ci_pipeline_variables_minimum_override_role":role})),
            200,
        )
    };
    policy("no_one_allowed");
    assert!(invoke("run report").contains("not allowed"));
    policy("developer");
    assert_eq!(list().as_array().unwrap().len(), 0);
    let pushes = || {
        api(
            base,
            &format!("{path}/pipelines?source=push"),
            owner,
            "GET",
            None,
            200,
        )
    };
    assert!(pushes().as_array().unwrap().is_empty());
    let result = invoke("run report first $CI_COMMIT_SHA\nsecond line");
    assert!(result.contains("Your ChatOps job") && result.contains("has been created!"));
    let pipelines = list();
    assert_eq!(pipelines.as_array().unwrap().len(), 1);
    let pipeline = &pipelines[0];
    assert_eq!(pipeline["source"], "chat");
    assert_eq!(pipeline["ref"], "main");
    let jobs = api(
        base,
        &format!("{path}/pipelines/{}/jobs", pipeline["id"]),
        owner,
        "GET",
        None,
        200,
    );
    assert_eq!(jobs.as_array().unwrap().len(), 1);
    assert_eq!(jobs[0]["name"], "report");
    assert!(result.contains(&format!("/-/jobs/{}|#", jobs[0]["id"])));
    let runner = api(
        base,
        "/api/v4/user/runners",
        owner,
        "POST",
        Some(json!({
            "runner_type":"project_type","project_id":project["id"],"tag_list":["chat-test"],"run_untagged":false
        })),
        201,
    );
    let payload = json!({"token":runner["token"],"system_id":"s_abcdef123456",
        "info":{"name":"gitlab-runner","version":"19.6.0","platform":"linux","architecture":"amd64"}});
    let mut file = NamedTempFile::new().unwrap();
    write!(file, "{payload}").unwrap();
    let (status, response) = request(
        base,
        "/api/v4/jobs/request",
        &["--json", &format!("@{}", file.path().display())],
    );
    assert_eq!(status, 201);
    let job: Value = serde_json::from_str(&response).unwrap();
    assert_eq!(job["id"], jobs[0]["id"]);
    let vars = job["variables"].as_array().unwrap();
    for (name, value) in [
        ("CI_PIPELINE_SOURCE", "chat"),
        ("CHAT_INPUT", "first $CI_COMMIT_SHA\nsecond line"),
        ("CHAT_CHANNEL", "test-channel"),
        ("CHAT_USER_ID", "test-user"),
    ] {
        let var = vars.iter().find(|var| var["key"] == name).unwrap();
        assert_eq!(var["value"], value);
        if name.starts_with("CHAT_") {
            assert_eq!(var["raw"], true);
            assert_eq!(var["public"], false);
        }
    }
    assert!(!response.contains(token) && !response.contains("synthetic-return"));
    api(
        base,
        &format!("{path}/repository/files/no-ci.txt"),
        owner,
        "POST",
        Some(json!({"branch":"main","content":"skip me","commit_message":"No jobs [skip ci]"})),
        201,
    );
    assert!(invoke("run report").contains("currently not supported"));
    let chat = list();
    assert_eq!(chat.as_array().unwrap().len(), 2);
    let push = super::wait_for(15, "skipped push", || {
        let pipelines = pushes();
        (!pipelines.as_array().unwrap().is_empty()).then_some(pipelines)
    });
    assert_eq!(push.as_array().unwrap().len(), 1);
    for pipeline in [&chat[0], &push[0]] {
        assert_eq!(pipeline["status"], "skipped");
        let jobs = api(
            base,
            &format!("{path}/pipelines/{}/jobs", pipeline["id"]),
            owner,
            "GET",
            None,
            200,
        );
        assert!(jobs.as_array().unwrap().is_empty());
    }
}

fn issue_commands(base: &str, path: &str, trigger: &str, token: &str, owner: &NamedTempFile) {
    let chat = |text: &str, kind: &str| {
        let reply = response(base, trigger, token, text, 200);
        assert_eq!(reply["response_type"], kind, "{text}");
        reply
    };
    let get = |tail: &str| {
        api(
            base,
            &format!("{path}/issues/{tail}"),
            owner,
            "GET",
            None,
            200,
        )
    };
    let created = chat(
        "issue new ChatOps ticket\nFirst line\nSecond line  ",
        "in_channel",
    );
    assert!(
        created["text"]
            .as_str()
            .unwrap()
            .contains("/-/work_items/1|#1")
    );
    let issue = get("1");
    assert_eq!(issue["title"], "ChatOps ticket");
    assert_eq!(issue["description"], "First line\nSecond line");
    assert_eq!(issue["author"]["username"], "owner");
    let shown = chat("issue show #1", "in_channel");
    assert_eq!(shown["attachments"][0]["title"], "ChatOps ticket · #1");
    assert_eq!(shown["attachments"][0]["text"], "**Open**");
    assert_eq!(shown["attachments"][0]["title_link"], issue["web_url"]);
    let found = chat("issue search chatops", "ephemeral");
    let url = issue["web_url"].as_str().unwrap();
    assert!(
        found["attachments"][0]["text"]
            .as_str()
            .unwrap()
            .contains(&format!("<{url}|#1>"))
    );
    assert_eq!(found["attachments"][0]["fallback"], "#1 ChatOps ticket");
    assert!(command(base, trigger, token, "issue search Second", 200).starts_with("404"));
    assert!(command(base, trigger, token, "issue comment #1", 200).contains("can't be blank"));
    let note = chat("issue comment #1\nOne\nTwo", "ephemeral");
    let notes = get("1/notes");
    assert_eq!(notes[0]["body"], "One\nTwo");
    api(
        base,
        &format!("{path}/issues/1/notes"),
        owner,
        "POST",
        Some(json!({"body":"Internal-only material","internal":true})),
        201,
    );
    assert_eq!(get("1")["user_notes_count"], 2);
    assert_eq!(
        note["attachments"][0]["title_link"],
        format!("{url}#note_{}", notes[0]["id"])
    );
    assert_eq!(
        chat("issue show 1", "in_channel")["attachments"][0]["text"],
        "**Open** · :speech_balloon: 1"
    );
    assert_eq!(
        chat("issue close #1", "in_channel")["attachments"][0]["color"],
        "#d22852"
    );
    assert_eq!(get("1")["state"], "closed");
    assert_eq!(
        command(base, trigger, token, "issue close 1", 200),
        "Issue #1 is already closed."
    );
    let events = get("1/resource_state_events");
    assert_eq!(events.as_array().unwrap().len(), 1);
    assert_eq!(events[0]["state"], "closed");
    api(
        base,
        &format!("{path}/issues"),
        owner,
        "POST",
        Some(json!({"title":"Confidential <thing>","confidential":true})),
        201,
    );
    assert_eq!(
        chat("issue show 2", "ephemeral")["attachments"][0]["title"],
        "Confidential thing · #2"
    );
    chat("issue close 2", "ephemeral");
    let long = format!("issue new {}", "X".repeat(256));
    assert!(command(base, trigger, token, &long, 200).contains("too long"));
    for i in 0..6 {
        chat(&format!("issue create Batch {i}"), "in_channel");
    }
    let results = chat("issue search BATCH", "ephemeral");
    assert_eq!(results["attachments"].as_array().unwrap().len(), 5);
    assert_eq!(results["attachments"][0]["fallback"], "#8 Batch 5");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn mattermost_commands_require_a_current_project_grant_and_browser_consent() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "other");
    let mut server = db.forge();
    server
        .env("FORGE_SENDMAIL", "/bin/false")
        .env_remove("FORGE_PUBLIC_URL");
    let (_app, base) = serve(server, root.path());
    let owner_jar = root.path().join("owner.jar");
    let peer_jar = root.path().join("peer.jar");
    let signed = owner_jar.to_str().unwrap();
    let other = peer_jar.to_str().unwrap();
    login(&db, &base, "owner", signed);
    login(&db, &base, "other", other);
    let user = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"private-chat","visibility":"private","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let config = format!("{path}/integrations/mattermost-slash-commands");
    let trigger = format!("{path}/integrations/mattermost_slash_commands/trigger");
    let alias = trigger.replace("/integrations/", "/services/");
    let enable = |token: &str, expected| {
        let data = body(&[("token", token)]);
        let (code, response) = request(
            &base,
            &config,
            &[
                "-X",
                "PUT",
                "-H",
                &format!("@{}", owner.path().display()),
                "--data-binary",
                &format!("@{}", data.path().display()),
            ],
        );
        assert_eq!(code, expected);
        if expected == 200 {
            assert!(!response.contains(token));
            assert_eq!(
                serde_json::from_str::<Value>(&response).unwrap()["properties"],
                json!({})
            );
        }
    };
    let disable = || {
        api(&base, &config, &owner, "DELETE", None, 204);
    };
    let post = |jar: &str, origin: &str, dest: &str, item: &(String, String)| {
        form(
            &base,
            dest,
            jar,
            origin,
            &[("token", &item.0), ("authenticity_token", &item.1)],
        )
    };
    let accept = |item: &(String, String)| post(signed, &base, INDEX, item);
    let random = || Uuid::new_v4().simple().to_string();
    let token = random();
    command(&base, &trigger, &token, "help", 404);
    assert_eq!(request(&base, &trigger, &["-X", "POST"]).0, 400);
    enable("", 400);
    enable(" ", 400);
    enable(&token, 200);
    command(&base, &trigger, &random(), "help", 404);
    let short = body(&[("token", &token)]);
    let (status, reply) = request(
        &base,
        &trigger,
        &["--data-binary", &format!("@{}", short.path().display())],
    );
    assert_eq!(status, 200);
    assert!(reply.contains("identify") && !reply.contains(&token));
    assert!(
        command(&base, &trigger, &token, "issue new Unconfirmed", 200)
            .contains("connect your GitCrab account")
    );
    let first = challenge(&base, &trigger, &token, signed);
    let page = format!("{INDEX}/new?token={}", first.0);
    assert_eq!(request(&base, &page, &[]).0, 302);
    assert_eq!(request(&base, &page, &["--cookie", other]).0, 404);
    assert_eq!(post(signed, "https://other.invalid", INDEX, &first), 403);
    assert_eq!(post(other, &base, INDEX, &first), 403);
    assert_eq!(accept(&(first.0.clone(), "invalid".into())), 403);
    assert_eq!(post(signed, &base, &format!("{INDEX}/deny"), &first), 303);
    assert_eq!(accept(&first), 404);
    let expired = challenge(&base, &alias, &token, signed);
    checked(Command::new("psql").args([
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-c",
        "UPDATE mattermost_command_accounts SET expires_at=now() WHERE username IS NULL",
    ]));
    assert_eq!(accept(&expired), 404);
    let stale = challenge(&base, &trigger, &token, signed);
    let rotated = random();
    enable(&rotated, 200);
    command(&base, &trigger, &token, "help", 404);
    assert_eq!(accept(&stale), 404);
    let valid = challenge(&base, &trigger, &rotated, signed);
    assert_eq!(accept(&valid), 303);
    assert_eq!(accept(&valid), 404);
    let help = command(&base, &alias, &rotated, "help", 200);
    assert!(help.contains("/forge help") && help.contains("private-chat"));
    assert!(
        command(&base, &trigger, &rotated, "run deploy", 200).contains("could not be scheduled")
    );
    assert!(command(&base, &trigger, &rotated, "incident declare", 200).contains("not valid"));
    issue_commands(&base, &path, &trigger, &rotated, &owner);
    let job = deployed_pipeline(&db, &base, &path, &owner);
    run_commands(&base, &path, &trigger, &rotated, &owner, &project);
    let deploy = "deploy staging to production";
    let job_path = format!("{path}/jobs/{job}");
    let job_status = || api(&base, &job_path, &owner, "GET", None, 200)["status"].clone();
    assert_eq!(job_status(), "manual");
    assert!(
        command(
            &base,
            &trigger,
            &rotated,
            "deploy missing to production",
            200
        )
        .contains("Couldn't find")
    );
    command(&base, &trigger, &random(), deploy, 404);
    assert_eq!(job_status(), "manual");
    // Simulate an existing help-only approval upgraded from migration 0267.
    checked(Command::new("psql").args([
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-c",
        "UPDATE mattermost_command_accounts SET can_execute=DEFAULT WHERE username='owner'",
    ]));
    for action in ["issue show 1", "issue new Stale", "run report", deploy] {
        let stale = command(&base, &trigger, &rotated, action, 200);
        assert!(stale.contains("reconnect") && !stale.contains("private-chat"));
    }
    assert_eq!(job_status(), "manual");
    assert_eq!(
        api(
            &base,
            &format!("{path}/pipelines?source=chat"),
            &owner,
            "GET",
            None,
            200
        )
        .as_array()
        .unwrap()
        .len(),
        2
    );
    let (status, accounts) = request(&base, INDEX, &["--cookie", signed]);
    assert_eq!(status, 200);
    let revoke = field(
        &accounts,
        r#"action="/-/user_settings/integration_accounts/"#,
    );
    let revoke = format!("{INDEX}/{revoke}");
    let csrf = field(&accounts, r#"name="authenticity_token" value=""#);
    let remove = |jar| form(&base, &revoke, jar, &base, &[("authenticity_token", csrf)]);
    assert_eq!(remove(other), 403);
    assert_eq!(remove(signed), 303);
    assert!(
        command(&base, &trigger, &rotated, "issue new Revoked", 200)
            .contains("connect your GitCrab account")
    );
    let granted = challenge(&base, &trigger, &rotated, signed);
    assert_eq!(accept(&granted), 303);
    let replacement = random();
    enable(&replacement, 200);
    command(&base, &trigger, &rotated, "issue new Stale", 404);
    let members = format!("{path}/members");
    api(
        &base,
        &members,
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":30})),
        201,
    );
    let linked = challenge(&base, &trigger, &replacement, other);
    assert_eq!(post(other, &base, INDEX, &linked), 303);
    assert!(command(&base, &trigger, &replacement, "help", 200).contains("private-chat"));
    let member = format!("{members}/{}", user["id"]);
    // Developer membership alone does not grant access to protected main.
    for text in ["run report", deploy] {
        assert!(command(&base, &trigger, &replacement, text, 200).contains("not allowed"));
    }
    assert_eq!(job_status(), "manual");
    let before = response(&base, &trigger, &replacement, "issue show 2", 200);
    assert_eq!(before["attachments"][0]["title"], "Confidential thing · #2");
    api(
        &base,
        &member,
        &owner,
        "PUT",
        Some(json!({"access_level":10})),
        200,
    );
    for text in [
        "issue show 2",
        "issue comment #2 no",
        "issue search Confidential",
    ] {
        let reply = command(&base, &trigger, &replacement, text, 200);
        assert!(reply.starts_with("404") && !reply.contains("thing"));
    }
    assert!(command(&base, &trigger, &replacement, "issue close 3", 200).contains("not allowed"));
    assert!(command(&base, &trigger, &replacement, deploy, 200).contains("not allowed"));
    assert!(command(&base, &trigger, &replacement, "run report", 200).contains("not allowed"));
    assert_eq!(job_status(), "manual");
    let comment = response(&base, &trigger, &replacement, "issue comment #3 OK", 200);
    assert_eq!(comment["attachments"][0]["author_name"], "other");
    api(&base, &member, &owner, "DELETE", None, 204);
    let denied = command(&base, &trigger, &replacement, "help", 200);
    assert!(denied.contains("not allowed") && !denied.contains("private-chat"));
    assert!(
        command(&base, &trigger, &replacement, "issue new Removed", 200).contains("not allowed")
    );
    let all = api(&base, &format!("{path}/issues"), &owner, "GET", None, 200);
    assert_eq!(all.as_array().unwrap().len(), 8);
    assert_eq!(
        api(&base, &format!("{path}/issues/3"), &owner, "GET", None, 200)["state"],
        "opened"
    );
    disable();
    command(&base, &trigger, &replacement, "help", 404);
    enable(&replacement, 200);
    let relink = challenge(&base, &trigger, &replacement, signed);
    assert_eq!(accept(&relink), 303);
    let started = response(&base, &trigger, &replacement, deploy, 200);
    assert_eq!(started["response_type"], "in_channel");
    assert!(
        started["text"]
            .as_str()
            .unwrap()
            .contains(&format!("/-/jobs/{job}|Follow its progress"))
    );
    assert_eq!(job_status(), "pending");
    assert!(command(&base, &trigger, &replacement, deploy, 200).contains("Couldn't find"));
    disable();
    enable(&replacement, 200);
    let disabled = challenge(&base, &trigger, &replacement, signed);
    disable();
    assert_eq!(accept(&disabled), 404);
}
