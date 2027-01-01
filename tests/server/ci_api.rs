use super::{Api, GitAccount, Postgres, TestProcess, checked, serve};
use serde_json::{Value, json};
use std::{path::Path, process::Command};

const GATE: &str = "gate:\n  script: echo example\n  when: manual\n  allow_failure: false\n";

fn project(config: &str, check: impl FnOnce(Api<'_>, Api<'_>, &str)) {
    project_with_server(config, |owner, member, path, _, _, _app| {
        check(owner, member, path)
    });
}

fn project_with_server<T>(
    config: &str,
    check: impl FnOnce(Api<'_>, Api<'_>, &str, &Postgres, &Path, TestProcess) -> T,
) -> T {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let member = GitAccount::create(&db, root.path(), &base, "member");
    let owner = Api::new(&base, &owner);
    let member = Api::new(&base, &member);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"gate","initialize_with_readme":true}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    owner.post(
        &format!("{path}/members"),
        json!({"user_id":member.get("/api/v4/user")["id"],"access_level":20}),
    );
    if !config.is_empty() {
        commit_config(owner, &path, config);
    }
    check(owner, member, &path, &db, root.path(), app)
}

fn commit_config(owner: Api<'_>, project: &str, config: &str) -> Value {
    owner.post(
        &format!("{project}/repository/commits"),
        json!({"branch":"main","commit_message":"Add CI gate","actions":[
        {"action":"create","file_path":".gitlab-ci.yml","content":config}]}),
    )
}

fn pipeline(owner: Api<'_>, project: &str) -> String {
    let row = owner.post(&format!("{project}/pipeline"), json!({"ref":"main"}));
    format!("{project}/pipelines/{}", row["id"])
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleting_a_pipeline_removes_attempts_and_filtered_results() {
    project(GATE, |owner, reader, p| {
        let url = pipeline(owner, p);
        let jobs = format!("{url}/jobs");
        let job = format!("{p}/jobs/{}", owner.get(&jobs)[0]["id"]);
        owner.expect("POST", &format!("{url}/cancel"), Some(json!({})), 200);
        owner.post(&format!("{url}/retry"), json!({}));
        let list = format!("{p}/pipelines?source=api&ref=main&per_page=5");
        reader.expect("DELETE", &url, None, 403);
        assert_eq!(owner.get(&list)[0]["id"], owner.get(&url)["id"]);
        owner.expect("DELETE", &url, None, 204);
        owner.expect("DELETE", &url, None, 404);
        for path in [&url, &jobs, &job] {
            owner.expect("GET", path, None, 404);
        }
        assert_eq!(owner.get(&list), json!([]));
    });
}

fn launch_trigger(owner: Api<'_>, p: &str, trigger: &Value) -> Value {
    let mut input = tempfile::NamedTempFile::new().expect("private trigger request");
    serde_json::to_writer(&mut input, &json!({"ref":"main","token":trigger["token"]}))
        .expect("write trigger request");
    let (status, body) = super::request(
        owner.base,
        &format!("{p}/trigger/pipeline"),
        &["--json", &format!("@{}", input.path().display())],
    );
    assert_eq!(status, 201);
    serde_json::from_str(&body).expect("pipeline JSON")
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn trigger_last_used_tracks_the_latest_surviving_pipeline() {
    project_with_server(GATE, |owner, reader, p, db, root, app| {
        let collection = format!("{p}/triggers");
        let target = owner.post(&collection, json!({"description":"target"}));
        let control = owner.post(&collection, json!({"description":"control"}));
        let launch = |trigger: &Value| {
            let row = launch_trigger(owner, p, trigger);
            let created = chrono::DateTime::parse_from_rfc3339(
                row["created_at"].as_str().expect("pipeline timestamp"),
            )
            .expect("RFC 3339 pipeline timestamp")
            .to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
            let id = row["id"].as_i64().expect("pipeline ID");
            (id, format!("{p}/pipelines/{id}"), json!(created))
        };
        let check = |owner: Api<'_>, trigger: &Value, expected: &Value| {
            let url = format!("{collection}/{}", trigger["id"]);
            let detail = owner.get(&url);
            let rows = owner.get(&collection);
            let listed = rows
                .as_array()
                .expect("trigger list")
                .iter()
                .find(|row| row["id"] == trigger["id"])
                .expect("listed trigger");
            assert_eq!(detail.get("last_used"), Some(expected));
            assert_eq!(listed.get("last_used"), Some(expected));
        };
        check(owner, &target, &Value::Null);
        check(owner, &control, &Value::Null);
        let (first_id, first, earlier) = launch(&target);
        check(owner, &target, &earlier);
        let (second_id, second, latest) = launch(&target);
        assert!(first_id < second_id);
        assert_ne!(earlier, latest);
        let (_, independent, other) = launch(&control);
        let check_both = |owner: Api<'_>, expected: &Value| {
            check(owner, &target, expected);
            check(owner, &control, &other);
        };
        check_both(owner, &latest);
        reader.expect("DELETE", &second, None, 403);
        check_both(owner, &latest);

        // The larger ID must win even if the earlier pipeline has a later timestamp.
        let first_time = "2026-02-02T00:00:00.000Z";
        let second_time = "2026-02-01T00:00:00.000Z";
        let reverse_times = format!(
            "UPDATE ci_pipelines SET created_at=CASE id
                WHEN {first_id} THEN TIMESTAMPTZ '{first_time}'
                ELSE TIMESTAMPTZ '{second_time}' END
             WHERE id IN ({first_id},{second_id})"
        );
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            &reverse_times,
        ]));
        check_both(owner, &json!(second_time));
        owner.expect("DELETE", &second, None, 204);
        owner.expect("GET", &second, None, 404);
        check_both(owner, &json!(first_time));
        owner.expect("DELETE", &first, None, 204);
        owner.expect("GET", &first, None, 404);
        check_both(owner, &Value::Null);

        drop(app);
        let (_app, base) = serve(db.forge(), root);
        let owner = Api::new(&base, owner.user);
        check_both(owner, &Value::Null);
        let url = format!("{collection}/{}", control["id"]);
        owner.expect("DELETE", &url, None, 204);
        owner.expect("GET", &url, None, 404);
        assert_eq!(owner.get(&independent)["source"], "trigger");
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn metadata_updates_the_same_pipeline_on_list_and_detail() {
    project(GATE, |owner, reader, p| {
        let url = pipeline(owner, p);
        let before = owner.get(&url);
        let metadata = format!("{url}/metadata");
        let body = json!({"name":" Review "});
        reader.expect("PUT", &metadata, Some(body.clone()), 403);
        assert!(owner.get(&url)["name"].is_null());
        let updated = owner.put(&metadata, body);
        for name in [String::from(" "), "x".repeat(256)] {
            owner.expect("PUT", &metadata, Some(json!({"name":name})), 400);
        }
        let list = owner.get(&format!("{p}/pipelines?source=api&ref=main&per_page=5"));
        for item in [&updated, &owner.get(&url), &list[0]] {
            assert_eq!(item["name"], "Review");
            assert_eq!(item["id"], before["id"]);
            assert_eq!(item["sha"], before["sha"]);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn playing_an_inactive_schedule_returns_a_json_acknowledgement() {
    project(GATE, |owner, _, p| {
        let collection = format!("{p}/pipeline_schedules");
        let schedule=owner.post(&collection,json!({"description":"Daily","ref":"refs/heads/main","cron":"0 8 * * *","active":false}));
        let url = format!("{collection}/{}", schedule["id"]);
        owner.put(
            &url,
            json!({"description":"Weekly","cron":"0 10 * * 1","cron_timezone":"Asia/Tokyo"}),
        );
        let history = format!("{url}/pipelines");
        assert_eq!(owner.get(&history), json!([]));
        let file = tempfile::NamedTempFile::new().unwrap();
        let (status, headers, body) = super::request_with_headers(
            owner.base,
            &format!("{url}/play"),
            &["--header", &owner.user.private, "--json", "{}"],
            file.path(),
        );
        assert_eq!(status, 201);
        assert_eq!(
            super::header_value(&headers, "content-type"),
            Some("application/json")
        );
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"message":"201 Created"})
        );
        assert_eq!(owner.get(&url)["active"], false);
        let rows = owner.get(&history);
        assert_eq!(rows.as_array().unwrap().len(), 1);
        assert_eq!(rows[0]["source"], "schedule");
        assert_eq!(rows[0]["ref"], "main");
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn lint_returns_error_for_conflicting_ref_selectors() {
    project(GATE, |owner, _, p| {
        let path = format!("{p}/ci/lint");
        let valid = format!("{path}?content_ref=main&dry_run=true&include_jobs=true");
        let sha = owner.get(&format!("{p}/repository/branches/main"))["commit"]["id"]
            .as_str()
            .unwrap()
            .to_owned();
        for params in [
            format!("sha={sha}&content_ref=main"),
            "ref=main&dry_run_ref=main".into(),
        ] {
            let error: Value =
                serde_json::from_str(&owner.expect("GET", &format!("{path}?{params}"), None, 400))
                    .unwrap();
            assert_eq!(error.as_object().unwrap().len(), 1);
            assert!(
                error["error"]
                    .as_str()
                    .unwrap()
                    .contains("mutually exclusive")
            );
            let lint = owner.get(&valid);
            assert_eq!(lint["valid"], true);
            assert_eq!(lint["jobs"][0]["name"], "gate");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn erasing_a_retried_job_checks_the_original_attempt() {
    project(GATE, |owner, reader, p| {
        let jobs = owner.get(&format!("{}/jobs", pipeline(owner, p)));
        let job = format!("{p}/jobs/{}", jobs[0]["id"]);
        owner.post(&format!("{job}/cancel"), json!({}));
        let retry = owner.post(&format!("{job}/retry"), json!({}));
        assert_ne!(retry["id"], jobs[0]["id"]);
        let erase = format!("{job}/erase");
        reader.expect("POST", &erase, Some(json!({})), 403);
        for _ in 0..2 {
            let error: Value =
                serde_json::from_str(&owner.expect("POST", &erase, Some(json!({})), 403)).unwrap();
            assert_eq!(error["message"], "403 Forbidden - Job is not erasable!");
            let original = owner.get(&job);
            assert_eq!(original["status"], "canceled");
            assert_eq!(original["artifacts"], json!([]));
            assert!(original["erased_at"].is_null());
        }
        owner.expect(
            "POST",
            &format!("{p}/jobs/999999/erase"),
            Some(json!({})),
            404,
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn retrying_a_pipeline_does_not_play_its_manual_gate() {
    project(GATE, |owner, _, p| {
        let url = pipeline(owner, p);
        let jobs = format!("{url}/jobs");
        let original = owner.get(&jobs)[0]["id"].clone();
        owner.expect("POST", &format!("{url}/cancel"), Some(json!({})), 200);
        assert_eq!(owner.get(&jobs)[0]["status"], "canceled");
        owner.post(&format!("{url}/retry"), json!({}));
        for _ in 0..2 {
            assert_eq!(owner.get(&url)["status"], "manual");
            assert_eq!(owner.get(&jobs)[0]["status"], "manual");
        }
        let attempts = owner.get(&format!("{jobs}?include_retried=true"));
        assert_eq!(attempts.as_array().unwrap().len(), 2);
        assert_ne!(attempts[0]["id"], original);
        assert_eq!(attempts[1]["id"], original);
        assert_eq!(attempts[1]["status"], "canceled");
        let other = pipeline(owner, p);
        let job = format!("{p}/jobs/{}", owner.get(&format!("{other}/jobs"))[0]["id"]);
        owner.post(&format!("{job}/cancel"), json!({}));
        assert_eq!(
            owner.post(&format!("{job}/retry"), json!({}))["status"],
            "pending"
        );
    });
}

fn variable_scopes(owner: Api<'_>, project: &str) -> [String; 2] {
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"fixtures","path":"fixtures"}),
    );
    [
        format!("{project}/variables"),
        format!("/api/v4/groups/{}/variables", group["id"]),
    ]
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn duplicate_variables_report_field_errors_at_both_scopes() {
    project("", |owner, _, p| {
        for url in variable_scopes(owner, p) {
            let input = json!({"key":"QA_COLOR","value":"violet","description":"color"});
            let original = owner.post(&url, input.clone());
            let response = owner.expect("POST", &url, Some(input), 400);
            let error: Value = serde_json::from_str(&response).unwrap();
            assert_eq!(
                error["message"],
                json!({"key":["(QA_COLOR) has already been taken"]})
            );
            assert_eq!(owner.get(&format!("{url}/QA_COLOR")), original);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn variable_updates_keep_the_route_key_at_both_scopes() {
    project("", |owner, _, p| {
        for url in variable_scopes(owner, p) {
            let path = format!("{url}/QA_COLOR");
            owner.post(
                &url,
                json!({"key":"QA_COLOR","value":"violet","description":"color"}),
            );
            owner.put(
                &path,
                json!({"value":"green","description":"tone","raw":false}),
            );
            assert_eq!(owner.get(&path)["value"], "green");
            let updated = owner.put(&path, json!({"key":"QA_TINT","value":"blue"}));
            assert_eq!(updated["key"], "QA_COLOR");
            assert_eq!(updated["value"], "blue");
            assert_eq!(updated["description"], "tone");
            assert_eq!(owner.get(&path), updated);
            owner.expect("GET", &format!("{url}/QA_TINT"), None, 404);
            assert_eq!(owner.get(&url), json!([updated]));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn resource_groups_are_shared_by_gates_and_serialize_runner_claims() {
    project("", |owner, reader, p| {
        let groups = format!("{p}/resource_groups");
        let group = format!("{groups}/serial");
        assert_eq!(owner.get(&groups), json!([]));
        reader.expect("GET", &groups, None, 403);
        commit_config(owner, p, &format!("{GATE}  resource_group: serial\n"));
        let first = pipeline(owner, p);
        let original = owner.get(&group);
        assert_eq!(original["key"], "serial");
        assert_eq!(original["process_mode"], "unordered");
        assert_eq!(owner.get(&groups), json!([original]));
        let current = format!("{group}/current_job");
        let upcoming = format!("{group}/upcoming_jobs");
        for endpoint in ["current_job", "upcoming_jobs"] {
            reader.expect("GET", &format!("{group}/{endpoint}"), None, 403);
            owner.expect("GET", &format!("{groups}/missing/{endpoint}"), None, 404);
        }
        owner.expect("GET", &format!("{upcoming}?page=0"), None, 400);
        assert_eq!(owner.get(&current), Value::Null);
        assert_eq!(owner.get(&upcoming), json!([]));
        let mode = json!({"process_mode":"oldest_first"});
        reader.expect("PUT", &group, Some(mode.clone()), 403);
        assert_eq!(owner.get(&group), original);
        let updated = owner.put(&group, mode);
        assert_eq!(updated["process_mode"], "oldest_first");
        owner.expect("PUT", &group, Some(json!({"process_mode":"bogus"})), 400);
        let second = pipeline(owner, p);
        for _ in 0..2 {
            assert_eq!(owner.get(&group), updated);
            assert_eq!(owner.get(&groups), json!([updated]));
            assert_eq!(owner.get(&current), Value::Null);
            assert_eq!(owner.get(&upcoming), json!([]));
        }

        let play = |url: &str| {
            let id = owner.get(&format!("{url}/jobs"))[0]["id"].clone();
            owner.expect("POST", &format!("{p}/jobs/{id}/play"), Some(json!({})), 200);
            id
        };
        let later = play(&second);
        let earlier = play(&first);
        let queued = owner.get(&upcoming);
        assert_eq!(queued.as_array().unwrap().len(), 2);
        assert_eq!(queued[0]["id"], earlier);
        assert_eq!(queued[1]["id"], later);
        assert_eq!(
            owner.get(&format!("{upcoming}?per_page=1&page=2"))[0]["id"],
            later
        );
        owner.put(&group, json!({"process_mode":"newest_ready_first"}));
        assert_eq!(owner.get(&upcoming)[0]["id"], later);
        owner.put(&group, json!({"process_mode":"oldest_first"}));
        let runner=owner.post("/api/v4/user/runners",json!({"runner_type":"project_type","project_id":owner.get(p)["id"],"run_untagged":true}));
        let claim = || json!({"token":runner["token"],"system_id":"s_serial_test"});
        let path = "/api/v4/jobs/request";
        assert_eq!(owner.post(path, claim())["id"], earlier);
        let running = owner.get(&current);
        assert_eq!(running["id"], earlier);
        assert_eq!(running["name"], "gate");
        assert_eq!(running["ref"], "main");
        assert_eq!(running["status"], "running");
        assert_eq!(running["pipeline"]["id"], owner.get(&first)["id"]);
        assert_eq!(running["commit"]["id"], running["pipeline"]["sha"]);
        assert!(running.get("runner").is_none());
        let waiting = owner.get(&upcoming);
        assert_eq!(waiting.as_array().unwrap().len(), 1);
        assert_eq!(waiting[0]["id"], later);
        owner.expect("POST", path, Some(claim()), 204);
        owner.post(&format!("{p}/jobs/{earlier}/cancel"), json!({}));
        assert_eq!(owner.post(path, claim())["id"], later);
        assert_eq!(owner.get(&current)["id"], later);
        assert_eq!(owner.get(&upcoming), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_pipeline_responses_include_status_and_nullable_timing() {
    let config = r#"gate:
  script: echo example
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
      when: manual
      allow_failure: false
"#;
    project(config, |owner, _, p| {
        owner.post(
            &format!("{p}/repository/branches"),
            json!({"branch":"topic","ref":"main"}),
        );
        let commit = owner.post(
            &format!("{p}/repository/commits"),
            json!({"branch":"topic","commit_message":"Topic","actions":[
            {"action":"create","file_path":"sample.txt","content":"Text"}]}),
        );
        let mr = owner.post(
            &format!("{p}/merge_requests"),
            json!({"source_branch":"topic","target_branch":"main","title":"Topic"}),
        );
        let list = format!("{p}/merge_requests/{}/pipelines", mr["iid"]);
        super::wait_for(15, "the automatic merge request pipeline", || {
            (owner.get(&list).as_array().unwrap().len() == 1).then_some(())
        });
        for _ in 0..2 {
            let pipeline: Value =
                serde_json::from_str(&owner.expect("POST", &list, Some(json!({})), 200)).unwrap();
            let url = format!("{p}/pipelines/{}", pipeline["id"]);
            let detail = owner.get(&format!("{p}/merge_requests/{}", mr["iid"]));
            assert_eq!(detail["head_pipeline"]["id"], pipeline["id"]);
            assert_eq!(detail["head_pipeline"]["sha"], commit["id"]);
            for row in [&pipeline, &owner.get(&url), &owner.get(&url)] {
                assert_eq!(row["id"], pipeline["id"]);
                assert_eq!(row["sha"], commit["id"]);
                assert_eq!(row["source"], "merge_request_event");
                assert_eq!(row["ref"], "refs/merge-requests/1/head");
                assert_eq!(row["archived"], false);
                assert_eq!(row["detailed_status"]["group"], "manual");
                for key in [
                    "yaml_errors",
                    "queued_duration",
                    "duration",
                    "finished_at",
                    "started_at",
                    "coverage",
                    "committed_at",
                ] {
                    assert_eq!(row.get(key), Some(&Value::Null), "{key}");
                }
            }
        }
        let headers = tempfile::NamedTempFile::new().unwrap();
        let fetch = |query: &str| {
            let (status, response, body) = super::request_with_headers(
                owner.base,
                &format!("{list}{query}"),
                &["--header", &owner.user.private],
                headers.path(),
            );
            assert_eq!(status, 200);
            (response, serde_json::from_str::<Vec<Value>>(&body).unwrap())
        };
        for (query, size, count) in [("", "15", 3), ("?per_page=1&page=1", "1", 1), ("", "15", 3)] {
            let (response, rows) = fetch(query);
            assert_eq!(super::header_value(&response, "x-per-page"), Some(size));
            assert_eq!(rows.len(), count);
        }
        for (page, prev) in [(1, ""), (2, "1"), (3, "2"), (4, "")] {
            let (response, rows) = fetch(&format!("?per_page=1&page={page}"));
            assert_eq!(super::header_value(&response, "x-total-pages"), Some("3"));
            assert_eq!(super::header_value(&response, "x-prev-page"), Some(prev));
            let links = super::header_value(&response, "link").unwrap();
            assert_eq!(links.contains(r#"rel="prev""#), !prev.is_empty());
            assert!(links.contains(r#"rel="first""#));
            assert!(links.contains(r#"rel="last""#));
            assert_eq!(links.contains(r#"rel="next""#), page < 3);
            assert_eq!(rows.len(), usize::from(page <= 3));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn environment_pages_link_only_to_available_results() {
    project("", |owner, reader, p| {
        let list = format!("{p}/environments");
        let file = tempfile::NamedTempFile::new().unwrap();
        let check = |page, total: &str, pages: &str, count: usize, previous: &str, next: &str| {
            let (status, headers, body) = super::request_with_headers(
                reader.base,
                &format!("{list}?per_page=2&page={page}"),
                &["--header", &reader.user.private],
                file.path(),
            );
            assert_eq!(status, 200);
            let rows = serde_json::from_str::<Vec<Value>>(&body).unwrap();
            assert_eq!(rows.len(), count);
            assert_eq!(super::header_value(&headers, "x-total"), Some(total));
            assert_eq!(super::header_value(&headers, "x-total-pages"), Some(pages));
            assert_eq!(super::header_value(&headers, "x-prev-page"), Some(previous));
            assert_eq!(super::header_value(&headers, "x-next-page"), Some(next));
            let links = super::header_value(&headers, "link").unwrap();
            assert!(links.contains(r#"page=1>; rel="first""#));
            assert!(links.contains(&format!(r#"page={pages}>; rel="last""#)));
            assert_eq!(links.contains(r#"rel="prev""#), !previous.is_empty());
            assert_eq!(links.contains(r#"rel="next""#), !next.is_empty());
        };
        check(2, "0", "1", 0, "", "");
        for name in ["review/river", "staging", "review/ridge", "production"] {
            owner.post(&list, json!({"name":name}));
        }
        check(1, "4", "2", 2, "", "2");
        check(2, "4", "2", 2, "1", "");
        check(3, "4", "2", 0, "", "");
        check(4, "4", "2", 0, "", "");
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn environment_parameters_and_duplicate_names_use_distinct_error_shapes() {
    project("", |owner, reader, p| {
        let list = format!("{p}/environments");
        let body = json!({"name":"review/river","description":"River"});
        reader.expect("POST", &list, Some(body.clone()), 403);
        let created = owner.post(&list, body);
        let detail = format!("{list}/{}", created["id"]);
        let original = owner.get(&detail);
        assert_eq!(original["description"], "River");
        assert_eq!(
            reader.get(&format!("{list}?search=riv"))[0]["id"],
            created["id"]
        );
        let invalid = |method, path: &str, body| {
            serde_json::from_str::<Value>(&owner.expect(method, path, body, 400)).unwrap()
        };
        let slug_error = json!({"error":"slug is automatically generated and cannot be changed"});
        assert_eq!(
            invalid(
                "GET",
                &format!("{list}?name=review%2Friver&search=riv"),
                None
            ),
            json!({"error":"name and search cannot be used together"})
        );
        assert_eq!(
            invalid("GET", &format!("{list}?states=wrong"), None),
            json!({"error":"states does not have a valid value"})
        );
        assert_eq!(
            invalid(
                "POST",
                &list,
                Some(json!({"name":"qa-typo","tier":"demo-tier"}))
            ),
            json!({"error":"tier does not have a valid value"})
        );
        assert_eq!(
            invalid(
                "POST",
                &list,
                Some(json!({"name":"qa-other","slug":"qa-other"}))
            ),
            slug_error
        );
        assert_eq!(
            invalid("PUT", &detail, Some(json!({"slug":"sample"}))),
            slug_error
        );
        for _ in 0..2 {
            assert_eq!(
                invalid("POST", &list, Some(json!({"name":"review/river"}))),
                json!({"message":["Name has already been taken"]})
            );
            assert_eq!(owner.get(&detail), original);
        }
        let rows = owner.get(&list);
        assert_eq!(rows.as_array().unwrap().len(), 1);
        assert_eq!(rows[0]["slug"], created["slug"]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn environment_review_app_preview_is_scoped_repeatable_and_read_only() {
    project("", |owner, reader, p| {
        let collection = format!("{p}/environments");
        let preview = format!("{collection}/review_apps");
        let stopped = |list: &str, name: &str| {
            let row = owner.post(list, json!({"name":name}));
            let path = format!("{list}/{}", row["id"]);
            owner.expect(
                "POST",
                &format!("{path}/stop"),
                Some(json!({"force":true})),
                200,
            );
            let detail = owner.get(&path);
            assert_eq!(detail["state"], "stopped");
            detail
        };
        let other = owner.post("/api/v4/projects", json!({"name":"neighbor"}));
        stopped(
            &format!("/api/v4/projects/{}/environments", other["id"]),
            "review/other",
        );
        stopped(&collection, "staging");
        owner.post(&collection, json!({"name":"review/active"}));
        let river = stopped(&collection, "review/river");
        let before = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        let url = format!("{preview}?before={before}&dry_run=true");
        let ridge = stopped(&collection, "review/ridge");
        let basic = |row: &Value| {
            json!({
                "id":row["id"], "name":row["name"], "slug":row["slug"],
                "external_url":row["external_url"], "created_at":row["created_at"],
                "updated_at":row["updated_at"]
            })
        };
        let expected = json!({"scheduled_entries":[basic(&river)],"unprocessable_entries":[]});
        reader.expect("DELETE", &url, None, 401);
        let no_match = owner.expect("DELETE", &preview, None, 400);
        let no_match: Value = serde_json::from_str(&no_match).unwrap();
        assert_eq!(no_match["message"]["scheduled_entries"], json!([]));
        for query in [
            "before=oops",
            "limit=0",
            "limit=1001",
            "dry_run=maybe",
            "dry_run=false",
        ] {
            owner.expect("DELETE", &format!("{preview}?{query}"), None, 400);
        }
        let check = |path: &str, body| {
            serde_json::from_str::<Value>(&owner.expect("DELETE", path, body, 200)).unwrap()
        };
        for _ in 0..2 {
            assert_eq!(check(&url, None), expected);
            assert_eq!(owner.get(&format!("{collection}/{}", river["id"])), river);
        }
        let end = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        assert_eq!(
            check(&preview, Some(json!({"before":end,"limit":1}))),
            expected
        );
        assert_eq!(
            check(&format!("{preview}?before={end}"), None)["scheduled_entries"],
            json!([basic(&river), basic(&ridge)])
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleted_resources_return_scoped_rest_messages() {
    project("", |owner, reader, p| {
        let missing = |user: Api<'_>, path: &str, message: &str| {
            let response = user.expect("GET", path, None, 404);
            assert_eq!(
                serde_json::from_str::<Value>(&response).unwrap(),
                json!({"message":message})
            );
        };
        let [project_vars, group_vars] = variable_scopes(owner, p);
        owner.post(
            &format!("{}/members", group_vars.strip_suffix("/variables").unwrap()),
            json!({"user_id":reader.get("/api/v4/user")["id"],"access_level":20}),
        );
        for (collection, message) in [
            (project_vars, "404 Variable Not Found"),
            (group_vars, "404 GroupVariable Not Found"),
        ] {
            owner.post(&collection, json!({
                "key":"QA_SHAPE","value":"square","description":"shape","variable_type":"file","raw":true
            }));
            let item = format!("{collection}/QA_SHAPE");
            reader.expect("GET", &item, None, 403);
            assert_eq!(owner.get(&item)["value"], "square");
            owner.expect("DELETE", &item, None, 204);
            reader.expect("GET", &item, None, 403);
            for _ in 0..2 {
                missing(owner, &item, message);
            }
        }

        let snippet = owner.post("/api/v4/snippets", json!({
            "title":"Paper","visibility":"private","files":[{"file_path":"paper.txt","content":"One line"}]
        }));
        let item = format!("/api/v4/snippets/{}", snippet["id"]);
        let raw = format!("{item}/raw");
        assert_eq!(owner.get(&item)["title"], "Paper");
        assert_eq!(owner.expect("GET", &raw, None, 200), "One line");
        for path in [&item, &raw] {
            missing(reader, path, "404 Snippet Not Found");
        }
        owner.expect("DELETE", &item, None, 204);
        for _ in 0..2 {
            for path in [&item, &raw] {
                missing(owner, path, "404 Snippet Not Found");
            }
        }

        let list = format!("{p}/environments");
        let environment = owner.post(&list, json!({"name":"review/river"}));
        let item = format!("{list}/{}", environment["id"]);
        owner.expect(
            "POST",
            &format!("{item}/stop"),
            Some(json!({"force":true})),
            200,
        );
        reader.expect("DELETE", &item, None, 403);
        assert_eq!(reader.get(&item)["state"], "stopped");
        owner.expect("DELETE", &item, None, 204);
        for _ in 0..2 {
            missing(owner, &item, "404 Not found");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn freeze_periods_validate_and_persist_project_schedules() {
    project("", |owner, reporter, p| {
        let list = format!("{p}/freeze_periods");
        assert_eq!(reporter.get(&list), json!([]));
        let schedule =
            json!({"freeze_start":"0 23 * * 5","freeze_end":"0 8 * * 1","cron_timezone":"UTC"});
        reporter.expect("POST", &list, Some(schedule.clone()), 403);
        owner.expect(
            "POST",
            &list,
            Some(json!({"freeze_start":"0 23 * * 5"})),
            400,
        );
        let created = owner.post(&list, schedule);
        let item = format!("{list}/{}", created["id"]);
        assert_eq!(created["cron_timezone"], "UTC");
        assert_eq!(owner.get(&list), json!([created]));
        assert_eq!(reporter.get(&item), created);
        for bad in [
            json!({"freeze_start":"0 0 0 * *"}),
            json!({"cron_timezone":"not-a-zone"}),
        ] {
            owner.expect("PUT", &item, Some(bad), 400);
        }
        let change = json!({"freeze_end":"0 9 * * 1"});
        reporter.expect("PUT", &item, Some(change.clone()), 403);
        reporter.expect("DELETE", &item, None, 403);
        assert_eq!(owner.get(&item), created);
        let saved = owner.put(&item, change.clone());
        assert_eq!(saved["freeze_start"], created["freeze_start"]);
        assert_eq!(saved["freeze_end"], "0 9 * * 1");
        assert_eq!(owner.put(&item, change), saved);
        assert_eq!(owner.get(&item), saved);
        let other = owner.post("/api/v4/projects", json!({"name":"elsewhere"}));
        let cross_project = format!(
            "/api/v4/projects/{}/freeze_periods/{}",
            other["id"], created["id"]
        );
        owner.expect("GET", &cross_project, None, 404);
        owner.expect("DELETE", &cross_project, None, 404);
        owner.expect("DELETE", &item, None, 204);
        owner.expect("DELETE", &item, None, 404);
        assert_eq!(owner.get(&list), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn topic_search_and_detail_use_stable_ids_and_visible_project_counts() {
    project("", |owner, reporter, p| {
        let term = "qaclover42";
        let project = owner.post(
            "/api/v4/projects",
            json!({
                "name":"clover-example","visibility":"private","initialize_with_readme":true,
                "default_branch":"main","topics":[term]
            }),
        );
        assert_eq!(project["topics"], json!([term]));
        let search = format!("/api/v4/topics?search={term}");
        let hits = owner.get(&search);
        assert_eq!(hits.as_array().unwrap().len(), 1);
        assert_eq!(hits[0]["name"], term);
        assert_eq!(hits[0]["title"], term);
        assert_eq!(hits[0]["total_projects_count"], 1);
        let id = hits[0]["id"].as_i64().unwrap();
        let topic = format!("/api/v4/topics/{id}");
        assert_eq!(owner.get(&format!("{search}absent")), json!([]));
        assert_eq!(owner.get(&search), hits);
        assert_eq!(owner.get(&topic), hits[0]);
        owner.expect("GET", "/api/v4/topics?per_page=0", None, 400);
        assert_eq!(reporter.get(&search), json!([]));
        reporter.expect("GET", &topic, None, 404);
        let topics = |actor: Api<'_>| {
            let query = json!({
                "query":r#"query CheckTopic($search:String) {
                    __type(name:"Topic") { name }
                    topics(search:$search) { nodes { ...TopicFields } }
                }
                fragment TopicFields on Topic { __typename id name title avatarUrl }"#,
                "variables":{"search":term}
            });
            let body = actor.expect("POST", "/api/graphql", Some(query), 200);
            let result: Value = serde_json::from_str(&body).expect("topic response");
            assert!(result.get("errors").is_none(), "{result}");
            assert_eq!(result["data"]["__type"]["name"], "Topic");
            result["data"]["topics"]["nodes"].clone()
        };
        let visible = topics(owner);
        assert_eq!(visible[0]["__typename"], "Topic");
        assert_eq!(visible[0]["name"], hits[0]["name"]);
        assert_eq!(topics(reporter), json!([]));
        owner.put(p, json!({"topics":["aaa",term]}));
        assert_eq!(owner.get(&topic)["total_projects_count"], 2);
        assert_eq!(reporter.get(&topic), hits[0]);
        assert_eq!(reporter.get("/api/v4/topics?search=CLOVER"), hits);
        owner.put(p, json!({"topics":[]}));
        reporter.expect("GET", &topic, None, 404);
        assert_eq!(owner.get(&topic), hits[0]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_topic_links_show_only_visible_matches() {
    project("", |owner, reporter, p| {
        let term = "language/rust+web";
        let topic = "/explore/projects/topics/language%252Frust%252Bweb";
        let other = owner.post(
            "/api/v4/projects",
            json!({"name":"private-match","visibility":"private","topics":[term]}),
        );
        let other_id = other["id"].as_i64().unwrap();
        reporter.expect("GET", topic, None, 404);
        let topics = json!(["ab", "cde", "fgh", term, "untrusted <tag> & value"]);
        owner.put(p, json!({"topics":topics}));
        let overview = reporter.expect("GET", "/owner/gate", None, 200);
        assert!(overview.contains(r#"data-testid="project_topic_list""#));
        assert!(overview.contains(r#"aria-label="Show 2 more""#));
        assert!(overview.contains(&format!(r#"href="{topic}""#)));
        assert!(overview.contains(r#"title="untrusted &lt;tag&gt; &amp; value""#));
        assert!(!overview.contains("untrusted <tag>"));
        let visible = reporter.expect("GET", topic, None, 200);
        assert!(visible.contains("Projects with this topic"));
        assert!(visible.contains(r#"href="/owner/gate""#));
        assert!(!visible.contains("private-match"));
        let both = owner.expect("GET", topic, None, 200);
        assert!(both.contains(r#"href="/owner/private-match""#));
        assert!(both.contains(r#"href="/owner/gate""#));
        let filtered = owner.expect("GET", &format!("{topic}?name=gate"), None, 200);
        assert!(filtered.contains(r#"href="/owner/gate""#));
        assert!(!filtered.contains("private-match"));
        let short = owner.expect("GET", &format!("{topic}?name=ga"), None, 200);
        assert!(short.contains("Enter at least three characters"));
        owner.expect("GET", &format!("{topic}?page=0"), None, 400);
        let user = reporter.get("/api/v4/user");
        owner.expect("DELETE", &format!("{p}/members/{}", user["id"]), None, 204);
        reporter.expect("GET", topic, None, 404);
        owner.put(p, json!({"topics":[]}));
        owner.put(
            &format!("/api/v4/projects/{other_id}"),
            json!({"topics":[]}),
        );
        owner.expect("GET", topic, None, 404);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_settings_enforce_current_role_and_privileged_changes() {
    project("", |owner, member, p| {
        let path = format!("{p}/feature_flags_settings");
        let membership = format!("{p}/members/{}", member.get("/api/v4/user")["id"]);
        let role = |name: &str| json!({"minimum_role":name});
        member.expect("GET", &path, None, 403);
        assert_eq!(owner.get(&path), role("developer"));
        owner.put(&membership, json!({"access_level":30}));
        assert_eq!(member.get(&path), role("developer"));
        member.expect("PUT", &path, Some(role("maintainer")), 403);
        assert_eq!(owner.put(&path, role("maintainer")), role("maintainer"));
        for invalid in [json!({}), role("guest"), role("bogus")] {
            owner.expect("PUT", &path, Some(invalid), 400);
        }
        assert_eq!(member.get(&path), role("maintainer"));
        owner.put(&membership, json!({"access_level":40}));
        assert_eq!(member.put(&path, role("developer")), role("developer"));
        for privileged in ["owner", "no_one_allowed"] {
            owner.put(&path, role(privileged));
            member.expect("PUT", &path, Some(role("developer")), 403);
            assert_eq!(owner.get(&path), role(privileged));
        }
        assert_eq!(owner.put(&path, role("developer")), role("developer"));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_user_lists_are_project_scoped_and_follow_management_permissions() {
    project("", |owner, member, p| {
        let list = format!("{p}/feature_flags_user_lists");
        let body = json!({"name":"testers","user_xids":"blue,red"});
        member.expect("GET", &list, None, 403);
        assert_eq!(owner.get(&list), json!([]));
        owner.put(
            &format!("{p}/members/{}", member.get("/api/v4/user")["id"]),
            json!({"access_level":30}),
        );
        let created = member.post(&list, body.clone());
        assert_eq!(created["iid"], 1);
        assert_eq!(created["project_id"], owner.get(p)["id"]);
        assert_eq!(created["user_xids"], "blue,red");
        assert_eq!(
            owner.get(&format!("{list}?search=testers")),
            json!([created])
        );
        assert_eq!(owner.get(&format!("{list}?search=missing")), json!([]));
        owner.expect("POST", &list, Some(body.clone()), 400);
        let item = format!("{list}/{}", created["iid"]);
        for invalid in ["duplicate,duplicate", "one,,two", "one, two"] {
            owner.expect("PUT", &item, Some(json!({"user_xids":invalid})), 400);
        }
        let other = owner.post("/api/v4/projects", json!({"name":"other"}));
        let other_list = format!("/api/v4/projects/{}/feature_flags_user_lists", other["id"]);
        owner.expect("GET", &format!("{other_list}/1"), None, 404);
        let independent = owner.post(&other_list, body.clone());
        assert_eq!(independent["iid"], 1);
        assert_ne!(independent["id"], created["id"]);
        let edit = json!({"user_xids":"blue,green"});
        let setting = format!("{p}/feature_flags_settings");
        owner.put(&setting, json!({"minimum_role":"maintainer"}));
        member.expect("GET", &item, None, 403);
        member.expect("PUT", &item, Some(edit.clone()), 403);
        member.expect("DELETE", &item, None, 403);
        assert_eq!(owner.get(&item), created);
        let saved = owner.put(&item, edit.clone());
        assert_eq!(saved["user_xids"], "blue,green");
        assert_eq!(owner.get(&item), saved);
        assert_eq!(owner.put(&item, edit), saved);
        owner.expect("DELETE", &item, None, 204);
        owner.expect("GET", &item, None, 404);
        assert_eq!(owner.post(&list, body)["iid"], 2);
        assert_eq!(owner.get(&format!("{other_list}/1")), independent);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_persist_strategy_scopes_and_filter_on_enabled_state() {
    project("", |owner, member, p| {
        let list = format!("{p}/feature_flags");
        let body = json!({"name":"blue_bar","description":"Blue bar","version":"new_version_flag",
            "strategies":[{"name":"default","parameters":{},"scopes":[{"environment_scope":"*"}]}]});
        assert_eq!(owner.get(&list), json!([]));
        member.expect("GET", &list, None, 403);
        member.expect("POST", &list, Some(body.clone()), 403);
        owner.put(
            &format!("{p}/members/{}", member.get("/api/v4/user")["id"]),
            json!({"access_level":30}),
        );
        let created = member.post(&list, body.clone());
        assert_eq!(created["name"], "blue_bar");
        assert_eq!(created["active"], true);
        assert_eq!(created["strategies"][0]["parameters"], json!({}));
        assert_eq!(
            created["strategies"][0]["scopes"][0]["environment_scope"],
            "*"
        );
        let item = format!("{list}/blue_bar");
        assert_eq!(owner.get(&item), created);
        let enabled = format!("{list}?scope=enabled");
        let disabled = format!("{list}?scope=disabled");
        assert_eq!(owner.get(&enabled), json!([created]));
        assert_eq!(owner.get(&disabled), json!([]));
        owner.expect("GET", &format!("{list}?scope=all"), None, 400);
        for invalid in [
            body,
            json!({"name":"BAD_NAME"}),
            json!({"name":"next","version":"legacy"}),
            json!({"name":"next","strategies":[{"name":"other"}]}),
        ] {
            owner.expect("POST", &list, Some(invalid), 400);
        }
        let toggle = json!({"active":false});
        let settings = format!("{p}/feature_flags_settings");
        owner.put(&settings, json!({"minimum_role":"maintainer"}));
        member.expect("PUT", &item, Some(toggle.clone()), 403);
        member.expect("DELETE", &item, None, 403);
        assert_eq!(member.get(&item), created);
        let changed = owner.put(&item, toggle.clone());
        assert_eq!(changed["active"], false);
        assert_eq!(changed["strategies"], created["strategies"]);
        assert_eq!(owner.put(&item, toggle), changed);
        assert_eq!(owner.get(&item), changed);
        assert_eq!(owner.get(&enabled), json!([]));
        assert_eq!(owner.get(&disabled), json!([changed]));
        owner.put(&settings, json!({"minimum_role":"no_one_allowed"}));
        owner.expect("DELETE", &item, None, 403);
        owner.put(&settings, json!({"minimum_role":"owner"}));
        let removed: Value =
            serde_json::from_str(&owner.expect("DELETE", &item, None, 200)).unwrap();
        assert_eq!(removed, changed);
        owner.expect("GET", &item, None, 404);
        assert_eq!(owner.get(&list), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_restrict_audience_links_and_rollback_invalid_edits() {
    project("", |owner, _, p| {
        let other = owner.post("/api/v4/projects", json!({"name":"other"}));
        let audience = json!({"name":"testers","user_xids":"red,blue"});
        let foreign = owner.post(
            &format!("/api/v4/projects/{}/feature_flags_user_lists", other["id"]),
            audience.clone(),
        );
        let lists = format!("{p}/feature_flags_user_lists");
        let list = owner.post(&lists, audience);
        let flags = format!("{p}/feature_flags");
        let input = |id: &Value| {
            json!({"name":"targeted","strategies":[
            {"name":"gitlabUserList","user_list_id":id,"scopes":[{"environment_scope":"review/*"}]}]})
        };
        owner.expect("POST", &flags, Some(input(&foreign["id"])), 404);
        assert_eq!(owner.get(&flags), json!([]));
        let created = owner.post(&flags, input(&list["id"]));
        let item = format!("{flags}/targeted");
        let strategy = &created["strategies"][0];
        let scope = &strategy["scopes"][0];
        assert_eq!(strategy["user_list"]["id"], list["id"]);
        let users = format!("{lists}/{}", list["iid"]);
        owner.expect("DELETE", &users, None, 409);
        let edit = json!({"strategies":[{"id":strategy["id"],"scopes":[{"id":scope["id"],"environment_scope":"production"}]}]});
        let updated = owner.put(&item, edit);
        assert_eq!(
            updated["strategies"][0]["scopes"][0]["environment_scope"],
            "production"
        );
        owner.expect("PUT",&item,Some(json!({"active":false,"strategies":[
            {"id":strategy["id"],"_destroy":true},
            {"name":"flexibleRollout","parameters":{"groupId":"test","rollout":"101","stickiness":"default"}}
        ]})),400);
        assert_eq!(owner.get(&item), updated);
        owner.put(&users, json!({"user_xids":"green"}));
        assert_eq!(
            owner.get(&item)["strategies"][0]["user_list"]["user_xids"],
            "green"
        );
        let saved = owner.put(
            &item,
            json!({"strategies":[
                {"id":strategy["id"],"_destroy":true},
                {"name":"gradualRolloutUserId","parameters":{"groupId":"test","percentage":"50"}}
            ]}),
        );
        assert_eq!(saved["strategies"].as_array().unwrap().len(), 1);
        assert_eq!(saved["strategies"][0]["name"], "gradualRolloutUserId");
        owner.expect("DELETE", &users, None, 204);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_validate_encoded_parameters_before_saving_strategies() {
    project("", |owner, reader, p| {
        let flags = format!("{p}/feature_flags");
        let item = format!("{flags}/targeted");
        let duplicate = r#"{"userIds":"red","userIds":"blue"}"#;
        let create = |params: &str| json!({"name":"targeted","strategies":[{"name":"userWithId","parameters":params}]});
        reader.expect("POST", &flags, Some(create(duplicate)), 403);
        owner.expect("POST", &flags, Some(create(duplicate)), 400);
        assert_eq!(owner.get(&flags), json!([]));
        let users = json!({"userIds":"red,blue"});
        let saved = owner.post(&flags, create(&users.to_string()));
        let strategy = &saved["strategies"][0];
        assert_eq!(strategy["parameters"], users);

        let update = |params: &str| json!({"active":false,"strategies":[{"id":strategy["id"],"parameters":params}]});
        reader.expect("PUT", &item, Some(update(duplicate)), 403);
        for params in [duplicate, r#"{"userIds":"red,red"}"#, r#"{"userIds":[]}"#] {
            owner.expect("PUT", &item, Some(update(params)), 400);
            assert_eq!(owner.get(&item), saved);
        }

        let edited = owner.put(&item, update(r#"{"userIds":"blue"}"#));
        assert_eq!(edited["active"], false);
        assert_eq!(
            edited["strategies"][0]["parameters"],
            json!({"userIds":"blue"})
        );
        let retry = owner.put(&item, json!({"strategies":[{"id":strategy["id"]}]}));
        assert_eq!(retry["strategies"], edited["strategies"]);
        assert_eq!(owner.get(&item), retry);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn feature_flags_accept_rack_forms_with_encoded_parameters() {
    project("", |owner, _, p| {
        let flags = format!("{p}/feature_flags");
        let params = json!({"groupId":"beta","percentage":"20"});
        let form = url::form_urlencoded::Serializer::new(String::new())
            .append_pair("name", "targeted")
            .append_pair("strategies[][name]", "gradualRolloutUserId")
            .append_pair("strategies[][parameters]", &params.to_string())
            .finish();
        let (status, body) = super::request(
            owner.base,
            &flags,
            &["--header", &owner.user.private, "--data-raw", &form],
        );
        assert_eq!(status, 201);
        let saved: Value = serde_json::from_str(&body).unwrap();
        let strategy = &saved["strategies"][0];
        assert_eq!(strategy["parameters"], params);

        let item = format!("{flags}/targeted");
        let edit = json!({"id":strategy["id"],"name":"default"});
        owner.expect("PUT", &item, Some(json!({"strategies":[edit]})), 400);
        assert_eq!(owner.get(&item), saved);
        let reset = json!({"id":strategy["id"],"name":"default","parameters":"{}"});
        let updated = owner.put(&item, json!({"strategies":[reset]}));
        assert_eq!(updated["strategies"][0]["parameters"], json!({}));
        assert_eq!(owner.get(&item), updated);
    });
}

fn lint_option(owner: Api<'_>, project: &str, option: &str) -> Value {
    let content = format!("qa_lint:\n  script: echo lint_ok\n  {option}\n");
    let body = owner.expect(
        "POST",
        &format!("{project}/ci/lint"),
        Some(json!({
            "content": content, "dry_run": false, "include_jobs": false
        })),
        200,
    );
    serde_json::from_str(&body).expect("CI lint response")
}

fn valid_lint_job(owner: Api<'_>, project: &str, option: &str) -> Value {
    let lint = lint_option(owner, project, option);
    assert_eq!(lint["valid"], true, "{lint}");
    assert_eq!(lint["errors"], json!([]));
    let merged: Value = yaml_serde::from_str(lint["merged_yaml"].as_str().expect("merged_yaml"))
        .expect("merged YAML");
    merged["qa_lint"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn lint_accepts_and_preserves_service_images() {
    project("", |owner, _, p| {
        assert!(valid_lint_job(owner, p, "").get("services").is_none());
        let job = valid_lint_job(owner, p, r#"services: ["redis:7"]"#);
        assert_eq!(job["services"], json!(["redis:7"]));
        assert_eq!(lint_option(owner, p, "services: ['']")["valid"], false);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn lint_accepts_and_preserves_a_bounded_retry_count() {
    project("", |owner, _, p| {
        assert!(valid_lint_job(owner, p, "").get("retry").is_none());
        for count in 0..=2 {
            let job = valid_lint_job(owner, p, &format!("retry: {count}"));
            assert_eq!(job["retry"], count);
        }
        for invalid in ["retry: -1", "retry: 3", "retry: true"] {
            assert_eq!(lint_option(owner, p, invalid)["valid"], false);
        }
    });
}

const RETRY_JOB: &str = r#"check:
  script: exit 1
  services: ["redis:7"]
  retry: 2
  rules:
    - if: '$CI_PIPELINE_SOURCE == "api"'
"#;

fn retry_runner_claim(owner: Api<'_>, project: &str) -> Value {
    let runner = owner.post(
        "/api/v4/user/runners",
        json!({
            "runner_type":"project_type","project_id":owner.get(project)["id"],"run_untagged":true
        }),
    );
    json!({"token":runner["token"],"system_id":"s_retry_test"})
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn manually_retrying_a_canceled_job_counts_toward_automatic_retries() {
    project(RETRY_JOB, |owner, _, p| {
        let url = pipeline(owner, p);
        let jobs = format!("{url}/jobs");
        let first = owner.get(&jobs)[0]["id"].clone();
        let retry = |id: &Value| owner.post(&format!("{p}/jobs/{id}/retry"), json!({}));
        owner.post(&format!("{p}/jobs/{first}/cancel"), json!({}));
        let manual = retry(&first);

        let claim = retry_runner_claim(owner, p);
        let path = "/api/v4/jobs/request";
        let fail = || {
            let job = owner.post(path, claim.clone());
            owner.expect(
                "PUT",
                &format!("/api/v4/jobs/{}", job["id"]),
                Some(json!({"token":job["token"],"state":"failed","failure_reason":"script_failure"})),
                200,
            );
            job["id"].clone()
        };
        assert_eq!(fail(), manual["id"]);
        let automatic = fail();
        assert_ne!(automatic, manual["id"]);
        owner.expect("POST", path, Some(claim.clone()), 204);
        assert_eq!(owner.get(&url)["status"], "failed");

        let extra = retry(&automatic);
        assert_eq!(fail(), extra["id"]);
        owner.expect("POST", path, Some(claim), 204);
        assert_eq!(owner.get(&url)["status"], "failed");
        let history = owner.get(&format!("{jobs}?include_retried=true"));
        assert_eq!(history.as_array().expect("attempts").len(), 4);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn failing_runner_jobs_exhaust_retries_without_losing_services() {
    project(RETRY_JOB, |owner, _, p| {
        let url = pipeline(owner, p);
        let claim = retry_runner_claim(owner, p);
        let path = "/api/v4/jobs/request";
        let mut previous = 0;
        for _ in 0..3 {
            let job = owner.post(path, claim.clone());
            let id = job["id"].as_i64().expect("assigned job ID");
            assert!(id > previous);
            previous = id;
            assert_eq!(job["services"], json!([{"name":"redis:7"}]));
            let report =
                json!({"token":job["token"],"state":"failed","failure_reason":"script_failure"});
            for _ in 0..2 {
                owner.expect(
                    "PUT",
                    &format!("/api/v4/jobs/{id}"),
                    Some(report.clone()),
                    200,
                );
            }
        }
        owner.expect("POST", path, Some(claim), 204);
        assert_eq!(owner.get(&url)["status"], "failed");
        let jobs = owner.get(&format!("{url}/jobs?include_retried=true"));
        assert_eq!(jobs.as_array().expect("attempts").len(), 3);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn workflow_rules_replace_implicit_branch_filters_for_merge_requests() {
    project("", |owner, _, p| {
        let mr_rule = "    - if: $CI_MERGE_REQUEST_IID\n";
        let branch_rule = "    - if: $CI_COMMIT_BRANCH\n";
        for (branch, rules, eligible) in [
            ("both", format!("{mr_rule}{branch_rule}"), true),
            ("mr-only", mr_rule.into(), true),
            ("branch-only", branch_rule.into(), false),
            ("implicit", String::new(), false),
        ] {
            let workflow = if rules.is_empty() {
                String::new()
            } else {
                format!("workflow:\n  rules:\n{rules}")
            };
            let config = format!(
                r#"{workflow}test_job:
  script: echo hello
branch_job:
  script: echo branch
  only: [branches]
excluded:
  script: echo excluded
  except: [merge_requests]
"#
            );
            owner.post(
                &format!("{p}/repository/commits"),
                json!({
                    "branch":branch, "start_branch":"main", "commit_message":"CI",
                    "actions":[{"action":"create","file_path":".gitlab-ci.yml","content":config}]
                }),
            );
            let mr = owner.post(
                &format!("{p}/merge_requests"),
                json!({
                    "source_branch":branch, "target_branch":"main", "title":branch
                }),
            );
            let list = format!("{p}/merge_requests/{}/pipelines", mr["iid"]);
            if !eligible {
                owner.expect("POST", &list, Some(json!({})), 400);
                continue;
            }
            let commit = owner.post(
                &format!("{p}/repository/commits"),
                json!({
                    "branch":branch,"commit_message":"Push",
                    "actions":[{"action":"create","file_path":"sample","content":"updated"}]
                }),
            );
            let pipeline = super::wait_for(15, "the push's merge request pipeline", || {
                owner
                    .get(&list)
                    .as_array()?
                    .iter()
                    .find(|row| row["sha"] == commit["id"])
                    .cloned()
            });
            let jobs = owner.get(&format!("{p}/pipelines/{}/jobs", pipeline["id"]));
            assert_eq!(jobs.as_array().expect("jobs").len(), 1);
            assert_eq!(jobs[0]["name"], "test_job");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn skipping_branch_pipelines_for_open_mrs_is_independent_of_source_removal() -> anyhow::Result<()> {
    use anyhow::Context;

    let config = format!(
        "workflow:\n  rules:\n    - if: $CI_MERGE_REQUEST_IID\n    - if: $CI_COMMIT_BRANCH\n{GATE}"
    );
    project_with_server(&config, |owner, reporter, p, _, root, _app| {
        let project = owner.get(p);
        let path = project["path_with_namespace"]
            .as_str()
            .context("missing project path")?;
        let work = root.join("checkout");
        let remote = format!("{}/{path}.git", owner.base);
        checked(owner.user.git(root).args(["clone", &remote]).arg(&work));
        let git = |args: &[&str]| checked(owner.user.git(&work).args(args));
        git(&["checkout", "-b", "topic"]);
        let push = |message: &str, expected: &[&str]| -> std::io::Result<()> {
            std::fs::write(work.join("sample"), message)?;
            git(&["add", "sample"]);
            git(&["commit", "-m", message]);
            git(&["push", "origin", "topic"]);
            let sha = super::transport::revision(owner.user, &work, "HEAD");
            let list = format!("{p}/pipelines?sha={sha}");
            let rows = super::wait_for(15, message, || match owner.get(&list) {
                Value::Array(rows) if rows.len() >= expected.len() => Some(rows),
                _ => None,
            });
            assert_eq!(rows.len(), expected.len(), "{message}");
            for &source in expected {
                assert!(
                    rows.iter()
                        .any(|row| row["sha"] == sha && row["source"] == source),
                    "{message}: missing {source}"
                );
            }
            Ok(())
        };
        let settings = |skip: bool, remove: bool| -> serde_json::Result<()> {
            let detail = owner.get(p);
            assert_eq!(detail["remove_source_branch_after_merge"], remove);
            assert_eq!(detail["ci_skip_branch_pipelines_for_mrs"], skip);
            let reporter_detail = reporter.get(p);
            assert!(
                reporter_detail
                    .get("ci_skip_branch_pipelines_for_mrs")
                    .is_none()
            );
            assert!(reporter_detail.get("group_runners_enabled").is_none());
            let query = json!({
                "query":"query($path: ID!) { project(fullPath: $path) { ciCdSettings { skipBranchPipelinesForMrs } } }",
                "variables":{"path":path}
            });
            let body = owner.expect("POST", "/api/graphql", Some(query), 200);
            let graph: Value = serde_json::from_str(&body)?;
            assert!(graph.get("errors").is_none(), "{graph}");
            assert_eq!(
                graph["data"]["project"]["ciCdSettings"]["skipBranchPipelinesForMrs"],
                skip
            );
            Ok(())
        };

        settings(false, true)?;
        owner.put(p, json!({"ci_skip_branch_pipelines_for_mrs":true}));
        push("No merge request", &["push"])?;
        let mr = owner.post(
            &format!("{p}/merge_requests"),
            json!({"source_branch":"topic","target_branch":"main","title":"Topic"}),
        );
        assert_eq!(mr["force_remove_source_branch"], true);
        let disable = json!({"ci_skip_branch_pipelines_for_mrs":false});
        reporter.expect("PUT", p, Some(disable.clone()), 403);
        settings(true, true)?;
        push("Open merge request", &["merge_request_event"])?;
        owner.put(p, json!({"remove_source_branch_after_merge":false}));
        settings(true, false)?;
        push("Keep source branch", &["merge_request_event"])?;
        owner.put(p, disable);
        settings(false, false)?;
        let both = ["merge_request_event", "push"];
        push("Reenable branch pipelines", &both)?;
        let detail = format!("{p}/merge_requests/{}", mr["iid"]);
        assert_eq!(owner.get(&detail)["force_remove_source_branch"], true);
        owner.put(p, json!({"remove_source_branch_after_merge":true}));
        settings(false, true)?;
        push("Restore removal default", &both)?;
        owner.put(&detail, json!({"state_event":"close"}));
        owner.put(p, json!({"skip_branch_pipelines_for_mrs":true}));
        settings(true, true)?;
        push("Closed merge request", &["push"])?;
        Ok(())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn invalid_yaml_persists_failed_automatic_merge_request_pipelines() {
    project_with_server("", |owner, _, p, db, root, app| {
        let commits = format!("{p}/repository/commits");
        owner.post(&commits, json!({
            "branch":"topic", "start_branch":"main", "commit_message":"CI",
            "actions":[{"action":"create","file_path":".gitlab-ci.yml","content":"invalid: yaml: [content\n"}]
        }));
        let mr = owner.post(
            &format!("{p}/merge_requests"),
            json!({
                "source_branch":"topic", "target_branch":"main", "title":"Invalid CI"
            }),
        );
        let list = format!("{p}/merge_requests/{}/pipelines", mr["iid"]);
        let commit = owner.post(
            &commits,
            json!({
                "branch":"topic","commit_message":"Push",
                "actions":[{"action":"create","file_path":"sample","content":"updated"}]
            }),
        );
        let sha = commit["id"].as_str().expect("commit SHA");
        let filters = format!("{p}/pipelines?sha={sha}");
        let expected = super::wait_for(15, "both failed pipelines", || {
            let rows = owner.get(&filters);
            (rows.as_array()?.len() == 2).then_some(rows)
        });
        let project_path = owner.get(p)["path_with_namespace"].clone();
        let verify = |owner: Api<'_>| {
            let rows = owner.get(&filters);
            assert_eq!(rows.as_array().expect("failed pipelines").len(), 2);
            assert_eq!(owner.get(&format!("{filters}&yaml_errors=false")), rows);
            assert_eq!(owner.get(&format!("{filters}&yaml_errors=true")), json!([]));
            for source in ["merge_request_event", "push"] {
                let pipeline = rows
                    .as_array()
                    .expect("failed pipelines")
                    .iter()
                    .find(|row| row["source"] == source)
                    .expect("source");
                let original = expected
                    .as_array()
                    .expect("initial pipelines")
                    .iter()
                    .find(|row| row["source"] == source)
                    .expect("initial source");
                assert_eq!(pipeline["id"], original["id"]);
                assert_eq!(pipeline["status"], "failed");
                assert_eq!(pipeline["sha"], commit["id"]);
                let path = format!("{p}/pipelines/{}", pipeline["id"]);
                let detail = owner.get(&path);
                assert_eq!(detail.get("yaml_errors"), Some(&Value::Null));
                assert_eq!(owner.get(&format!("{path}/jobs")), json!([]));
                assert!(
                    detail["config_error"]
                        .as_str()
                        .is_some_and(|message| !message.is_empty())
                );
                let query = json!({
                    "query": "query($path: ID!, $iid: ID!) {
                        project(fullPath: $path) {
                            pipeline(iid: $iid) {
                                source status failureReason yamlErrors yamlErrorMessages
                                errorMessages { nodes { content } }
                            }
                        }
                    }",
                    "variables":{"path":project_path, "iid":pipeline["iid"].to_string()}
                });
                let body = owner.expect("POST", "/api/graphql", Some(query), 200);
                let graph: Value = serde_json::from_str(&body).expect("pipeline response");
                assert!(graph.get("errors").is_none(), "{graph}");
                assert_eq!(
                    graph["data"]["project"]["pipeline"],
                    json!({
                        "source":source, "status":"FAILED",
                        "failureReason":"The pipeline failed due to an error on the CI/CD configuration file.",
                        "yamlErrors":false, "yamlErrorMessages":null,
                        "errorMessages":{"nodes":[{"content":detail["config_error"]}]}
                    })
                );
                if source == "merge_request_event" {
                    assert_eq!(owner.get(&list)[0]["id"], pipeline["id"]);
                }
            }
        };
        verify(owner);
        owner.expect("POST", &list, Some(json!({})), 400);
        drop(app);
        let (_app, restarted) = serve(db.forge(), root);
        verify(Api::new(&restarted, owner.user));
    });
}

fn delete_unmodified(api: Api<'_>, path: &str, date: &str) -> u16 {
    super::request(
        api.base,
        path,
        &[
            "--header",
            &api.user.private,
            "-X",
            "DELETE",
            "--header",
            &format!("If-Unmodified-Since: {date}"),
        ],
    )
    .0
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleting_a_trigger_respects_the_last_update_across_restarts() {
    project_with_server("", |owner, _, p, db, root, app| {
        let collection = format!("{p}/triggers");
        let trigger = owner.post(&collection, json!({"description":"original"}));
        let path = format!("{collection}/{}", trigger["id"]);
        owner.put(&path, json!({"description":"updated"}));
        let verify = |api: Api<'_>| {
            assert_eq!(api.get(&path)["description"], "updated");
            let list = api.get(&collection);
            assert_eq!(list[0]["id"], trigger["id"]);
            assert_eq!(list[0]["description"], "updated");
        };
        assert_eq!(
            delete_unmodified(owner, &path, "Sat, 01 Jan 2000 00:00:00 GMT"),
            412
        );
        verify(owner);
        drop(app);
        let (_app, restarted) = serve(db.forge(), root);
        let owner = Api::new(&restarted, owner.user);
        verify(owner);
        assert_eq!(
            delete_unmodified(owner, &path, "Sun, 01 Jan 2040 00:00:00 GMT"),
            204
        );
        owner.expect("GET", &path, None, 404);
        let other = owner.post(&collection, json!({"description":"other"}));
        owner.expect(
            "DELETE",
            &format!("{collection}/{}", other["id"]),
            None,
            204,
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_pipeline_order_fields_sort_by_public_values_in_both_directions() {
    project(GATE, |owner, member, p| {
        let member_id = member.get("/api/v4/user")["id"].clone();
        owner.put(
            &format!("{p}/members/{member_id}"),
            json!({"access_level":30}),
        );
        owner.post(
            &format!("{p}/repository/branches"),
            json!({"branch":"z-last","ref":"main"}),
        );
        let path = format!("{p}/pipeline");
        let first = member.post(&path, json!({"ref":"z-last"}))["id"].clone();
        let second = owner.post(&path, json!({"ref":"main"}))["id"].clone();
        owner.expect(
            "POST",
            &format!("{p}/pipelines/{second}/cancel"),
            Some(json!({})),
            200,
        );
        let list = format!("{p}/pipelines?source=api");
        for (field, ascending) in [
            ("id", [&first, &second]),
            ("ref", [&second, &first]),
            ("updated_at", [&first, &second]),
            ("status", [&second, &first]),
            ("user_id", [&second, &first]),
        ] {
            for (sort, expected) in [("asc", ascending), ("desc", [ascending[1], ascending[0]])] {
                let rows = owner.get(&format!("{list}&order_by={field}&sort={sort}"));
                assert_eq!([&rows[0]["id"], &rows[1]["id"]], expected, "{field} {sort}");
            }
        }
        owner.expect("GET", &format!("{list}&order_by=not_a_field"), None, 400);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_pipeline_filters_apply_before_counting_and_pagination() {
    project(GATE, |owner, _, p| {
        let triggers = format!("{p}/triggers");
        let primary = owner.post(&triggers, json!({"description":"primary"}));
        let other = owner.post(&triggers, json!({"description":"other"}));
        let first = launch_trigger(owner, p, &primary);
        let second = launch_trigger(owner, p, &primary);
        let third = launch_trigger(owner, p, &other);
        let list = format!("{p}/pipelines?source=trigger");
        let filtered = |query: &str| owner.get(&format!("{list}&{query}"));
        let selected = filtered(&format!("ids={},{}", first["id"], third["id"]));
        assert_eq!(selected.as_array().expect("pipeline IDs").len(), 2);
        assert_eq!(selected[0]["id"], third["id"]);
        assert_eq!(selected[1]["id"], first["id"]);
        let all = owner.get(&list);
        assert_eq!(all.as_array().expect("trigger pipelines").len(), 3);
        for query in ["name=%20", "username=", "ref=", "sha=%20"] {
            assert_eq!(filtered(query), all, "{query}");
        }
        let file = tempfile::NamedTempFile::new().expect("headers");
        let page = |query: &str, page: u32, total: &str, next: &str| {
            let path = format!("{list}&{query}&per_page=1&page={page}");
            let (status, headers, body) = super::request_with_headers(
                owner.base,
                &path,
                &["--header", &owner.user.private],
                file.path(),
            );
            assert_eq!(status, 200);
            assert_eq!(super::header_value(&headers, "x-total"), Some(total));
            assert_eq!(super::header_value(&headers, "x-next-page"), Some(next));
            serde_json::from_str::<Value>(&body).expect("filtered pipelines")
        };
        let iid = format!("iids={}", second["iid"]);
        assert_eq!(page(&iid, 1, "1", ""), json!([all[1]]));
        assert_eq!(page(&iid, 2, "1", ""), json!([]));
        let blank = "name=%20&username=&ref=&sha=%20";
        assert_eq!(page(blank, 2, "3", "3"), json!([all[1]]));
        assert_eq!(page(blank, 3, "3", ""), json!([all[2]]));
        for query in [
            "username=absent-qa-actor",
            "name=no-such-pipeline",
            "scope=running",
            "yaml_errors=true",
            "created_before=2000-01-01T00:00:00Z",
            "updated_before=2000-01-01T00:00:00Z",
            "created_after=2040-01-01T00:00:00Z",
            "updated_after=2040-01-01T00:00:00Z",
            "ref=not-a-branch",
            "status=running",
        ] {
            assert_eq!(filtered(query), json!([]), "{query}");
        }
        let matches = filtered(
            "username=owner&yaml_errors=false&created_after=2000-01-01T00:00:00Z&updated_before=2040-01-01T00:00:00Z",
        );
        assert_eq!(matches.as_array().expect("matching filters").len(), 3);
        assert_eq!(filtered("scope=branches"), json!([matches[0]]));
        owner.expect("GET", &format!("{list}&ids=broken"), None, 400);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn stale_pipeline_delete_preserves_the_run_and_jobs() {
    project(GATE, |owner, reporter, p| {
        let path = pipeline(owner, p);
        let jobs = format!("{path}/jobs");
        let before = owner.get(&jobs);
        let stale = "Sat, 01 Jan 2000 00:00:00 GMT";
        assert_eq!(delete_unmodified(reporter, &path, stale), 403);
        assert_eq!(delete_unmodified(owner, &path, stale), 412);
        assert_eq!(owner.get(&path)["status"], "manual");
        assert_eq!(owner.get(&jobs)[0]["id"], before[0]["id"]);
        owner.expect("DELETE", &path, None, 204);
        owner.expect("GET", &path, None, 404);
        owner.expect("GET", &jobs, None, 404);
        let other = pipeline(owner, p);
        assert_eq!(
            delete_unmodified(owner, &other, "Sun, 01 Jan 2040 00:00:00 GMT"),
            204
        );
        owner.expect("GET", &other, None, 404);
    });
}
