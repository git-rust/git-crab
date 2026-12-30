use super::{deploy_keys::api, paired::with_project};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    time::{Duration, Instant, SystemTime},
};
use tempfile::NamedTempFile;

const DENIED: &str = "The resource that you are attempting to access does not exist or you don't have permission to perform this action";
const SIDEBAR: &str = "mergeRequestSetSubscription";
const SIDEBAR_SOURCE: &str =
    "app/assets/javascripts/sidebar/queries/update_merge_request_subscription.mutation.graphql";
const UPSTREAM: &str = "1d622aeef067af01274e9569ac3760c8c15c7e1d";

struct Bundle {
    queries: Vec<Value>,
    mutation: Option<Value>,
    digest: String,
}

impl Bundle {
    fn load(bytes: Option<Vec<u8>>, paired: bool) -> Self {
        use async_graphql::parser::types::{OperationType, Selection};
        let Some(bytes) = bytes else {
            assert!(
                !paired,
                "paired GraphQL requires FORGE_TEST_GRAPHQL_OPERATIONS"
            );
            return Self {
                queries: vec![
                    json!({"name":"currentUser","variables":{},"query":"query currentUser { currentUser { ...User } } fragment User on User { id avatarUrl name username webUrl webPath }"}),
                    json!({"name":"hasWorkItems","variables":{"fullPath":"ID!"},"query":"query hasWorkItems($fullPath: ID!, $workItemTypeIds: [WorkItemsTypeID!], $includeDescendants: Boolean = true) { namespace(fullPath: $fullPath) { id workItems(workItemTypeIds: $workItemTypeIds, includeDescendants: $includeDescendants) { count(limit: 1) } } }"}),
                ],
                mutation: None,
                digest: String::new(),
            };
        };
        let mut queries: Vec<Value> = serde_json::from_slice(&bytes).unwrap();
        let control: Value =
            serde_json::from_str(include_str!("../fixtures/ce-19.6.2/ce-graphql-19.6.2.json"))
                .unwrap();
        let required = control["browser"]["observed_operations"]
            .as_array()
            .unwrap();
        let mutation = if queries.len() == required.len() + 1 {
            queries.pop()
        } else {
            None
        };
        assert!(
            !paired || mutation.is_some(),
            "generate the full bundle with --paired"
        );
        assert_eq!(queries.len(), required.len(), "incomplete browser bundle");
        let mut seen = std::collections::BTreeSet::new();
        for row in queries.iter().chain(mutation.iter()) {
            let name = row["name"].as_str().unwrap();
            assert!(seen.insert(name), "duplicate operation {name}");
            let mut request = async_graphql::Request::new(row["query"].as_str().unwrap());
            let document = request.parsed_query().expect("invalid browser operation");
            let mut operations = document.operations.iter();
            let (id, op) = operations.next().unwrap();
            assert!(operations.next().is_none());
            assert_eq!(id.unwrap().as_str(), name);
            assert!(row["variables"].is_object());
            if name == SIDEBAR {
                assert_eq!(row["source"], SIDEBAR_SOURCE);
                assert_eq!(op.node.ty, OperationType::Mutation);
                let items = &op.node.selection_set.node.items;
                assert_eq!(items.len(), 1);
                assert!(matches!(&items[0].node,
                    Selection::Field(field) if field.node.name.node.as_str() == SIDEBAR));
            } else {
                assert_eq!(op.node.ty, OperationType::Query);
                let expected = required
                    .iter()
                    .find(|r| r["name"] == name)
                    .expect("unknown query");
                assert_eq!(row["source"], expected["source"], "{name}");
            }
        }
        if let Some(row) = &mutation {
            assert_eq!(row["name"], SIDEBAR);
        }
        assert!(
            required
                .iter()
                .all(|op| seen.contains(op["name"].as_str().unwrap()))
        );
        Self {
            queries,
            mutation,
            digest: format!("{:x}", Sha256::digest(bytes)),
        }
    }
}

fn pagination(value: &Value, out: &mut Vec<Value>) -> Result<(), &'static str> {
    const INVALID: &str = "pagination_contract";
    match value {
        Value::Array(values) => values.iter().try_for_each(|v| pagination(v, out))?,
        Value::Object(object) => {
            if let Some(info) = object.get("pageInfo") {
                let mut page = json!({});
                for key in ["hasNextPage", "hasPreviousPage"] {
                    if let Some(flag) = info.get(key) {
                        page[key] = json!(flag.as_bool().ok_or(INVALID)?);
                    }
                }
                for key in ["startCursor", "endCursor"] {
                    if let Some(cursor) = info.get(key) {
                        if !cursor.is_string() && !cursor.is_null() {
                            return Err(INVALID);
                        }
                        page[key] = json!(!cursor.is_null());
                    }
                }
                if !info.is_null() && page == json!({}) {
                    return Err(INVALID);
                }
                for key in ["nodes", "edges"] {
                    if let Some(rows) = object.get(key) {
                        page[key] = if rows.is_null() {
                            Value::Null
                        } else {
                            json!(rows.as_array().ok_or(INVALID)?.len())
                        };
                    }
                }
                out.push(if info.is_null() { Value::Null } else { page });
            }
            object.values().try_for_each(|v| pagination(v, out))?;
        }
        _ => {}
    }
    Ok(())
}

// Match the two namespace errors and personal defaults checked by E8's
// project-queries.cjs. Field resolvers may finish in either order.
fn preferences_result(reply: &Value, actor_id: i64, revoked: bool) -> Result<Value, &'static str> {
    if revoked {
        let errors = reply["errors"].as_array().ok_or("wrong_denial")?;
        let fields = ["workItemPreferences", "workItemPreferencesWithType"];
        if errors.len() != fields.len()
            || !fields.iter().all(|field| {
                errors.iter().any(|error| {
                    error["message"] == DENIED && error["path"] == json!(["currentUser", field])
                })
            })
        {
            return Err("wrong_denial");
        }
    } else if reply.get("errors").is_some() {
        return Err("unexpected_graphql_errors");
    }
    let expected = json!({"currentUser":{
        "id":format!("gid://gitlab/User/{actor_id}"), "userPreferences":{"workItemsDisplaySettings":{}},
        "workItemPreferences":null, "workItemPreferencesWithType":null
    }});
    if reply["data"] != expected {
        return Err("wrong_visibility");
    }
    Ok(
        json!({"data":{"currentUser":"present"},"error":revoked.then_some("preferences_denied"),"pagination":[]}),
    )
}

// Both the sidebar mutation and its aliased read select the global MR id.
fn subscription_state(item: &Value, review: &Value) -> Result<bool, &'static str> {
    let id = review["id"]
        .as_i64()
        .filter(|id| *id > 0)
        .ok_or("wrong_selection")?;
    if item["id"] != format!("gid://gitlab/MergeRequest/{id}") {
        return Err("wrong_selection");
    }
    item["subscribed"].as_bool().ok_or("wrong_selection")
}

fn query_result(
    name: &str,
    reply: &Value,
    baseline: &Value,
    rest: &Value,
    revoked: bool,
    ce: bool,
) -> Result<Value, &'static str> {
    let roots = &baseline["browser_roots"][name];
    let one_error = || {
        reply["errors"]
            .as_array()
            .is_some_and(|errors| errors.len() == 1)
    };
    if name == "projectGenerateDescriptionPermissions" && ce {
        if !one_error()
            || reply["errors"][0]["message"] != baseline["ce_missing_field"]
            || !reply["data"].is_null()
        {
            return Err("wrong_missing_field_response");
        }
        return Ok(json!({"error":"ce_missing_field","data":null,"pagination":[]}));
    }
    let missing = revoked && roots[0] == "workItem";
    if missing {
        if !one_error()
            || reply["errors"][0]["message"] != DENIED
            || &reply["errors"][0]["path"] != roots
        {
            return Err("wrong_denial");
        }
    } else if reply.get("errors").is_some() {
        return Err("unexpected_graphql_errors");
    }
    let data = reply["data"].as_object().ok_or("missing_data")?;
    let mut keys = data.keys().collect::<Vec<_>>();
    keys.sort();
    if &json!(keys) != roots {
        return Err("wrong_selection");
    }
    let mut summary = json!({});
    for (key, value) in data {
        let private = !matches!(key.as_str(), "currentUser" | "gitpodEnabled");
        if value.is_null() != (revoked && private) {
            return Err("wrong_visibility");
        }
        // The only scalar root in the pinned page queries is the application
        // flag. Keep its two states distinct without copying response text.
        summary[key] = match (key.as_str(), value) {
            ("gitpodEnabled", Value::Bool(true)) => json!("enabled"),
            ("gitpodEnabled", Value::Bool(false)) => json!("disabled"),
            ("gitpodEnabled", _) => return Err("wrong_selection"),
            (_, Value::Null) => json!("null"),
            (_, Value::Object(_)) => json!("present"),
            _ => return Err("wrong_selection"),
        };
    }
    let rest_id = |key: &str| {
        rest[key]
            .as_i64()
            .filter(|id| *id > 0)
            .ok_or("wrong_selection")
    };
    if !revoked && name == "getProjectRootRef" {
        let project = &data["project"];
        let branch = rest["default_branch"].as_str().ok_or("wrong_selection")?;
        if project["id"] != format!("gid://gitlab/Project/{}", rest_id("id")?)
            || project["repository"]["rootRef"] != branch
        {
            return Err("wrong_selection");
        }
    }
    if !revoked && name == "mergeRequestSubscribed" {
        let project = &data["namespace"];
        let subscribed = subscription_state(&project["issuable"], rest)?;
        if project["id"] != format!("gid://gitlab/Project/{}", rest_id("project_id")?)
            || rest["subscribed"].as_bool() != Some(subscribed)
        {
            return Err("wrong_selection");
        }
    }
    if !revoked && name == "mergeRequestId" {
        let project = &data["project"];
        let review = &project["mergeRequest"];
        // The topic branch adds one file in a single commit before the replay.
        if project["id"] != format!("gid://gitlab/Project/{}", rest_id("project_id")?)
            || review["id"] != format!("gid://gitlab/MergeRequest/{}", rest_id("id")?)
            || review["commitCount"] != 1
            || review["diffStatsSummary"]["fileCount"] != 1
        {
            return Err("wrong_selection");
        }
    }
    if !revoked && matches!(name, "namespaceWorkItem" | "workItemNotesByIid") {
        let item = &reply["data"]["namespace"]["workItem"];
        let expected_id = format!("gid://gitlab/WorkItem/{}", rest["id"]);
        let expected_iid = rest["iid"].to_string();
        if item["id"] != expected_id || item["iid"] != expected_iid {
            return Err("wrong_selection");
        }
        // The last REST update cleared the description. Only namespaceWorkItem
        // selects both the direct field and the description widget.
        if name == "namespaceWorkItem"
            && (item.get("description") != Some(&Value::Null)
                || item["features"]["description"].get("description") != Some(&Value::Null))
        {
            return Err("wrong_selection");
        }
    }
    let mut pages = Vec::new();
    pagination(&reply["data"], &mut pages)?;
    Ok(json!({"error":missing.then_some("denied"),"data":summary,"pagination":pages}))
}

#[test]
fn paired_browser_runs_reject_absent_and_short_bundles() {
    assert_eq!(Bundle::load(None, false).queries.len(), 2);
    assert!(std::panic::catch_unwind(|| Bundle::load(None, true)).is_err());
    assert!(std::panic::catch_unwind(|| Bundle::load(Some(b"[]".to_vec()), true)).is_err());
}

#[test]
fn browser_preferences_require_both_denials_and_the_actors_own_defaults() {
    let mut reply = json!({"data":{"currentUser":{
        "id":"gid://gitlab/User/17", "userPreferences":{"workItemsDisplaySettings":{}},
        "workItemPreferences":null, "workItemPreferencesWithType":null
    }}});
    let owner = preferences_result(&reply, 17, false).unwrap();
    assert_eq!(owner["error"], Value::Null);
    assert!(preferences_result(&reply, 17, true).is_err());
    reply["errors"] = json!([
        {"message":DENIED,"path":["currentUser","workItemPreferencesWithType"]},
        {"message":DENIED,"path":["currentUser","workItemPreferences"]}
    ]);
    let report = preferences_result(&reply, 17, true).unwrap();
    assert_eq!(
        report,
        json!({"data":{"currentUser":"present"},"error":"preferences_denied","pagination":[]})
    );
    assert!(preferences_result(&reply, 17, false).is_err());
    assert!(preferences_result(&reply, 18, true).is_err());
    let mut one = reply.clone();
    one["errors"].as_array_mut().unwrap().pop();
    assert!(preferences_result(&one, 17, true).is_err());
    let mut extra = reply.clone();
    extra["errors"]
        .as_array_mut()
        .unwrap()
        .push(reply["errors"][0].clone());
    assert!(preferences_result(&extra, 17, true).is_err());
    for (path, value) in [
        ("/errors/0/path", reply["errors"][1]["path"].clone()),
        ("/errors/1/message", json!("other")),
        (
            "/data/currentUser/workItemPreferences",
            json!({"displaySettings":{}}),
        ),
        (
            "/data/currentUser/workItemPreferencesWithType",
            json!({"sort":"PRIVATE"}),
        ),
        ("/data/currentUser/userPreferences", Value::Null),
    ] {
        let mut invalid = reply.clone();
        *invalid.pointer_mut(path).unwrap() = value;
        assert!(preferences_result(&invalid, 17, true).is_err());
    }
}

#[test]
fn browser_evidence_checks_errors_permissions_and_hides_values() {
    let baseline = json!({"browser_roots":{"x":["project"]}});
    let owner = json!({"data":{"project":{"nodes":[{"title":"secret"}],
        "pageInfo":{"endCursor":"secret","hasNextPage":true}}}});
    let report = query_result("x", &owner, &baseline, &Value::Null, false, false).unwrap();
    assert_eq!(
        report["pagination"],
        json!([{"nodes":1,"endCursor":true,"hasNextPage":true}])
    );
    assert!(!report.to_string().contains("secret"));
    let invalid = json!({"errors":[{"message":"unexpected"}],"data":{"project":null}});
    for reply in [invalid, owner] {
        assert!(query_result("x", &reply, &baseline, &Value::Null, true, false).is_err());
    }
}

#[test]
fn browser_work_item_reads_verify_identity_and_the_cleared_description() {
    let baseline = json!({"browser_roots":{
        "workItemNotesByIid":["namespace"],"namespaceWorkItem":["namespace"]
    }});
    let issue = json!({"id":17,"iid":3});
    let valid = json!({"data":{"namespace":{"workItem":{
        "id":"gid://gitlab/WorkItem/17","iid":"3","description":null,
        "features":{"description":{"description":null}}
    }}}});
    let hidden = json!({"data":{"namespace":null}});
    for name in ["workItemNotesByIid", "namespaceWorkItem"] {
        let observe =
            |reply: &Value, revoked| query_result(name, reply, &baseline, &issue, revoked, false);
        assert!(observe(&valid, false).is_ok());
        assert!(observe(&hidden, true).is_ok());
        assert_eq!(observe(&valid, true), Err("wrong_visibility"));
        for field in ["id", "iid"] {
            let mut other = valid.clone();
            other["data"]["namespace"]["workItem"][field] = json!("other");
            assert_eq!(observe(&other, false), Err("wrong_selection"));
        }
    }
    for path in [
        "/data/namespace/workItem",
        "/data/namespace/workItem/features/description",
    ] {
        for stale in [None, Some(""), Some("content")] {
            let mut reply = valid.clone();
            let fields = reply.pointer_mut(path).unwrap().as_object_mut().unwrap();
            if let Some(text) = stale {
                fields.insert("description".into(), json!(text));
            } else {
                fields.remove("description");
            }
            assert_eq!(
                query_result("namespaceWorkItem", &reply, &baseline, &issue, false, true),
                Err("wrong_selection")
            );
        }
    }
}

#[test]
fn browser_project_queries_match_the_rest_review_and_default_branch() {
    let baseline = json!({"browser_roots":{
        "mergeRequestId":["project"],"getProjectRootRef":["project"]
    }});
    let (_, review) = diff_fixture();
    let project = json!({"id":9,"default_branch":"main"});
    let detail = json!({"data":{"project":{"id":"gid://gitlab/Project/9","mergeRequest":{
        "id":"gid://gitlab/MergeRequest/6","commitCount":1,"diffStatsSummary":{"fileCount":1}
    }}}});
    let branch = json!({"data":{"project":{
        "id":"gid://gitlab/Project/9","repository":{"rootRef":"main"}
    }}});
    let hidden = json!({"data":{"project":null}});
    for (name, rest, valid) in [
        ("mergeRequestId", &review, &detail),
        ("getProjectRootRef", &project, &branch),
    ] {
        let observe =
            |reply: &Value, revoked| query_result(name, reply, &baseline, rest, revoked, false);
        assert!(observe(valid, false).is_ok());
        assert!(observe(&hidden, true).is_ok());
        assert_eq!(observe(valid, true), Err("wrong_visibility"));
        let mut other = valid.clone();
        other["data"]["project"]["id"] = json!("gid://gitlab/Project/8");
        assert_eq!(observe(&other, false), Err("wrong_selection"));
    }
    let mut invalid = review.clone();
    invalid["project_id"] = Value::Null;
    let mut other = detail.clone();
    other["data"]["project"]["id"] = json!("gid://gitlab/Project/null");
    assert_eq!(
        query_result("mergeRequestId", &other, &baseline, &invalid, false, false),
        Err("wrong_selection")
    );
    for (path, wrong) in [
        ("/mergeRequest", Value::Null),
        ("/mergeRequest/id", json!("gid://gitlab/MergeRequest/1")),
        ("/mergeRequest/commitCount", json!(2)),
        ("/mergeRequest/diffStatsSummary/fileCount", json!(0)),
        ("/repository/rootRef", json!("topic")),
        ("/repository", Value::Null),
    ] {
        let (name, rest, mut reply) = if path.starts_with("/repository") {
            ("getProjectRootRef", &project, branch.clone())
        } else {
            ("mergeRequestId", &review, detail.clone())
        };
        *reply["data"]["project"].pointer_mut(path).unwrap() = wrong;
        assert_eq!(
            query_result(name, &reply, &baseline, rest, false, true),
            Err("wrong_selection")
        );
    }
}

#[test]
fn browser_subscription_checks_the_selected_merge_request() {
    let name = "mergeRequestSubscribed";
    let baseline = json!({"browser_roots":{"mergeRequestSubscribed":["namespace"]}});
    for subscribed in [false, true] {
        let (_, mut review) = diff_fixture();
        review["subscribed"] = json!(subscribed);
        let observe = |project: &Value, revoked| {
            let reply = json!({"data":{"namespace":project}});
            query_result(name, &reply, &baseline, &review, revoked, true)
        };
        let project = json!({"id":"gid://gitlab/Project/9","issuable":{
            "id":"gid://gitlab/MergeRequest/6","subscribed":subscribed
        }});
        assert!(observe(&project, false).is_ok());
        assert!(observe(&Value::Null, true).is_ok());
        assert_eq!(observe(&project, true), Err("wrong_visibility"));
        for item in [
            json!({"id":"gid://gitlab/MergeRequest/6","subscribed":!subscribed}),
            json!({"id":"gid://gitlab/MergeRequest/1","subscribed":subscribed}),
            json!({"subscribed":subscribed}),
            json!({"id":"gid://gitlab/MergeRequest/6"}),
            json!({"id":"gid://gitlab/MergeRequest/6","subscribed":"false"}),
            Value::Null,
        ] {
            let mut other = project.clone();
            other["issuable"] = item;
            assert_eq!(observe(&other, false), Err("wrong_selection"));
        }
        let mut other = project;
        other["id"] = json!("gid://gitlab/Project/8");
        assert_eq!(observe(&other, false), Err("wrong_selection"));
    }
}

#[test]
fn browser_evidence_distinguishes_boolean_flags_and_rejects_invalid_root_types() {
    let baseline = json!({"browser_roots":{"info":["gitpodEnabled"],"detail":["project"]}});
    for revoked in [false, true] {
        for (flag, label) in [(true, "enabled"), (false, "disabled")] {
            let reply = json!({"data":{"gitpodEnabled":flag}});
            let report =
                query_result("info", &reply, &baseline, &Value::Null, revoked, false).unwrap();
            assert_eq!(report["data"]["gitpodEnabled"], label);
        }
    }
    for invalid in [json!("private"), json!([]), json!({})] {
        let reply = json!({"data":{"gitpodEnabled":invalid}});
        assert_eq!(
            query_result("info", &reply, &baseline, &Value::Null, false, true),
            Err("wrong_selection")
        );
    }
    for invalid in [json!("private"), json!([]), json!(false)] {
        let reply = json!({"data":{"project":invalid}});
        assert_eq!(
            query_result("detail", &reply, &baseline, &Value::Null, false, false),
            Err("wrong_selection")
        );
    }
}

#[test]
fn malformed_pagination_is_a_redacted_case_failure() {
    let baseline = json!({"browser_roots":{"x":["project"]}});
    let observe = |connection: Value| {
        let reply = json!({"data":{"project":{"groups":[connection]}}});
        query_result("x", &reply, &baseline, &Value::Null, false, false)
    };
    let valid = json!({"pageInfo":{"hasNextPage":false,"endCursor":null},"nodes":[]});
    assert_eq!(
        observe(valid).unwrap()["pagination"],
        json!([{"hasNextPage":false,"endCursor":false,"nodes":0}])
    );
    for invalid in [
        json!({"pageInfo":"private"}),
        json!({"pageInfo":{}}),
        json!({"pageInfo":{"hasNextPage":"private"}}),
        json!({"pageInfo":{"startCursor":false}}),
        json!({"pageInfo":{"hasNextPage":true},"nodes":{"name":"private"}}),
        json!({"pageInfo":{"endCursor":null},"edges":0}),
    ] {
        assert_eq!(observe(invalid), Err("pagination_contract"));
    }
}

struct Evidence {
    file: fs::File,
    run: String,
    candidate: String,
    binary_sha256: String,
}

impl Evidence {
    fn new(path: std::ffi::OsString) -> Self {
        use std::io::Read;
        let run = env::var("FORGE_TEST_GRAPHQL_RUN").expect("missing GraphQL run ID");
        assert_eq!(uuid::Uuid::parse_str(&run).unwrap().to_string(), run);
        let candidate = match env::var("FORGE_TEST_GRAPHQL_SHA") {
            Err(env::VarError::NotPresent) => env::var("E8_FORGE_SHA"),
            revision => revision,
        }
        .expect("missing candidate revision");
        assert!(
            candidate.len() == 40
                && candidate
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        );
        let mut file = fs::File::open(env!("CARGO_BIN_EXE_forge-server")).unwrap();
        let mut digest = Sha256::new();
        let mut buffer = vec![0; 65536];
        loop {
            let count = file.read(&mut buffer).unwrap();
            if count == 0 {
                break;
            }
            digest.update(&buffer[..count]);
        }
        let binary_sha256 = format!("{:x}", digest.finalize());
        let file = fs::File::create_new(path).expect("provide a fresh GraphQL evidence path");
        Self {
            file,
            run,
            candidate,
            binary_sha256,
        }
    }
}

fn capture_schema(base: &str, owner: &NamedTempFile, path: std::ffi::OsString) {
    use std::io::Write;
    let mut file = fs::File::create_new(path).expect("provide a fresh schema path");
    let payload = json!({
        "query": include_str!("../compat/graphql_introspection.graphql"),
        "operationName": "IntrospectionQuery",
    });
    let header = format!("@{}", owner.path().display());
    let (status, body) = super::request_bytes(
        base,
        "/api/graphql",
        &[
            "--max-time",
            "60",
            "-H",
            &header,
            "-H",
            "Content-Type: application/json",
            "--data-binary",
            &payload.to_string(),
        ],
    );
    assert_eq!(status, 200);
    file.write_all(&body).unwrap();
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn browser_queries_on_private_project() {
    let evidence = env::var_os("FORGE_TEST_GRAPHQL_EVIDENCE");
    let paired = evidence.is_some()
        || env::var_os("FORGE_TEST_GRAPHQL_SCHEMA").is_some()
        || env::var_os("FORGE_TEST_CE_URL").is_some()
        || env::var_os("FORGE_TEST_GRAPHQL_RUN").is_some();
    let bundle = Bundle::load(
        env::var_os("FORGE_TEST_GRAPHQL_OPERATIONS")
            .map(|path| fs::read(path).expect("cannot read browser operations")),
        paired,
    );
    let output =
        paired.then(|| Evidence::new(evidence.expect("missing FORGE_TEST_GRAPHQL_EVIDENCE")));
    with_project(
        json!({
            "visibility":"private","default_branch":"main","initialize_with_readme":true
        }),
        |base, owner, peer, project| exercise(base, owner, peer, project, Some((bundle, output))),
    );
}

// This independent contract stops after the changed and unchanged blob controls.
// The browser operation test always constructs its required bundle before setup.
#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn ready_diff_matches_changed_blob_only() {
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, peer, project| exercise(base, owner, peer, project, None),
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
        assert_eq!(
            by_file("README.md"),
            json!({"count":0,"nodes":[]}),
            "unchanged path matched a ready diff"
        );
    }
}

fn exercise(
    base: &str,
    owner: &NamedTempFile,
    peer: &NamedTempFile,
    project: &Value,
    replay: Option<(Bundle, Option<Evidence>)>,
) {
    let ce = env::var_os("FORGE_TEST_CE_URL").is_some();
    if ce {
        let version = api(base, "/api/v4/version", owner, "GET", None, 200);
        assert_eq!(version["version"], "19.6.2");
        assert_eq!(version["enterprise"], false);
        assert!(version["revision"] == UPSTREAM || version["revision"] == UPSTREAM[..11]);
    }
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
    assert_eq!(project["default_branch"], "main");
    assert_eq!(review["project_id"], project["id"]);
    let expected = ExpectedDiff {
        review: review["id"].as_i64().unwrap(),
        iid: review["iid"].as_i64().unwrap(),
        project: project["id"].as_i64().unwrap(),
        base: change["parent_ids"][0].as_str().unwrap(),
        head: change["id"].as_str().unwrap(),
    };
    let review_path = format!("{path}/merge_requests/{}", expected.iid);
    let full_path = &project["path_with_namespace"];
    let week_ago =
        chrono::DateTime::<chrono::Utc>::from(SystemTime::now() - Duration::from_secs(7 * 86400));
    let by_file = |actor: &NamedTempFile, file: &str| {
        api(
            base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({
                "query": "query($fullPath: ID!, $file: String!, $since: Time!) {
                    project(fullPath: $fullPath) {
                        id
                        mergeRequests(state: opened, targetBranches: [\"main\"],
                            blobPath: $file, createdAfter: $since) {
                            count nodes { id title sourceBranch }
                        }
                    }
                }",
                "variables":{"fullPath":full_path,"file":file,"since":week_ago.to_rfc3339()}
            })),
            200,
        )
    };
    let began = Instant::now();
    let elapsed = expected
        .wait(
            Duration::from_secs(45),
            || {
                api(base, &review_path, peer, "GET", None, 404);
                // Check the same blob selection for the outsider on every poll.
                // Only the owner's REST snapshot determines readiness.
                let denied = by_file(peer, "example.txt");
                assert!(denied.get("errors").is_none());
                assert_eq!(denied["data"].get("project"), Some(&Value::Null));
                api(base, &review_path, owner, "GET", None, 200)
            },
            || began.elapsed(),
            std::thread::sleep,
        )
        .unwrap_or_else(|message| panic!("{message} after {:?}", began.elapsed()));
    println!(
        "\nCE_CASE diff.ready\nREST merge request diff ready in {} ms",
        elapsed.as_millis()
    );
    expected.check_blobs(|file| {
        let reply = by_file(owner, file);
        assert!(reply.get("errors").is_none());
        reply["data"]["project"]["mergeRequests"].clone()
    });
    println!("\nCE_CASE diff.blobs");
    let Some((bundle, output)) = replay else {
        return;
    };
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
    let mut rows = Vec::new();
    let mut actors = vec![("owner", owner)];
    if let Some(mutation) = &bundle.mutation {
        rows = check_subscription(base, owner, peer, project, &review, mutation);
        actors.push(("revoked", peer));
    }
    let mut failures = Vec::new();
    for op in &bundle.queries {
        let name = op["name"].as_str().unwrap();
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
        let mut shape = json!({});
        for key in variables.as_object().unwrap().keys() {
            shape[key] = op["variables"][key].clone();
        }
        let rest = match name {
            "getProjectRootRef" => project,
            "mergeRequestId" | "mergeRequestSubscribed" => &review,
            _ => &issue,
        };
        for &(role, actor) in &actors {
            println!("\nGQL_PROBE {}", rows.len() + 1);
            let reply = api(
                base,
                "/api/graphql",
                actor,
                "POST",
                Some(json!({"query":op["query"],"variables":variables,"operationName":name})),
                200,
            );
            let revoked = role == "revoked";
            let result = if name == "getUserWorkItemsPreferences" {
                let actor_id = api(base, "/api/v4/user", actor, "GET", None, 200)["id"]
                    .as_i64()
                    .expect("missing actor id");
                preferences_result(&reply, actor_id, revoked)
            } else {
                query_result(name, &reply, &baseline, rest, revoked, ce)
            }
            .unwrap_or_else(|error| {
                // Report the index and a fixed query_result category even if
                // one of the private captures later fails to complete.
                println!("\nGQL_REJECT {} {error}", rows.len() + 1);
                failures.push((name, role, error));
                json!({"error":error})
            });
            rows.push(json!({"name":name,"role":role,"variables":shape,"result":result}));
        }
    }
    println!(
        "\nChecked {} page queries and {} GraphQL requests",
        bundle.queries.len(),
        rows.len()
    );
    if let Some(output) = output {
        let result = json!({
            "run":output.run,"upstream":UPSTREAM,"side":if ce {"ce"} else {"forge"},
            "candidate":output.candidate, "binary_sha256":output.binary_sha256,
            "bundle_sha256":bundle.digest,"page_queries":bundle.queries.len(),
            "requests_executed":rows.len(),"rows":rows
        });
        serde_json::to_writer(output.file, &result).unwrap();
        println!("\nGQL_CAPTURE responses");
        // Keep schema collection independent of the browser request count.
        if let Some(path) = env::var_os("FORGE_TEST_GRAPHQL_SCHEMA") {
            capture_schema(base, owner, path);
            println!("\nGQL_CAPTURE schema");
        }
    }
    assert!(
        failures.is_empty(),
        "browser operation failures {failures:?}"
    );
    println!("\nCE_CASE graphql.operations");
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
            check_subscription(
                base,
                owner,
                peer,
                project,
                &mr,
                &json!({
                    "query":SUBSCRIPTION,"variables":{"fullPath":"ID!","iid":"String!","subscribedState":"Boolean!"}
                }),
            );
        },
    );
}

fn check_subscription(
    base: &str,
    owner: &NamedTempFile,
    peer: &NamedTempFile,
    project: &Value,
    mr: &Value,
    mutation: &Value,
) -> Vec<Value> {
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
                "query":mutation["query"],"operationName":SIDEBAR,
                "variables":{"fullPath":project["path_with_namespace"],
                "iid":mr["iid"].to_string(),"subscribedState":desired}
            })),
            200,
        )
    };
    let initial = read(owner);
    add();
    assert!(!read(peer));
    let mut rows = Vec::new();
    for want in [true, false, true] {
        println!("\nGQL_PROBE {}", rows.len() + 1);
        let reply = toggle(want);
        assert!(reply.get("errors").is_none());
        let data = &reply["data"]["updateIssuableSubscription"];
        assert!(data["errors"] == json!([]));
        assert_eq!(subscription_state(&data["issuable"], mr), Ok(want));
        assert_eq!(read(peer), want);
        assert_eq!(read(owner), initial);
        rows.push(json!({"name":SIDEBAR,"role":"reporter",
            "variables":mutation["variables"],
            "result":{"error":null,"desired":want,"persisted":want,"owner_unchanged":true}}));
    }
    api(
        base,
        &format!("{path}/members/{peer_id}"),
        owner,
        "DELETE",
        None,
        204,
    );
    println!("\nGQL_PROBE {}", rows.len() + 1);
    let denied = toggle(false);
    let errors = denied["errors"].as_array().unwrap();
    assert_eq!(errors.len(), 1);
    assert!(errors[0]["path"] == json!(["updateIssuableSubscription"]));
    assert!(errors[0]["message"] == DENIED);
    assert!(denied["data"]["updateIssuableSubscription"].is_null());
    api(base, &detail, peer, "GET", None, 404);
    add();
    assert!(read(peer));
    assert_eq!(read(owner), initial);
    api(
        base,
        &format!("{path}/members/{peer_id}"),
        owner,
        "DELETE",
        None,
        204,
    );
    api(base, &detail, peer, "GET", None, 404);
    rows.push(
        json!({"name":SIDEBAR,"role":"revoked","variables":mutation["variables"],
        "result":{"error":"denied","desired":false,"persisted":true,"owner_unchanged":true}}),
    );
    rows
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

#[test]
fn diff_readiness_rejects_a_ready_response_at_the_deadline() {
    let (expected, ready) = diff_fixture();
    let clock = std::cell::Cell::new(Duration::ZERO);
    let timeout = Duration::from_secs(1);
    let error = expected
        .wait(
            timeout,
            || {
                clock.set(timeout);
                ready.clone()
            },
            || clock.get(),
            |_| panic!("the late response must end polling"),
        )
        .unwrap_err();
    assert!(error.contains("timed out"));
}

#[test]
#[should_panic(expected = "unchanged path matched a ready diff")]
fn diff_readiness_rejects_matches_on_the_unchanged_path() {
    let (expected, ready) = diff_fixture();
    assert!(expected.ready(&ready));
    expected.check_blobs(|_| {
        json!({"count":1,"nodes":[{"id":"gid://gitlab/MergeRequest/6",
            "title":"Fixture review","sourceBranch":"topic"}]})
    });
}
