use super::{deploy_keys::api, paired::with_project};
use serde_json::{Value, json};
use std::{
    env, fs,
    time::{Duration, Instant, SystemTime},
};
use tempfile::NamedTempFile;

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn browser_queries_on_private_project() {
    with_project(
        json!({
            "visibility":"private","default_branch":"main","initialize_with_readme":true
        }),
        exercise,
    );
}

struct ExpectedDiff<'a> {
    review: i64,
    iid: i64,
    project: i64,
    base: &'a str,
    head: &'a str,
}

impl ExpectedDiff<'_> {
    // Poll the REST diff snapshot, independently of the GraphQL blob filter.
    fn ready(&self, row: &Value) -> bool {
        let refs = &row["diff_refs"];
        row["id"] == self.review
            && row["iid"] == self.iid
            && row["project_id"] == self.project
            && row["sha"] == self.head
            && refs["base_sha"] == self.base
            && refs["start_sha"] == self.base
            && refs["head_sha"] == self.head
    }

    fn wait(
        &self,
        timeout: Duration,
        mut observe: impl FnMut() -> Value,
        elapsed: impl Fn() -> Duration,
        mut pause: impl FnMut(Duration),
    ) -> Result<Duration, &'static str> {
        let mut delay = Duration::from_millis(50);
        while elapsed() < timeout {
            let row = observe();
            let now = elapsed();
            if now >= timeout {
                break;
            }
            if self.ready(&row) {
                return Ok(now);
            }
            pause(delay.min(timeout - now));
            delay = (delay * 2).min(Duration::from_secs(1));
        }
        Err("timed out waiting for the expected REST merge request and diff_refs SHAs")
    }

    fn check_blobs(&self, mut by_file: impl FnMut(&str) -> Value) {
        assert_eq!(
            by_file("example.txt"),
            json!({"count":1,"nodes":[{"id":format!("gid://gitlab/MergeRequest/{}",self.review),
                "title":"Fixture review","sourceBranch":"topic"}]}),
            "wrong GraphQL blob matches for a ready diff"
        );
        assert_eq!(by_file("README.md"), json!({"count":0,"nodes":[]}));
    }
}

fn exercise(base: &str, owner: &NamedTempFile, peer: &NamedTempFile, project: &Value) {
    let path = format!("/api/v4/projects/{}", project["id"]);
    let create = |suffix: &str, body| {
        api(
            base,
            &format!("{path}/{suffix}"),
            owner,
            "POST",
            Some(body),
            201,
        )
    };
    let issue = create("issues", json!({"title":"Fixture issue"}));
    assert_eq!(issue.get("description"), Some(&Value::Null));
    let detail = format!("{path}/issues/{}", issue["iid"]);
    for next in [json!(""), json!("content"), Value::Null] {
        let body = json!({"description":next});
        let saved = api(base, &detail, owner, "PUT", Some(body), 200);
        assert_eq!(saved.get("description"), Some(&next));
        assert_eq!(
            api(base, &detail, owner, "GET", None, 200).get("description"),
            Some(&next)
        );
    }
    let change = create(
        "repository/commits",
        json!({"branch":"topic","start_branch":"main","commit_message":"Add a fixture",
        "actions":[{"action":"create","file_path":"example.txt","content":"Fixture\n"}]}),
    );
    let review = create(
        "merge_requests",
        json!({"title":"Fixture review","source_branch":"topic","target_branch":"main",
        "description":format!("Closes #{}",issue["iid"])}),
    );
    assert_eq!(issue["iid"], review["iid"]);
    let expected = ExpectedDiff {
        review: review["id"].as_i64().unwrap(),
        iid: review["iid"].as_i64().unwrap(),
        project: project["id"].as_i64().unwrap(),
        base: change["parent_ids"][0].as_str().unwrap(),
        head: change["id"].as_str().unwrap(),
    };
    let review_path = format!("{path}/merge_requests/{}", expected.iid);
    let began = Instant::now();
    let elapsed = expected
        .wait(
            Duration::from_secs(45),
            || {
                api(base, &review_path, peer, "GET", None, 404);
                let denied = project_query(base, peer, project, "id");
                assert!(denied.get("errors").is_none());
                assert_eq!(denied["data"].get("project"), Some(&Value::Null));
                api(base, &review_path, owner, "GET", None, 200)
            },
            || began.elapsed(),
            std::thread::sleep,
        )
        .unwrap_or_else(|message| panic!("{message} after {:?}", began.elapsed()));
    println!(
        "REST merge request diff ready in {} ms",
        elapsed.as_millis()
    );
    let full_path = &project["path_with_namespace"];
    let week_ago =
        chrono::DateTime::<chrono::Utc>::from(SystemTime::now() - Duration::from_secs(7 * 86400));
    expected.check_blobs(|file| {
        let reply = api(
            base,
            "/api/graphql",
            owner,
            "POST",
            Some(json!({
                "query": "query($fullPath: ID!, $file: String!, $since: Time!) {
                    project(fullPath: $fullPath) {
                        mergeRequests(state: opened, targetBranches: [\"main\"],
                            blobPath: $file, createdAfter: $since) {
                            count nodes { id title sourceBranch }
                        }
                    }
                }",
                "variables":{"fullPath":full_path,"file":file,"since":week_ago.to_rfc3339()}
            })),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["project"]["mergeRequests"].clone()
    });
    let invalid = project_query(
        base,
        owner,
        project,
        r#"id mergeRequests(state:opened,targetBranches:["main"],blobPath:"example.txt",createdAfter:"2021-01-01T00:00:00Z"){count}"#,
    );
    assert_eq!(
        invalid["errors"][0]["path"],
        json!(["project", "mergeRequests"])
    );
    assert!(invalid["data"]["project"]["id"].is_string());
    assert_eq!(
        invalid["data"]["project"].get("mergeRequests"),
        Some(&Value::Null)
    );
    let values = json!({
        "fullPath":full_path,"projectFullPath":full_path,"projectPath":full_path,"namespace":full_path,
        "iid":issue["iid"].to_string(),"search":"","ref":"main","path":"","blobPath":"README.md",
        "filePath":"README.md","shouldFetchRawText":true,"pageSize":15,"targetBranch":"main",
        "createdAfter":week_ago.to_rfc3339(),"workItemTypeId":"gid://gitlab/WorkItems::Type/1"
    });
    let baseline: Value =
        serde_json::from_str(include_str!("../fixtures/ce-19.6.2/api-contracts.json")).unwrap();
    let roots = baseline["browser_roots"].as_object().unwrap();
    // CI can exercise the same fixture without a second GitLab checkout. A
    // paired acceptance run provides all observed operations from that checkout.
    let operations: Vec<Value> = if let Some(source) = env::var_os("FORGE_TEST_GRAPHQL_OPERATIONS")
    {
        let docs: Vec<Value> = serde_json::from_slice(&fs::read(source).unwrap()).unwrap();
        assert_eq!(docs.len(), roots.len());
        docs
    } else {
        vec![
            json!({"name":"currentUser","variables":{},"query":"query currentUser { currentUser { ...User } } fragment User on User { id avatarUrl name username webUrl webPath }"}),
            json!({"name":"hasWorkItems","variables":{"fullPath":"ID!"},"query":"query hasWorkItems($fullPath: ID!, $workItemTypeIds: [WorkItemsTypeID!], $includeDescendants: Boolean = true) { namespace(fullPath: $fullPath) { id workItems(workItemTypeIds: $workItemTypeIds, includeDescendants: $includeDescendants) { count(limit: 1) } } }"}),
        ]
    };
    let mut seen = std::collections::BTreeSet::new();
    for op in &operations {
        let name = op["name"].as_str().unwrap();
        assert!(seen.insert(name) && roots.contains_key(name), "{name}");
        let mut variables = json!({});
        for (key, kind) in op["variables"].as_object().unwrap() {
            let kind = kind.as_str().unwrap();
            if key == "id" {
                variables[key] = match kind {
                    "MergeRequestID!" => {
                        json!(format!("gid://gitlab/MergeRequest/{}", review["id"]))
                    }
                    "WorkItemID!" => json!(format!("gid://gitlab/WorkItem/{}", issue["id"])),
                    _ => panic!("unexpected id type {kind}"),
                };
            } else if kind.ends_with('!')
                || matches!(key.as_str(), "path" | "targetBranch" | "pageSize")
            {
                let value = values
                    .get(key)
                    .unwrap_or_else(|| panic!("missing {name}.{key}"));
                variables[key] = if kind.starts_with('[') {
                    json!([value])
                } else {
                    value.clone()
                };
            }
        }
        let reply = api(
            base,
            "/api/graphql",
            owner,
            "POST",
            Some(json!({"query":op["query"],"variables":variables,"operationName":name})),
            200,
        );
        if name == "projectGenerateDescriptionPermissions"
            && env::var_os("FORGE_TEST_CE_URL").is_some()
        {
            let errors = reply["errors"].as_array().unwrap();
            assert_eq!(errors.len(), 1);
            assert_eq!(errors[0]["message"], baseline["ce_missing_field"]);
            assert!(reply["data"].is_null());
            continue;
        }
        assert!(reply.get("errors").is_none(), "{name}: {}", reply["errors"]);
        let data = reply["data"].as_object().unwrap();
        assert!(
            !data.is_empty() && data.values().all(|field| !field.is_null()),
            "{name}"
        );
        let mut keys = data.keys().collect::<Vec<_>>();
        keys.sort();
        assert_eq!(json!(keys), roots[name], "{name}");
    }
    println!("Checked {} page queries", seen.len());
}

// The sidebar action in tests/visual/ce_merge_request_subscription.py.
// The peer is a Reporter. They can change their own notification setting
// without being able to edit the merge request.
const SUBSCRIPTION: &str = r#"
mutation mergeRequestSetSubscription($fullPath: ID!, $iid: String!, $subscribedState: Boolean!) {
  updateIssuableSubscription: mergeRequestSetSubscription(input: {
    projectPath: $fullPath, iid: $iid, subscribedState: $subscribedState
  }) { errors issuable: mergeRequest { id subscribed } }
}
"#;

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn reporter_subscription_is_personal_and_rechecks_private_access() {
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let path = format!("/api/v4/projects/{}", project["id"]);
            api(
                base,
                &format!("{path}/repository/commits"),
                owner,
                "POST",
                Some(json!({
                    "branch":"topic","start_branch":"main","commit_message":"Fixture",
                    "actions":[{"action":"create","file_path":"sample","content":"Test"}]
                })),
                201,
            );
            let mr = api(
                base,
                &format!("{path}/merge_requests"),
                owner,
                "POST",
                Some(json!({
                    "title":"Notifications","source_branch":"topic","target_branch":"main"
                })),
                201,
            );
            check_subscription(base, owner, peer, project, &mr, SUBSCRIPTION);
        },
    );
}

fn check_subscription(
    base: &str,
    owner: &NamedTempFile,
    peer: &NamedTempFile,
    project: &Value,
    mr: &Value,
    query: &str,
) {
    let path = format!("/api/v4/projects/{}", project["id"]);
    let detail = format!("{path}/merge_requests/{}", mr["iid"]);
    let peer_id = &api(base, "/api/v4/user", peer, "GET", None, 200)["id"];
    let add = || {
        api(
            base,
            &format!("{path}/members"),
            owner,
            "POST",
            Some(json!({"user_id":peer_id,"access_level":20})),
            201,
        )
    };
    let read = |actor| {
        api(base, &detail, actor, "GET", None, 200)["subscribed"]
            .as_bool()
            .unwrap()
    };
    let toggle = |desired: bool| {
        api(
            base,
            "/api/graphql",
            peer,
            "POST",
            Some(json!({
                "query":query,"operationName":"mergeRequestSetSubscription",
                "variables":{"fullPath":project["path_with_namespace"],
                "iid":mr["iid"].to_string(),"subscribedState":desired}
            })),
            200,
        )
    };
    let initial = read(owner);
    add();
    assert!(!read(peer));
    for want in [true, false, true] {
        let reply = toggle(want);
        assert!(reply.get("errors").is_none());
        let data = &reply["data"]["updateIssuableSubscription"];
        assert_eq!(data["errors"], json!([]));
        assert_eq!(data["issuable"]["subscribed"], want);
        assert_eq!(read(peer), want);
        assert_eq!(read(owner), initial);
    }
    api(
        base,
        &format!("{path}/members/{peer_id}"),
        owner,
        "DELETE",
        None,
        204,
    );
    let denied = toggle(false);
    let errors = denied["errors"].as_array().unwrap();
    assert_eq!(errors.len(), 1);
    assert_eq!(errors[0]["path"], json!(["updateIssuableSubscription"]));
    assert!(denied["data"]["updateIssuableSubscription"].is_null());
    api(base, &detail, peer, "GET", None, 404);
    add();
    assert!(read(peer));
    assert_eq!(read(owner), initial);
}

fn project_query(base: &str, owner: &NamedTempFile, project: &Value, selection: &str) -> Value {
    api(
        base,
        "/api/graphql",
        owner,
        "POST",
        Some(json!({
            "query":format!("query($path: ID!) {{ project(fullPath: $path) {{ {selection} }} }}"),
            "variables":{"path":project["path_with_namespace"]}
        })),
        200,
    )
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn commit_descriptions_distinguish_missing_bodies() {
    with_project(
        json!({"visibility":"public","default_branch":"main"}),
        |base, owner, _, p| {
            let route = format!("/api/v4/projects/{}/repository/commits", p["id"]);
            for (action, message) in [
                ("create", "Guide"),
                ("update", "Details\n\nBody text"),
                ("update", "Short"),
            ] {
                api(
                    base,
                    &route,
                    owner,
                    "POST",
                    Some(json!({
                        "branch":"main","commit_message":message,"actions":[{"action":action,"file_path":"README.md","content":message}]
                    })),
                    201,
                );
            }
            let reply = project_query(
                base,
                owner,
                p,
                r#"repository {
            commits(ref:"main",first:5) {nodes{description}}
            lastCommit(ref:"main",path:"README.md") {description}
        }"#,
            );
            assert!(reply.get("errors").is_none());
            let repo = &reply["data"]["project"]["repository"];
            assert_eq!(
                repo["commits"]["nodes"],
                json!([{"description":null},{"description":"\nBody text"},{"description":null}])
            );
            assert_eq!(repo["lastCommit"], json!({"description":null}));
        },
    )
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn branch_picker_pages_match_patterns_and_prefer_default() {
    with_project(
        json!({"visibility":"public","initialize_with_readme":true,"default_branch":"main"}),
        |base, owner, _, p| {
            let route = format!("/api/v4/projects/{}/repository/branches", p["id"]);
            for name in ["archive", "topic/alpha", "topic/zeta"] {
                api(
                    base,
                    &route,
                    owner,
                    "POST",
                    Some(json!({"branch":name,"ref":"main"})),
                    201,
                );
            }
            let names = |pattern: &str, limit: i32, offset: i32| {
                let query = format!(
                    r#"repository{{branchNames(searchPattern:"{pattern}",limit:{limit},offset:{offset})}}"#
                );
                project_query(base,owner,p,&query)["data"]["project"]["repository"]["branchNames"].clone()
            };
            assert_eq!(names("topic/*", 1, 0), json!(["topic/alpha"]));
            assert_eq!(names("topic/*", 1, 1), json!(["topic/zeta"]));
            assert_eq!(
                names("*", 100, 0),
                json!(["main", "archive", "topic/alpha", "topic/zeta"])
            );
            assert_eq!(names("*alpha*", 100, 0), json!(["topic/alpha"]));
            assert_eq!(names("topic", 100, 0), json!([]));
        },
    )
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn png_rich_viewer_requires_a_png_header_and_has_a_raw_image() {
    with_project(
        json!({"visibility":"public","default_branch":"main"}),
        |base, owner, _, p| {
            api(
                base,
                &format!("/api/v4/projects/{}/repository/commits", p["id"]),
                owner,
                "POST",
                Some(json!({
                    "branch":"main","commit_message":"Images","actions":[
                        {"action":"create","file_path":"demo.png","encoding":"base64","content":"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="},
                        {"action":"create","file_path":"fake.png","content":"<script>broken</script>"}
                    ]
                })),
                201,
            );
            let reply = project_query(
                base,
                owner,
                p,
                r#"repository{blobs(paths:["demo.png","fake.png"],ref:"main"){nodes{path simpleViewer{fileType} richViewer{fileType tooLarge}}}}"#,
            );
            let nodes = &reply["data"]["project"]["repository"]["blobs"]["nodes"];
            assert_eq!(nodes[0]["simpleViewer"]["fileType"], "download");
            assert_eq!(
                nodes[0]["richViewer"],
                json!({"fileType":"image","tooLarge":false})
            );
            assert_eq!(nodes[1].get("richViewer"), Some(&Value::Null));
            let path = format!(
                "/{}/-/blob/main/demo.png?format=json&viewer=rich",
                p["path_with_namespace"].as_str().unwrap()
            );
            let reply = api(base, &path, owner, "GET", None, 200);
            assert!(reply["html"].as_str().unwrap().contains("/-/raw/"));
        },
    )
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn commit_reference_limits_apply_to_branches_and_tags() {
    with_project(
        json!({"visibility":"public","initialize_with_readme":true,"default_branch":"main"}),
        |base, owner, _, p| {
            let route = format!("/api/v4/projects/{}/repository", p["id"]);
            let sha = api(
                base,
                &format!("{route}/branches/main"),
                owner,
                "GET",
                None,
                200,
            )["commit"]["id"]
                .as_str()
                .unwrap()
                .to_owned();
            for name in ["a", "b"] {
                api(
                    base,
                    &format!("{route}/tags"),
                    owner,
                    "POST",
                    Some(json!({"tag_name":name,"ref":"main"})),
                    201,
                );
                api(
                    base,
                    &format!("{route}/branches"),
                    owner,
                    "POST",
                    Some(json!({"branch":name,"ref":"main"})),
                    201,
                );
            }
            let query = |field: &str, limit: i32| {
                project_query(
                    base,
                    owner,
                    p,
                    &format!(
                        r#"commitReferences(commitSha:"{sha}"){{{field}(limit:{limit}){{names}}}}"#
                    ),
                )
            };
            for field in [
                "tippingBranches",
                "tippingTags",
                "containingBranches",
                "containingTags",
            ] {
                for invalid in [0, 1001] {
                    let reply = query(field, invalid);
                    assert_eq!(
                        reply["errors"][0]["path"],
                        json!(["project", "commitReferences", field])
                    );
                    assert!(
                        reply["errors"][0]["message"]
                            .as_str()
                            .unwrap()
                            .contains("1..1000")
                    );
                }
                let reply = query(field, 1);
                assert_eq!(
                    reply["data"]["project"]["commitReferences"][field]["names"]
                        .as_array()
                        .unwrap()
                        .len(),
                    1
                );
            }
        },
    )
}

fn diff_fixture() -> (ExpectedDiff<'static>, Value) {
    (
        ExpectedDiff {
            review: 6,
            iid: 1,
            project: 9,
            base: "base",
            head: "head",
        },
        json!({"id":6,"iid":1,"project_id":9,"sha":"head","diff_refs":{"base_sha":"base","start_sha":"base","head_sha":"head"}}),
    )
}

#[test]
fn diff_readiness_waits_for_the_expected_request_and_all_shas() {
    let (expected, ready) = diff_fixture();
    let mut stale = ready.clone();
    stale["diff_refs"]["head_sha"] = json!("old");
    let mut other = ready.clone();
    other["id"] = json!(7);
    let mut pending = ready.clone();
    pending["diff_refs"] = Value::Null;
    let mut replies = [pending, other, stale, ready].into_iter();
    let clock = std::cell::Cell::new(Duration::ZERO);
    let elapsed = expected
        .wait(
            Duration::from_secs(1),
            || replies.next().unwrap(),
            || clock.get(),
            |delay| clock.set(clock.get() + delay),
        )
        .unwrap();
    assert_eq!(elapsed, Duration::from_millis(350));
    assert!(replies.next().is_none());
}

#[test]
fn diff_readiness_timeout_stops_without_a_graphql_retry() {
    let (expected, mut stale) = diff_fixture();
    stale["diff_refs"]["start_sha"] = json!("not the target");
    let clock = std::cell::Cell::new(Duration::ZERO);
    let timeout = Duration::from_millis(301);
    let error = expected
        .wait(
            timeout,
            || stale.clone(),
            || clock.get(),
            |delay| clock.set(clock.get() + delay),
        )
        .unwrap_err();
    assert_eq!(clock.get(), timeout);
    assert!(error.contains("timed out") && error.contains("diff_refs"));
}

#[test]
#[should_panic(expected = "wrong GraphQL blob matches for a ready diff")]
fn diff_readiness_does_not_accept_an_empty_blob_result() {
    let (expected, ready) = diff_fixture();
    assert!(expected.ready(&ready));
    expected.check_blobs(|_| json!({"count":0,"nodes":[]}));
}
