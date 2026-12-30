use super::{deploy_keys::api, paired::with_project, wait_for};
use serde_json::{Value, json};
use std::collections::HashSet;
use tempfile::NamedTempFile;

const SIDEBAR: &str = r#"
query mergeRequestRelatedWorkItems($id: MergeRequestID!) {
  mergeRequest(id: $id) {
    id iid title reference(full: true)
    userPermissions { adminMergeRequest }
    workItemRelations {
      nodes {
        id linkType fromMrDescription
        workItem { id iid title webPath webUrl namespace { id fullPath } }
      }
    }
  }
}
"#;

const FILTERS: &str = r#"
query($id: MergeRequestID!, $types: [MergeRequestWorkItemLinkType!], $after: String) {
  mergeRequest(id: $id) {
    workItemRelations(types: $types, first: 1, after: $after) {
      pageInfo { endCursor hasNextPage }
      nodes { id linkType workItem { iid } }
    }
  }
}
"#;

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn merge_request_work_items_filter_confidential_mentions_and_follow_edits() {
    with_project(
        json!({
            "visibility":"public", "default_branch":"main", "initialize_with_readme":true,
            "merge_requests_access_level":"enabled"
        }),
        exercise,
    );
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
    let issues = [
        "Closing",
        "Mention",
        "Confidential",
        "From commit",
        "Code sample",
    ]
    .map(|title| {
        create(
            "issues",
            json!({"title":title,"confidential":title=="Confidential"}),
        )
    });
    let [close, mention, hidden, commit, sample] =
        issues.each_ref().map(|issue| issue["iid"].to_string());
    let search = |actor: &NamedTempFile, term: &str| {
        let response = api(
            base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({
                "query":r#"query projectWorkItems($path:ID!,$term:String,$in:[IssuableSearchableField!],$types:[WorkItemsTypeID!]) {
                    project(fullPath:$path) {
                        workItems(search:$term,state:opened,in:$in,workItemTypeIds:$types) {
                            nodes { id title iid titleHtml confidential webUrl namespace { id fullPath } workItemType { id name iconName } }
                        }
                    }
                }"#,
                "variables":{"path":project["path_with_namespace"],"term":term,"in":["TITLE"]}
            })),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["project"]["workItems"]["nodes"].clone()
    };
    assert_eq!(search(owner, "Confidential")[0]["iid"], hidden);
    assert_eq!(search(peer, "Confidential"), json!([]));
    assert_eq!(search(peer, "Closing")[0]["iid"], close);
    create(
        "repository/commits",
        json!({"branch":"topic","start_branch":"main","commit_message":format!("Fixes #{commit}"),
        "actions":[{"action":"create","file_path":"README.txt","content":"Data"}]}),
    );
    let review = create(
        "merge_requests",
        json!({
            "title":format!("See #{mention}"), "source_branch":"topic","target_branch":"main",
            "description":format!("Closes #{close}\n\nSee #{close} and #{hidden}. Example `#{sample}`.")
        }),
    );
    let relations = |actor: &NamedTempFile, query: &str, mut variables: Value| {
        variables["id"] = json!(format!("gid://gitlab/MergeRequest/{}", review["id"]));
        let reply = api(
            base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["mergeRequest"]["workItemRelations"].clone()
    };
    let verify = |actor: &NamedTempFile, expected: &[(&str, &str)]| {
        // CE refreshes references asynchronously when a diff is generated.
        let nodes = wait_for(40, "the expected issue references", || {
            let result = relations(actor, SIDEBAR, json!({}));
            let nodes = result["nodes"].as_array().unwrap();
            let matches = nodes
                .iter()
                .map(|node| {
                    (
                        node["workItem"]["iid"].as_str().unwrap(),
                        node["linkType"].as_str().unwrap(),
                    )
                })
                .eq(expected.iter().copied());
            matches.then(|| nodes.clone())
        });
        let mut ids = HashSet::new();
        for node in &nodes {
            let id = node["id"].as_str().unwrap();
            assert!(id.starts_with("gid://gitlab/MergeRequestIssue/") && ids.insert(id));
            assert_eq!(node["fromMrDescription"], true);
            let item = &node["workItem"];
            let iid = item["iid"].as_str().unwrap();
            let number = iid.parse::<u64>().unwrap();
            let issue = issues.iter().find(|row| row["iid"] == number).unwrap();
            assert_eq!(item["id"], format!("gid://gitlab/WorkItem/{}", issue["id"]));
            assert_eq!(item["title"], issue["title"]);
            assert!(
                item["namespace"]["id"]
                    .as_str()
                    .unwrap()
                    .starts_with("gid://gitlab/Namespaces::ProjectNamespace/")
            );
            assert_eq!(
                item["namespace"]["fullPath"],
                project["path_with_namespace"]
            );
            let web = format!(
                "/{}/-/work_items/{iid}",
                project["path_with_namespace"].as_str().unwrap()
            );
            assert_eq!(item["webPath"], web);
            assert!(item["webUrl"].as_str().unwrap().ends_with(&web));
        }
        nodes
    };
    let expected: [(&str, &str); 4] = [
        (&hidden, "MENTIONED"),
        (&mention, "MENTIONED"),
        (&commit, "CLOSES"),
        (&close, "CLOSES"),
    ];
    let all = verify(owner, &expected);
    assert_eq!(verify(peer, &expected[1..]), all[1..]);
    let first = relations(owner, FILTERS, json!({"types":["CLOSES"]}));
    assert_eq!(first["nodes"][0]["id"], all[2]["id"]);
    assert_eq!(first["pageInfo"]["hasNextPage"], true);
    let second = relations(
        owner,
        FILTERS,
        json!({"types":["CLOSES"],"after":first["pageInfo"]["endCursor"]}),
    );
    assert_eq!(second["nodes"][0]["id"], all[3]["id"]);
    assert_eq!(second["pageInfo"]["hasNextPage"], false);
    assert_eq!(
        relations(owner, FILTERS, json!({"types":["RELATED"]}))["nodes"],
        json!([])
    );
    api(
        base,
        &format!("{path}/merge_requests/{}", review["iid"]),
        owner,
        "PUT",
        Some(json!({"title":"Revised","description":format!("Resolves #{mention}")})),
        200,
    );
    verify(owner, &[(&commit, "CLOSES"), (&mention, "CLOSES")]);
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl or a disposable CE with two users"]
fn explicit_sidebar_links_control_which_issue_closes_on_merge() {
    with_project(
        json!({"visibility":"public","default_branch":"main","initialize_with_readme":true}),
        |base, owner, peer, project| {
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
            let [close, related, removed] = ["Closing", "Related", "Detached"]
                .map(|title| create("issues", json!({"title":title})));
            create(
                "repository/commits",
                json!({
                    "branch":"link","start_branch":"main","commit_message":"Connect the work items",
                    "actions":[{"action":"create","file_path":"task.txt","content":"Review"}]
                }),
            );
            let mr = create(
                "merge_requests",
                json!({"source_branch":"link","target_branch":"main","title":"Review links"}),
            );
            let target =
                json!({"projectPath":project["path_with_namespace"],"iid":mr["iid"].to_string()});
            let mutate = |actor: &NamedTempFile, query: &str, input: Value| {
                api(
                    base,
                    "/api/graphql",
                    actor,
                    "POST",
                    Some(json!({"query":query,"variables":{"input":input}})),
                    200,
                )
            };
            let add = "mutation($input:MergeRequestCreateWorkItemRelationsInput!){mergeRequestCreateWorkItemRelations(input:$input){errors workItemRelations{id linkType fromMrDescription workItem{id}}}}";
            let remove = "mutation($input:MergeRequestDestroyWorkItemRelationsInput!){mergeRequestDestroyWorkItemRelations(input:$input){errors removedRelationIds}}";
            let mut input = target.clone();
            let gid = |issue: &Value| format!("gid://gitlab/WorkItem/{}", issue["id"]);
            input["workItemIds"] = json!([gid(&close), gid(&removed)]);
            input["linkType"] = json!("CLOSES");
            let denied = mutate(peer, add, input.clone());
            assert!(
                denied["errors"].is_array()
                    || denied["data"]["mergeRequestCreateWorkItemRelations"]["errors"][0]
                        .is_string()
            );
            let added = mutate(owner, add, input.clone());
            let rows = &added["data"]["mergeRequestCreateWorkItemRelations"]["workItemRelations"];
            assert_eq!(rows[0]["fromMrDescription"], false);
            let detached = rows
                .as_array()
                .and_then(|nodes| nodes.iter().find(|r| r["workItem"]["id"] == gid(&removed)));
            let detached_id = detached.map(|row| &row["id"]);
            assert!(detached_id.is_some_and(Value::is_string));
            let mut deletion = target;
            deletion["ids"] = json!([detached_id]);
            let deleted = mutate(owner, remove, deletion.clone());
            assert_eq!(
                deleted["data"]["mergeRequestDestroyWorkItemRelations"]["removedRelationIds"],
                deletion["ids"]
            );
            input["workItemIds"] = json!([gid(&related)]);
            input["linkType"] = json!("RELATED");
            let linked = mutate(owner, add, input);
            assert_eq!(
                linked["data"]["mergeRequestCreateWorkItemRelations"]["workItemRelations"][0]["linkType"],
                "RELATED"
            );
            let review_path = format!("{path}/merge_requests/{}", mr["iid"]);
            let get = |url: &str| api(base, url, owner, "GET", None, 200);
            let closings = get(&format!("{review_path}/closes_issues"));
            assert_eq!(closings.as_array().map(Vec::len), Some(1));
            assert_eq!(closings[0]["id"], close["id"]);
            wait_for(60, "a mergeable branch", || {
                let state = get(&review_path);
                (state["merge_status"] == "can_be_merged"
                    || state["detailed_merge_status"] == "mergeable")
                    .then_some(())
            });
            api(
                base,
                &format!("{review_path}/merge"),
                owner,
                "PUT",
                Some(json!({})),
                200,
            );
            let state =
                |issue: &Value| get(&format!("{path}/issues/{}", issue["iid"]))["state"].clone();
            wait_for(60, "closure of the linked issue", || {
                (state(&close) == "closed").then_some(())
            });
            assert_eq!(state(&related), "opened");
            assert_eq!(state(&removed), "opened");
        },
    );
}
