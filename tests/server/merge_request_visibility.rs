use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{io::Write, path::Path, process::Command};

fn sidebar_namespace(base: &str, actor: Option<&str>, full_path: &str) -> Value {
    // GitLab FOSS super_sidebar.query.graphql with its imported CE fragment.
    let payload = json!({
        "operationName": "getAsyncSuperSidebarData",
        "variables": {"fullPath": full_path},
        "query": "query getAsyncSuperSidebarData($fullPath: ID!) {
            namespace(fullPath: $fullPath) { id sidebar { ...SuperSideBarCount } }
        }
        fragment SuperSideBarCount on NamespaceSidebar {
            openIssuesCount openMergeRequestsCount openWorkItemsCount
        }"
    })
    .to_string();
    let mut args = vec!["--json", &payload];
    if let Some(actor) = actor {
        args.extend(["-H", actor]);
    }
    let (status, body) = request(base, "/api/graphql", &args);
    assert_eq!(status, 200, "{body}");
    let response: Value = serde_json::from_str(&body).unwrap();
    assert!(response.get("errors").is_none(), "{response}");
    response["data"]["namespace"].clone()
}

fn merge_request_list(base: &str, actor: Option<&str>, variables: Value) -> Value {
    let payload = json!({
        "operationName": "ProjectMergeRequests",
        "variables": variables,
        "query": "query ProjectMergeRequests($fullPath: ID!, $after: String, $sort: MergeRequestSort,
                                        $limit: Int, $not: MergeRequestsResolverNegatedParams,
                                        $in: [IssuableSearchableField!]) {
            namespace: project(fullPath: $fullPath) {
                id
                mergeRequests(first: 1, after: $after, sort: $sort, not: $not, in: $in) {
                    count(limit: $limit)
                    pageInfo { startCursor endCursor hasNextPage hasPreviousPage }
                    nodes {
                        id iid title titleHtml state draft
                        createdAt updatedAt mergedAt downvotes upvotes
                        resolvedDiscussionsCount resolvableDiscussionsCount webPath
                        assignees { nodes { ...User } }
                        reviewers { nodes { ...User } }
                        author { ...User }
                        labels { nodes { id title color description archived } }
                        milestone { id dueDate startDate webPath title }
                        headPipeline { id detailedStatus { id icon text detailsPath } }
                        conflicts commitCount sourceBranchExists targetBranchExists targetBranch targetBranchPath
                        taskCompletionStatus { completedCount count } hidden
                        project { id repository { rootRef } }
                        approved approvedBy { nodes { id } }
                    }
                }
                opened: mergeRequests(state: opened) { count }
                closed: mergeRequests(state: closed) { count }
            }
        }
        fragment User on User { id avatarUrl name username webUrl webPath }"
    })
    .to_string();
    let mut args = vec!["--json", &payload];
    if let Some(actor) = actor {
        args.extend(["-H", actor]);
    }
    let (status, body) = request(base, "/api/graphql", &args);
    assert_eq!(status, 200, "{body}");
    let response: Value = serde_json::from_str(&body).unwrap();
    assert!(response.get("errors").is_none(), "{response}");
    response["data"]["namespace"].clone()
}

fn check_graphql_batch(postgres: &Postgres, root: &Path, base: &str, full_path: &str, iid: &str) {
    let mut password = tempfile::NamedTempFile::new_in(root).unwrap();
    writeln!(password, "local-test-password").unwrap();
    checked(
        postgres
            .forge()
            .args(["set-password", "reporter"])
            .stdin(password.reopen().unwrap()),
    );
    let cookies = tempfile::NamedTempFile::new_in(root).unwrap();
    let cookies = cookies.path().to_str().unwrap();
    let (status, html) = request(base, "/users/sign_in", &["--cookie-jar", cookies]);
    assert_eq!(status, 200);
    let csrf = html
        .split_once("name=\"csrf-token\" content=\"")
        .unwrap()
        .1
        .split_once('"')
        .unwrap()
        .0;
    let origin = format!("Origin: {base}");
    assert_eq!(
        request(
            base,
            "/users/sign_in",
            &[
                "--cookie",
                cookies,
                "--cookie-jar",
                cookies,
                "--header",
                &origin,
                "--data-urlencode",
                "user[login]=reporter",
                "--data-urlencode",
                "user[password]=local-test-password",
                "--data-urlencode",
                &format!("authenticity_token={csrf}"),
            ],
        )
        .0,
        303
    );
    let viewer = json!({"query":"{ currentUser { username } }"});
    let lookup = json!({
        "operationName": "GetMergeRequestState",
        "query": "query GetMergeRequestState($fullPath: ID!, $iid: String!) {
            project(fullPath: $fullPath) { mergeRequest(iid: $iid) { iid state } }
        }",
        "variables":{"fullPath":full_path,"iid":iid}
    });
    let batch = json!([viewer.clone(), lookup]).to_string();
    let (status, body) = request(base, "/api/graphql", &["--json", &batch]);
    assert_eq!(status, 200, "{body}");
    let result: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(result[0]["data"]["currentUser"], Value::Null);
    assert_eq!(result[1]["data"]["project"]["mergeRequest"], Value::Null);
    let session = |origin: &str, body: &str| {
        request(
            base,
            "/api/graphql",
            &["--cookie", cookies, "--header", origin, "--json", body],
        )
    };
    assert_eq!(session("Origin: https://unrelated.invalid", &batch).0, 403);
    let (status, body) = session(&origin, &batch);
    assert_eq!(status, 200, "{body}");
    let result: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(result[0]["data"]["currentUser"]["username"], "reporter");
    assert_eq!(result[1]["data"]["project"]["mergeRequest"]["iid"], iid);
    assert_eq!(
        result[1]["data"]["project"]["mergeRequest"]["state"],
        "opened"
    );
    assert_eq!(
        session(&origin, &json!(vec![viewer.clone(); 17]).to_string()).0,
        400
    );
    let aliases = (0..5)
        .map(|index| format!("v{index}: mergeRequests {{ count }}"))
        .collect::<Vec<_>>()
        .join("\n");
    let too_complex = json!({
        "query": format!("query ($fullPath: ID!) {{ project(fullPath: $fullPath) {{ {aliases} }} }}"),
        "variables":{"fullPath":full_path}
    });
    let (status, body) = session(&origin, &json!([viewer, too_complex]).to_string());
    assert_eq!(status, 200, "{body}");
    let result: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(result[0]["data"]["currentUser"]["username"], "reporter");
    assert!(result[1]["errors"][0]["message"].is_string(), "{result}");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn anonymous_merge_request_detail_hides_the_private_project() {
    use super::{Api, GitAccount};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reporter = GitAccount::create(&db, root.path(), &base, "reporter");
    let owner = Api::new(&base, &owner);
    let reporter = Api::new(&base, &reporter);
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private",
               "initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let unknown = format!("{scope}/merge_requests/999999/diffs");
    let absent = "/api/v4/projects/999999/merge_requests/999999/diffs";
    for path in [unknown.as_str(), absent] {
        let hidden = reporter.expect("GET", path, None, 404);
        assert_eq!(
            serde_json::from_str::<Value>(&hidden).unwrap(),
            json!({"message":"404 Project Not Found"})
        );
    }
    owner.post(
        &format!("{scope}/members"),
        json!({"user_id":reporter.get("/api/v4/user")["id"],"access_level":20}),
    );
    owner.post(
        &format!("{scope}/repository/files/change"),
        json!({"branch":"topic","start_branch":"main","content":"change","commit_message":"Start a review"}),
    );
    let collection = format!("{scope}/merge_requests");
    let mr = owner.post(
        &collection,
        json!({"title":"Sample change","source_branch":"topic","target_branch":"main"}),
    );
    let detail = format!("{collection}/{}", mr["iid"]);
    let stats = format!("{detail}/time_stats");
    let empty = json!({
        "time_estimate":0, "total_time_spent":0,
        "human_time_estimate":null, "human_total_time_spent":null
    });
    let check = |response: &Value| {
        assert_eq!(response["id"], mr["id"]);
        assert_eq!(response["time_stats"], empty);
        assert_eq!(reporter.get(&stats), empty);
    };
    check(&mr);
    check(&reporter.get(&detail));
    reporter.post(&format!("{detail}/notes"), json!({"body":"Checked"}));
    for event in ["close", "reopen"] {
        check(&owner.put(&detail, json!({"state_event":event})));
    }
    check(&reporter.get(&detail));
    assert_eq!(request(&base, &stats, &[]).0, 404);
    for (actor, iid) in [(reporter, 999999), (owner, 999998)] {
        let missing = actor.expect("GET", &format!("{collection}/{iid}"), None, 404);
        assert_eq!(
            serde_json::from_str::<Value>(&missing).unwrap(),
            json!({"message":"404 Not found"})
        );
    }
    let diffs = format!("{detail}/diffs");
    assert_eq!(reporter.get(&diffs)[0]["new_path"], "change");
    for (actor, iid) in [(reporter, 999999), (reporter, 999999), (owner, 999998)] {
        let missing = actor.expect("GET", &format!("{collection}/{iid}/diffs"), None, 404);
        assert_eq!(
            serde_json::from_str::<Value>(&missing).unwrap(),
            json!({"message":"404 Not found"})
        );
    }
    for path in [&scope, &detail, &diffs, &unknown] {
        let (status, body) = request(&base, path, &[]);
        assert_eq!(status, 404);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"message":"404 Project Not Found"})
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_visibility_controls_direct_and_related_reads() -> serde_json::Result<()> {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let token = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&token).unwrap().trim();
        let credential = STANDARD.encode(format!("{username}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {credential}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument, token.to_owned())
    };
    let (_owner_headers, owner, _) = account("owner");
    let (_reader_headers, reporter, reporter_token) = account("reporter");
    let (_outsider_headers, outsider, _) = account("outsider");
    let (_guest_headers, guest, _) = account("guest");
    let (app, base) = serve(postgres.forge(), root);
    let api = |actor: Option<&str>, method, path: &str, data: Option<Value>, expected| {
        let mut options = vec!["-X", method];
        if let Some(actor) = actor {
            options.extend(["-H", actor]);
        }
        let payload = data.map(|data| data.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, path, &options);
        assert_eq!(status, expected, "{method} {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap_or(Value::Null)
    };
    let owner_header = owner.as_str();
    let owner = Some(owner_header);
    let reporter_header = reporter.as_str();
    let reporter = Some(reporter_header);
    let outsider_header = outsider.as_str();
    let outsider = Some(outsider_header);
    let guest_header = guest.as_str();
    let guest = Some(guest_header);
    let post = |path: &str, data: Value| api(owner, "POST", path, Some(data), 201);
    post("/api/projects", json!({"name":"legacy"}));
    let legacy = api(owner, "GET", "/api/v4/projects/owner%2Flegacy", None, 200);
    assert!(legacy.get("merge_requests_access_level").is_none());
    let legacy_merge = post(
        "/api/v4/projects",
        json!({"name":"legacy-merge","merge_method":null}),
    );
    assert!(legacy_merge["merge_method"].is_null());
    let project = post(
        "/api/v4/projects",
        json!({"name":"mr-visibility","visibility":"public","initialize_with_readme":true}),
    );
    assert_eq!(project["merge_requests_access_level"], "enabled");
    assert_eq!(project["merge_method"], "merge");
    let project_id: i64 = serde_json::from_value(project["id"].clone())?;
    let sql = format!(
        "SELECT json_build_array(namespace_id, project_namespace_id)
         FROM public.projects WHERE id={project_id}"
    );
    let mut psql = Command::new("psql");
    psql.args([
        "-XAtqw",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        postgres.dsn.as_str(),
    ]);
    let (owner_id, namespace_id): (i64, i64) =
        serde_json::from_slice(&checked(psql.args(["-c", &sql])))?;
    assert_eq!(project["namespace"]["id"], owner_id);
    assert_ne!(namespace_id, owner_id);
    assert_ne!(namespace_id, project_id);
    let namespace_gid = format!("gid://gitlab/Namespaces::ProjectNamespace/{namespace_id}");
    let scope = format!("/api/v4/projects/{project_id}");
    let full_path = project["path_with_namespace"].as_str().unwrap();
    let project_overview = json!({
        "operationName":"getProjectByPath",
        "variables":{"fullPath":full_path},
        "query":"query getProjectByPath($fullPath: ID!) { project(fullPath: $fullPath) { ...Project } }
        fragment Project on Project {
            ...ProjectInterface path editPath archived isSelfArchived topics forksCount starCount visibility
            openMergeRequestsCount openIssuesCount descriptionHtml createdAt updatedAt lastActivityAt
            mergeRequestsAccessLevel { stringValue } issuesAccessLevel { stringValue }
            forkingAccessLevel { stringValue } maxAccessLevel { integerValue } isCatalogResource
            exploreCatalogPath isPublished pipeline { id detailedStatus { ...CiIcon } }
            markedForDeletion isSelfDeletionInProgress isSelfDeletionScheduled permanentDeletionDate
        }
        fragment ProjectInterface on ProjectInterface {
            id fullPath avatarUrl name nameWithNamespace webUrl
            userPermissions { archiveProject removeProject viewEditPage canLeave changeNamespace }
        }
        fragment CiIcon on DetailedStatus { id icon text detailsPath }"
    });
    let overview = api(owner, "POST", "/api/graphql", Some(project_overview), 200);
    assert!(overview.get("errors").is_none(), "{overview}");
    let overview = &overview["data"]["project"];
    assert_eq!(overview["fullPath"], full_path);
    assert_eq!(overview["nameWithNamespace"], "owner / mr-visibility");
    assert_eq!(overview["maxAccessLevel"]["integerValue"], 50);
    assert_eq!(overview["starCount"], 0);
    assert!(overview["createdAt"].is_string());
    let star = |actor, starred| {
        api(
            actor,
            "POST",
            "/api/graphql",
            Some(json!({
                "variables":{"projectId":overview["id"],"starred":starred},
                "query":"mutation setStarStatus($projectId: ProjectID!, $starred: Boolean!) {
                    starProject(input: {projectId: $projectId, starred: $starred}) { count }
                }"
            })),
            200,
        )
    };
    assert!(star(None, true).get("errors").is_some());
    assert_eq!(star(owner, true)["data"]["starProject"]["count"], "1");
    assert_eq!(star(owner, true)["data"]["starProject"]["count"], "1");
    assert_eq!(star(owner, false)["data"]["starProject"]["count"], "0");
    assert!(
        api(None, "GET", &scope, None, 200)
            .get("merge_requests_access_level")
            .is_none()
    );
    let number = api(reporter, "GET", "/api/v4/user", None, 200)["id"].clone();
    post(
        &format!("{scope}/members"),
        json!({"user_id":number,"access_level":20}),
    );
    post(
        &format!("{scope}/members"),
        json!({"user_id":api(guest, "GET", "/api/v4/user", None, 200)["id"],"access_level":10}),
    );
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"sample","ref":"main"}),
    );
    post(
        &format!("{scope}/repository/files/sample.txt"),
        json!({
            "branch":"sample","content":"Sample","commit_message":"Add sample"
        }),
    );
    let collection = format!("{scope}/merge_requests");
    let mr = post(
        &collection,
        json!({"title":"Sample change","source_branch":"sample","target_branch":"main"}),
    );
    let list = merge_request_list(
        &base,
        None,
        json!({"fullPath":full_path,"sort":"created_desc","not":{},"in":["TITLE"]}),
    );
    assert_eq!(list["opened"]["count"], 1);
    assert_eq!(list["closed"]["count"], 0);
    let nodes = &list["mergeRequests"]["nodes"];
    assert_eq!(nodes.as_array().unwrap().len(), 1);
    assert_eq!(
        nodes[0]["id"],
        format!("gid://gitlab/MergeRequest/{}", mr["id"])
    );
    assert_eq!(nodes[0]["iid"], mr["iid"].to_string());
    assert_eq!(nodes[0]["titleHtml"], "Sample change");
    assert_eq!(nodes[0]["state"], "opened");
    assert_eq!(nodes[0]["sourceBranchExists"], true);
    assert_eq!(nodes[0]["targetBranchExists"], true);
    assert_eq!(nodes[0]["commitCount"], 1);
    assert_eq!(nodes[0]["project"]["repository"]["rootRef"], "main");
    assert_eq!(nodes[0]["author"]["username"], "owner");
    let detail = |actor| {
        let payload = json!({
            "operationName": "ProjectMergeRequest",
            "variables": {"projectPath":full_path,"iid":mr["iid"].to_string()},
            "query": "query ProjectMergeRequest($projectPath: ID!, $iid: String!) {
                project(fullPath: $projectPath) {
                    mergeRequest(iid: $iid) {
                        id state commitCount preparedAt diffStatsSummary { fileCount }
                        pipelineCreationRequests { status userInitiated error pipeline { id } }
                        approvedBy { nodes { ...User } }
                        userPermissions { canApprove canMerge updateMergeRequest }
                        currentUserTodos(state: pending) { nodes { id } }
                    }
                }
            }
            fragment User on User { id username }"
        });
        let response = api(actor, "POST", "/api/graphql", Some(payload), 200);
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["project"]["mergeRequest"].clone()
    };
    let anonymous_detail = detail(None);
    assert_eq!(anonymous_detail["id"], nodes[0]["id"]);
    assert_eq!(anonymous_detail["diffStatsSummary"]["fileCount"], 1);
    assert!(anonymous_detail["preparedAt"].as_str().is_some());
    assert_eq!(anonymous_detail["userPermissions"]["canMerge"], false);
    assert_eq!(anonymous_detail["currentUserTodos"]["nodes"], json!([]));
    let owner_detail = detail(owner);
    assert_eq!(owner_detail["userPermissions"]["canMerge"], true);
    assert_eq!(owner_detail["userPermissions"]["canApprove"], true);
    assert_eq!(owner_detail["userPermissions"]["updateMergeRequest"], true);
    let attempts = super::wait_for(8, "automatic pipeline creation", || {
        let attempts = detail(owner)["pipelineCreationRequests"].clone();
        (attempts[0]["status"] == "FAILED").then_some(attempts)
    });
    assert_eq!(
        attempts,
        json!([{"status":"FAILED","error":"Missing CI config file","userInitiated":false,"pipeline":null}])
    );
    let target = format!("{collection}/{}", mr["iid"]);
    let diffs = format!("{target}/diffs");
    let missing_diffs = format!("{collection}/999999/diffs");
    assert_eq!(
        api(None, "GET", &diffs, None, 200)[0]["new_path"],
        "sample.txt"
    );
    assert_eq!(
        api(None, "GET", &missing_diffs, None, 404),
        json!({"message":"404 Not found"})
    );
    let versions = format!("{target}/versions");
    let initial_versions = api(reporter, "GET", &versions, None, 200);
    assert_eq!(initial_versions.as_array().unwrap().len(), 1);
    let initial_version = format!("{versions}/{}", initial_versions[0]["id"]);
    let initial_diff = api(reporter, "GET", &initial_version, None, 200);
    assert_eq!(initial_diff["diffs"][0]["new_path"], "sample.txt");
    api(None, "GET", &versions, None, 401);
    api(
        reporter,
        "GET",
        &format!("{versions}/2147483647"),
        None,
        404,
    );
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"release","ref":"main"}),
    );
    post(
        &format!("{scope}/repository/files/release.txt"),
        json!({"branch":"release","content":"Release","commit_message":"Advance release"}),
    );
    let retargeted = api(
        owner,
        "PUT",
        &target,
        Some(json!({"target_branch":"release"})),
        200,
    );
    let retargeted_versions = api(reporter, "GET", &versions, None, 200);
    assert_eq!(retargeted_versions.as_array().unwrap().len(), 2);
    assert_eq!(retargeted_versions[1], initial_versions[0]);
    assert_eq!(
        retargeted_versions[0]["start_commit_sha"],
        retargeted["diff_refs"]["start_sha"]
    );
    assert_eq!(
        api(reporter, "GET", &initial_version, None, 200),
        initial_diff
    );
    api(
        owner,
        "PUT",
        &target,
        Some(json!({"target_branch":"main"})),
        200,
    );
    let issue = post(
        &format!("{scope}/issues"),
        json!({"title":"Sample issue","assignee_ids":[number]}),
    );
    post(
        &format!("{scope}/issues"),
        json!({"title":"Confidential sample", "confidential":true}),
    );
    api(
        guest,
        "POST",
        &format!("{scope}/issues"),
        Some(json!({"title":"Guest's confidential sample", "confidential":true})),
        201,
    );
    for (actor, open_items, open_mrs) in [
        (owner, 3, Some(1)),
        (reporter, 3, Some(1)),
        (guest, 1, Some(1)),
        (outsider, 1, Some(1)),
        (None, 1, Some(1)),
    ] {
        let namespace = sidebar_namespace(&base, actor, full_path);
        assert_eq!(namespace["id"], namespace_gid);
        assert_eq!(
            namespace["sidebar"],
            json!({
                "openIssuesCount":open_items, "openMergeRequestsCount":open_mrs, "openWorkItemsCount":open_items
            })
        );
    }
    assert!(sidebar_namespace(&base, outsider, "owner/missing").is_null());
    let issue = format!("{scope}/issues/{}", issue["iid"]);
    post(
        &format!("{issue}/notes"),
        json!({"body":format!("Related !{}",mr["iid"])}),
    );
    let related = format!("{issue}/related_merge_requests");
    api(None, "GET", &target, None, 200);
    assert_eq!(
        api(reporter, "GET", &related, None, 200)[0]["iid"],
        mr["iid"]
    );

    let dashboard = |actor, assigned: i32, combined: i32| {
        let response = api(
            actor,
            "POST",
            "/api/graphql",
            Some(
                json!({"query":"{currentUser{assignedMergeRequests{count} assigneeOrReviewerMergeRequests{count}}}"}),
            ),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        let user = &response["data"]["currentUser"];
        assert_eq!(
            user["assignedMergeRequests"]["count"], assigned,
            "{response}"
        );
        assert_eq!(
            user["assigneeOrReviewerMergeRequests"]["count"], combined,
            "{response}"
        );
    };
    dashboard(reporter, 0, 0);
    let count_path = "/api/v4/user_counts";
    api(None, "GET", count_path, None, 401);
    assert_eq!(
        api(owner, "GET", count_path, None, 200)["assigned_merge_requests"],
        1
    );
    api(
        owner,
        "PUT",
        &target,
        Some(json!({"assignee_id":number})),
        200,
    );
    dashboard(reporter, 1, 1);
    assert_eq!(
        api(reporter, "GET", count_path, None, 200),
        json!({"merge_requests":1,"assigned_merge_requests":1,
            "review_requested_merge_requests":0,"assigned_issues":1,"todos":2})
    );
    api(
        owner,
        "PUT",
        &target,
        Some(json!({"reviewer_ids":[number]})),
        200,
    );
    dashboard(reporter, 1, 1);
    assert_eq!(
        api(reporter, "GET", count_path, None, 200),
        json!({"merge_requests":0,"assigned_merge_requests":0,
            "review_requested_merge_requests":1,"assigned_issues":1,"todos":3})
    );
    api(reporter, "POST", &format!("{target}/approve"), None, 201);
    assert_eq!(
        api(reporter, "GET", count_path, None, 200)["review_requested_merge_requests"],
        0
    );

    let web = format!("/owner/mr-visibility/-/merge_requests/{}", mr["iid"]);
    let edit = format!("{web}/edit");
    let browser = "Accept: text/html";
    for options in [
        vec!["-H", browser],
        vec!["-H", browser, "-H", outsider_header],
    ] {
        let (status, html) = request(&base, &web, &options);
        assert_eq!(status, 200);
        let heading = html
            .split("<h1")
            .skip(1)
            .filter_map(|s| s.split_once('>'))
            .find(|(attributes, _)| attributes.contains(r#"data-testid="title-content""#))
            .and_then(|(_, body)| body.split_once("</h1>"));
        assert_eq!(heading.map(|(title, _)| title), Some("Sample change"));
    }
    assert_eq!(request(&base, &web, &["-H", reporter_header]).0, 200);
    assert_eq!(request(&base, &edit, &["-H", reporter_header]).0, 404);
    assert_eq!(request(&base, &edit, &["-H", owner_header]).0, 200);
    let author = api(outsider, "GET", "/api/v4/user", None, 200)["id"].clone();
    post(
        &format!("{scope}/members"),
        json!({"user_id":author,"access_level":30}),
    );
    assert_eq!(request(&base, &edit, &["-H", outsider_header]).0, 200);
    post(
        &format!("{scope}/repository/branches"),
        json!({"branch":"authored","ref":"sample"}),
    );
    let authored = api(
        outsider,
        "POST",
        &collection,
        Some(json!({"title":"Authored change","source_branch":"authored","target_branch":"main"})),
        201,
    );
    let member = format!("{scope}/members/{author}");
    api(owner, "PUT", &member, Some(json!({"access_level":20})), 200);
    let own_edit = format!(
        "/owner/mr-visibility/-/merge_requests/{}/edit",
        authored["iid"]
    );
    assert_eq!(request(&base, &own_edit, &["-H", outsider_header]).0, 200);
    assert_eq!(request(&base, &edit, &["-H", outsider_header]).0, 404);
    api(owner, "DELETE", &member, None, 204);
    assert_eq!(request(&base, &own_edit, &["-H", outsider_header]).0, 404);
    api(
        owner,
        "PUT",
        &format!("{collection}/{}", authored["iid"]),
        Some(json!({"state_event":"close"})),
        200,
    );
    assert_eq!(
        sidebar_namespace(&base, owner, full_path)["sidebar"]["openMergeRequestsCount"],
        1
    );
    // first: 1 ensures ordering is applied before cursor pagination. Only the
    // older request has a vote and only the newer request has a closing date.
    post(&format!("{target}/award_emoji"), json!({"name":"thumbsup"}));
    for (sort, first) in [
        ("POPULARITY_DESC", &mr),
        ("POPULARITY_ASC", &authored),
        ("CLOSED_AT_ASC", &authored),
        ("CLOSED_AT_DESC", &authored),
    ] {
        let sorted = merge_request_list(&base, reporter, json!({"fullPath":full_path,"sort":sort}));
        assert_eq!(sorted["mergeRequests"]["count"], 2);
        assert_eq!(
            sorted["mergeRequests"]["nodes"][0]["iid"],
            first["iid"].to_string(),
            "{sort}"
        );
    }
    let list = merge_request_list(&base, reporter, json!({"fullPath":full_path,"limit":1}));
    assert_eq!(list["opened"]["count"], 1);
    assert_eq!(list["closed"]["count"], 1);
    assert_eq!(list["mergeRequests"]["count"], 2);
    assert_eq!(
        list["mergeRequests"]["nodes"][0]["iid"],
        authored["iid"].to_string()
    );
    assert_eq!(list["mergeRequests"]["pageInfo"]["hasNextPage"], true);
    let page = merge_request_list(
        &base,
        reporter,
        json!({"fullPath":full_path,"after":list["mergeRequests"]["pageInfo"]["endCursor"]}),
    );
    assert_eq!(
        page["mergeRequests"]["nodes"][0]["iid"],
        mr["iid"].to_string()
    );
    assert_eq!(page["mergeRequests"]["pageInfo"]["hasPreviousPage"], true);
    assert_eq!(page["mergeRequests"]["pageInfo"]["hasNextPage"], false);
    let downloads = [format!("{web}.diff"), format!("{web}.patch")];
    let git_tip = api(
        owner,
        "GET",
        &format!("{scope}/repository/branches/sample"),
        None,
        200,
    )["commit"]["id"]
        .as_str()
        .unwrap()
        .to_owned();
    for (index, path) in downloads.iter().enumerate() {
        let options = ["--include"];
        let (status, response) = request(&base, path, &options);
        assert_eq!(status, 200);
        let (headers, body) = response.split_once("\r\n\r\n").unwrap();
        let headers = headers.to_ascii_lowercase();
        assert!(headers.contains("content-type: text/plain; charset=utf-8"));
        assert!(headers.contains("x-content-type-options: nosniff"));
        assert!(headers.contains("cache-control: private, no-store"));
        assert_eq!(body.starts_with(&format!("From {git_tip} ")), index == 1);
        assert!(body.contains("diff --git a/sample.txt b/sample.txt"));
        assert!(body.lines().any(|line| line == "+Sample"));
        assert_eq!(
            request(&base, path, &["-H", reporter_header]),
            (200, body.to_owned())
        );
    }
    let changes = format!("{web}/diffs");
    let (status, html) = request(&base, &changes, &[]);
    assert_eq!(status, 200);
    assert!(html.contains(r#"id="diffs" class="tab-pane diffs active""#));

    let private = json!({"merge_requests_access_level":"private","merge_requests_enabled":false});
    for actor in [reporter, outsider] {
        api(actor, "PUT", &scope, Some(private.clone()), 403);
    }
    let fields = api(owner, "PUT", &scope, Some(private), 200);
    assert_eq!(fields["merge_requests_access_level"], "private");
    assert_eq!(fields["merge_requests_enabled"], true);
    assert!(
        sidebar_namespace(&base, outsider, full_path)["sidebar"]["openMergeRequestsCount"]
            .is_null()
    );
    assert_eq!(
        sidebar_namespace(&base, reporter, full_path)["sidebar"]["openMergeRequestsCount"],
        1
    );
    assert_eq!(
        api(outsider, "GET", &scope, None, 200)["merge_requests_enabled"],
        false
    );
    for actor in [None, outsider] {
        api(actor, "GET", &collection, None, 403);
        api(actor, "GET", &target, None, 403);
        api(actor, "GET", &diffs, None, 403);
        assert!(detail(actor).is_null());
        assert!(
            merge_request_list(&base, actor, json!({"fullPath":full_path}))["mergeRequests"]
                .is_null()
        );
    }
    check_graphql_batch(&postgres, root, &base, full_path, &mr["iid"].to_string());
    api(reporter, "GET", &target, None, 200);
    assert_eq!(
        request(
            &base,
            &format!("{target}?private_token={reporter_token}"),
            &[]
        )
        .0,
        200
    );
    for path in &downloads {
        assert_eq!(request(&base, path, &[]).0, 404);
    }
    assert_eq!(request(&base, &web, &[]).0, 404);
    assert_eq!(request(&base, &web, &["-H", browser]).0, 404);
    assert_eq!(request(&base, &changes, &[]).0, 404);
    assert_eq!(request(&base, &changes, &["-H", outsider_header]).0, 404);
    assert_eq!(request(&base, &changes, &["-H", reporter_header]).0, 200);
    let index = "/owner/mr-visibility/-/merge_requests";
    for path in [
        index.to_owned(),
        web.clone(),
        format!("{web}.diff"),
        format!("{web}.patch"),
    ] {
        assert_eq!(
            request(&base, &path, &["-H", reporter_header]).0,
            200,
            "{path}"
        );
    }

    let disabled = api(
        owner,
        "PUT",
        &scope,
        Some(json!({"merge_requests_enabled":false})),
        200,
    );
    assert_eq!(disabled["merge_requests_access_level"], "disabled");
    assert_eq!(request(&base, &changes, &["-H", owner_header]).0, 404);
    assert!(
        sidebar_namespace(&base, owner, full_path)["sidebar"]["openMergeRequestsCount"].is_null()
    );
    api(owner, "GET", &target, None, 403);
    api(owner, "GET", &initial_version, None, 403);
    for actor in [None, reporter, owner] {
        api(actor, "GET", &diffs, None, 403);
        api(actor, "GET", &missing_diffs, None, 403);
    }
    for path in [
        index.to_owned(),
        web.clone(),
        edit,
        format!("{web}.diff"),
        format!("{web}.patch"),
    ] {
        assert_eq!(
            request(&base, &path, &["-H", owner_header]).0,
            404,
            "{path}"
        );
    }
    for path in &downloads {
        assert_eq!(request(&base, path, &[]).0, 404);
    }
    assert_eq!(api(owner, "GET", &related, None, 200), json!([]));
    api(
        owner,
        "PUT",
        &scope,
        Some(json!({"merge_requests_access_level":"unknown"})),
        400,
    );
    assert_eq!(
        api(owner, "GET", &scope, None, 200)["merge_requests_access_level"],
        "disabled"
    );
    api(
        owner,
        "PUT",
        &scope,
        Some(json!({"merge_requests_enabled":true})),
        200,
    );
    api(None, "GET", &target, None, 200);
    assert_eq!(
        api(reporter, "GET", &related, None, 200)[0]["iid"],
        mr["iid"]
    );
    let before_restart = downloads.each_ref().map(|path| request(&base, path, &[]));
    assert!(before_restart.iter().all(|(status, _)| *status == 200));
    drop(app);
    let (_restarted, base) = serve(postgres.forge(), root);
    let (version_status, version_body) = request(&base, &initial_version, &["-H", reporter_header]);
    assert_eq!(version_status, 200);
    let restored: Value = serde_json::from_str(&version_body).unwrap();
    let mut expected = initial_diff;
    let sha = expected["commits"][0]["id"].as_str().unwrap();
    expected["commits"][0]["web_url"] = json!(format!("{base}/owner/mr-visibility/-/commit/{sha}"));
    assert_eq!(restored, expected);
    for (path, expected) in downloads.iter().zip(&before_restart) {
        assert_eq!(&request(&base, path, &[]), expected);
    }
    let repo = format!("{base}/owner/mr-visibility.git");
    let refs = checked(Command::new("git").args(["ls-remote", &repo, "refs/heads/sample"]));
    assert_eq!(
        std::str::from_utf8(&refs).unwrap().trim(),
        format!("{git_tip}\trefs/heads/sample")
    );
    for update in [
        "SET merge_requests_access_level=NULL",
        "SET visibility='private', merge_requests_access_level='enabled'",
    ] {
        checked(Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            &format!("UPDATE public.forge_projects {update} WHERE name='mr-visibility'"),
        ]));
        for (path, expected) in downloads.iter().zip(&before_restart) {
            assert_eq!(request(&base, path, &[]).0, 404);
            assert_eq!(&request(&base, path, &["-H", reporter_header]), expected);
        }
    }
    for actor in [outsider_header, guest_header] {
        for path in &downloads {
            let (status, body) = request(&base, path, &["-H", actor]);
            assert_eq!(status, 404, "{path}");
            assert!(!body.contains("sample.txt") && !body.contains(&git_tip));
        }
    }
    for actor in [None, outsider] {
        assert!(sidebar_namespace(&base, actor, full_path).is_null());
    }
    let restored = sidebar_namespace(&base, reporter, full_path);
    assert_eq!(restored["id"], namespace_gid);
    assert_eq!(restored["sidebar"]["openWorkItemsCount"], 3);
    Ok(())
}
