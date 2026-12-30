use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::io::Write;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_and_merge_request_time_tracking_matches_the_sidebar() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let bytes = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&bytes).unwrap().trim();
        let mut file = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(file, "Authorization: Bearer {token}").unwrap();
        let arg = format!("@{}", file.path().display());
        (file, arg)
    };
    let (_owner_file, owner) = account("owner");
    let (_dev_file, dev) = account("developer");
    let (_reporter_file, reporter) = account("reporter");
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, path: &str, data: Option<Value>, expected| {
        let mut args = Vec::new();
        if !actor.is_empty() {
            args.extend(["-H", actor]);
        }
        let body = data.map(|data| data.to_string());
        if let Some(data) = body.as_deref() {
            args.extend(["--json", data]);
        }
        let (status, response) = request(&base, path, &args);
        assert_eq!(status, expected, "{path} {response}");
        serde_json::from_str::<Value>(&response).unwrap_or(Value::Null)
    };
    let post = |path: &str, data| api(&owner, path, Some(data), 201);
    let project = post(
        "/api/v4/projects",
        json!({
            "name":"timing","initialize_with_readme":true,"default_branch":"main","visibility":"public"
        }),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    for (actor, level) in [(&dev, 30), (&reporter, 20)] {
        let id = api(actor, "/api/v4/user", None, 200)["id"].clone();
        post(
            &format!("{scope}/members"),
            json!({"user_id":id,"access_level":level}),
        );
    }
    post(&format!("{scope}/issues"), json!({"title":"Issue"}));
    post(
        &format!("{scope}/issues"),
        json!({"title":"Hidden","confidential":true}),
    );
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"sample","ref":"main"}),
    );
    post(
        &format!("{scope}/repository/files/example"),
        json!({"branch":"sample","content":"Sample","commit_message":"Add sample"}),
    );
    let review = post(
        &format!("{scope}/merge_requests"),
        json!({"title":"Review","source_branch":"sample","target_branch":"main"}),
    );
    api("", &format!("{scope}/issues/2/time_stats"), None, 404);

    for (kind, node) in [("issues", "WorkItemTimelog"), ("merge_requests", "Timelog")] {
        let path = format!("{scope}/{kind}/1");
        let read = || api("", &format!("{path}/time_stats"), None, 200);
        let check_mr = |expected: &Value| {
            if kind == "merge_requests" {
                assert_eq!(&read(), expected);
                let detail = api(&reporter, &path, None, 200);
                assert_eq!(&detail["time_stats"], expected);
                let list = api(&owner, &format!("{scope}/merge_requests"), None, 200);
                assert_eq!(list[0]["id"], detail["id"]);
                assert_eq!(&list[0]["time_stats"], expected);
            }
        };
        let write = |actor: &str, endpoint: &str, entry: Value, status| {
            api(actor, &format!("{path}/{endpoint}"), Some(entry), status)
        };
        let log_query =
            r#"timelogs { __typename count totalSpentTime nodes { ...TimelogFragment } }"#;
        let selection = if kind == "issues" {
            format!(
                "namespace(fullPath:$fullPath) {{ workItem(iid:$iid) {{ features {{ timeTracking {{ type timeEstimate totalTimeSpent humanReadableAttributes {{ timeEstimate totalTimeSpent }} {log_query} }} }} }} }}"
            )
        } else {
            format!(
                "project(fullPath:$fullPath) {{ mergeRequest(iid:$iid) {{ timeEstimate humanTimeEstimate totalTimeSpent humanTotalTimeSpent {log_query} }} }}"
            )
        };
        let query = format!(
            r#"query($fullPath:ID!, $iid:String!) {{ {selection} }}
            fragment TimelogFragment on {node} {{
                __typename id timeSpent user {{ id name }} spentAt note {{ id body }} summary
                userPermissions {{ deleteTimelog @gl_introduced(version: "19.6.0") }}
            }}"#
        );
        let graphql = |actor: &str| {
            let response = api(
                actor,
                "/api/graphql",
                Some(json!({
                    "query":query,"variables":{"fullPath":project["path_with_namespace"],"iid":"1"}
                })),
                200,
            );
            assert!(response.get("errors").is_none(), "{response}");
            let key = if kind == "issues" {
                "/data/namespace/workItem/features/timeTracking"
            } else {
                "/data/project/mergeRequest"
            };
            response.pointer(key).unwrap().clone()
        };
        let empty = json!({"time_estimate":0,"total_time_spent":0,"human_time_estimate":null,"human_total_time_spent":null});
        assert_eq!(read(), empty);
        assert_eq!(graphql(&owner)["timelogs"]["nodes"], json!([]));
        write(
            &reporter,
            "time_estimate",
            json!({"duration":"1d"}),
            if kind == "issues" { 200 } else { 403 },
        );
        write(&owner, "time_estimate", json!({"duration":"-1h"}), 400);
        check_mr(&empty);
        let estimate = write(&dev, "time_estimate", json!({"duration":"1w2d3h4m5s"}), 200);
        assert_eq!(estimate["time_estimate"], 212645);
        assert_eq!(estimate["human_time_estimate"], "1w 2d 3h 4m 5s");
        check_mr(&estimate);
        for invalid in ["bad", "0", "-1h", "5y"] {
            write(&owner, "add_spent_time", json!({"duration":invalid}), 400);
        }
        let spent = write(
            &owner,
            "add_spent_time",
            json!({"duration":"1h30m","summary":"Review"}),
            201,
        );
        assert_eq!(spent["total_time_spent"], 5400);
        check_mr(&spent);
        let actual = write(&dev, "add_spent_time", json!({"duration":"-15m"}), 201);
        assert_eq!(read(), actual);
        assert_eq!(actual["human_total_time_spent"], "1h 15m");
        assert_eq!(actual["total_time_spent"], 4500);
        assert_eq!(actual["time_estimate"], 212645);
        check_mr(&actual);
        let current = graphql(&dev);
        assert_eq!(current["timeEstimate"], 212645);
        assert_eq!(current["totalTimeSpent"], 4500);
        if kind == "issues" {
            assert_eq!(current["type"], "TIME_TRACKING");
            let issue = api(
                &dev,
                "/api/graphql",
                Some(json!({
                    "query":"query($path:ID!){project(fullPath:$path){issue(iid:\"1\"){totalTimeSpent humanTotalTimeSpent timelogs(first:1){count nodes{timeSpent}}}}}",
                    "variables":{"path":project["path_with_namespace"]}
                })),
                200,
            );
            assert_eq!(
                issue["data"]["project"]["issue"],
                json!({
                    "totalTimeSpent":4500, "humanTotalTimeSpent":"1h 15m",
                    "timelogs":{"count":2,"nodes":[{"timeSpent":-900}]}
                }),
                "{issue}"
            );
            assert_eq!(
                current["humanReadableAttributes"]["timeEstimate"],
                "1w 2d 3h 4m 5s"
            );
        } else {
            assert_eq!(current["humanTotalTimeSpent"], "1h 15m");
        }
        let logs = &current["timelogs"];
        assert_eq!(logs["count"], 2);
        assert_eq!(logs["totalSpentTime"], "4500");
        assert_eq!(logs["__typename"], format!("{node}Connection"));
        let nodes = &logs["nodes"];
        assert_eq!(nodes[0]["__typename"], node);
        assert!(
            nodes[0]["id"]
                .as_str()
                .unwrap()
                .starts_with("gid://gitlab/Timelog/")
        );
        assert_eq!(nodes[0]["timeSpent"], -900);
        assert_eq!(nodes[0]["user"]["name"], "developer");
        assert!(nodes[0]["note"].is_null());
        assert!(nodes[0]["spentAt"].is_string());
        assert_eq!(nodes[1]["summary"], "Review");
        assert_eq!(nodes[0]["userPermissions"]["deleteTimelog"], true);
        assert_eq!(nodes[1]["userPermissions"]["deleteTimelog"], false);
        assert_eq!(
            graphql("")["timelogs"]["nodes"][0]["userPermissions"]["deleteTimelog"],
            false
        );
        assert_eq!(
            graphql(&owner)["timelogs"]["nodes"][0]["userPermissions"]["deleteTimelog"],
            true
        );
        let cleared = write(&owner, "reset_spent_time", json!({}), 200);
        assert_eq!(cleared, estimate);
        check_mr(&cleared);
        write(&owner, "reset_time_estimate", json!({}), 200);
        assert_eq!(read(), empty);
        check_mr(&empty);
        let reset = graphql(&owner);
        assert_eq!(reset["timelogs"]["count"], 3);
        assert_eq!(reset["timelogs"]["nodes"][0]["timeSpent"], -4500);
    }

    let mutate = |actor: &str, query: &str, input: Value| {
        api(
            actor,
            "/api/graphql",
            Some(json!({"query":query,"variables":{"input":input}})),
            200,
        )
    };
    let estimate = "mutation($input:MergeRequestUpdateInput!){mergeRequestUpdate(input:$input){errors mergeRequest{id timeEstimate humanTimeEstimate}}}";
    let input = json!({"projectPath":"owner/timing","iid":"1","timeEstimate":"1h 30m"});
    assert!(!mutate(&reporter, estimate, input.clone())["errors"].is_null());
    let saved = mutate(&dev, estimate, input);
    assert_eq!(
        saved["data"]["mergeRequestUpdate"]["mergeRequest"]["timeEstimate"],
        5400
    );
    let create = "mutation($input:TimelogCreateInput!){timelogCreate(input:$input){errors timelog{id summary timeSpent spentAt issue{id humanTotalTimeSpent timelogs{count}} mergeRequest{id totalTimeSpent}}}}";
    let mut input = json!({"issuableId":format!("gid://gitlab/MergeRequest/{}",review["id"]),
        "timeSpent":"30m","summary":"Review changes","spentAt":"2025-06-12T14:00:00Z"});
    assert!(!mutate(&reporter, create, input.clone())["errors"].is_null());
    let saved = mutate(&owner, create, input.clone());
    let log = &saved["data"]["timelogCreate"]["timelog"];
    assert_eq!(log["mergeRequest"]["totalTimeSpent"], 1800);
    assert_eq!(log["summary"], "Review changes");
    assert!(log["issue"].is_null());
    assert_eq!(log["spentAt"], "2025-06-12T14:00:00Z");
    input["timeSpent"] = json!("-31m");
    let invalid = mutate(&dev, create, input);
    assert!(invalid["data"]["timelogCreate"]["errors"][0].is_string());
    let delete = "mutation($input:TimelogDeleteInput!){timelogDelete(input:$input){errors timelog{id mergeRequest{id totalTimeSpent}}}}";
    let input = json!({"id":log["id"]});
    assert!(!mutate(&dev, delete, input.clone())["errors"].is_null());
    let stats = format!("{scope}/merge_requests/1/time_stats");
    assert_eq!(api(&owner, &stats, None, 200)["total_time_spent"], 1800);
    let deleted = mutate(&owner, delete, input.clone());
    assert_eq!(
        deleted["data"]["timelogDelete"]["timelog"]["mergeRequest"]["totalTimeSpent"],
        0
    );
    assert!(!mutate(&owner, delete, input)["errors"].is_null());
    assert_eq!(api(&owner, &stats, None, 200)["total_time_spent"], 0);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_timelogs_throttle_parent_touches_without_delaying_totals() {
    let scratch = tempfile::tempdir().expect("test directory");
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = super::GitAccount::create(&postgres, root, &base, "owner");
    let api = super::Api::new(&base, &owner);
    let project = api.post("/api/v4/projects", json!({"name":"timing"}));
    let issues = format!("/api/v4/projects/{}/issues", project["id"]);
    let issue = api.post(&issues, json!({"title":"Timed"}));
    let path = format!("{issues}/{}", issue["iid"]);
    let spend = format!("{path}/add_spent_time");
    let stamp = || {
        api.get(&path)["updated_at"]
            .as_str()
            .expect("timestamp")
            .to_owned()
    };
    let add = |duration| api.post(&spend, json!({"duration":duration}))["total_time_spent"].clone();
    assert_eq!(add("1h"), 3600);
    let first = stamp();
    assert_eq!(add("1h"), 7200);
    assert_eq!(stamp(), first);

    // Advance the age of the only issue without sleeping for a minute.
    checked(std::process::Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        postgres.dsn.as_str(),
        "-c",
        "UPDATE issues SET updated_at=now()-interval '67 seconds'",
    ]));
    let aged = stamp();
    api.expect("POST", &spend, Some(json!({"duration":"-1w"})), 400);
    assert_eq!(
        api.get(&format!("{path}/time_stats"))["total_time_spent"],
        7200
    );
    assert_eq!(stamp(), aged);
    assert_eq!(add("1h"), 10800);
    let touched = stamp();
    assert!(touched > aged);
    assert_eq!(add("-1h"), 7200);
    assert_eq!(stamp(), touched);
    api.expect(
        "POST",
        &format!("{path}/reset_spent_time"),
        Some(json!({})),
        200,
    );
    assert_eq!(stamp(), touched);
    assert_eq!(
        api.get(&format!("{path}/time_stats"))["total_time_spent"],
        0
    );
}
