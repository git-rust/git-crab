use super::{Api, GitAccount, Postgres, header_value, request_with_headers, serve};
use serde_json::{Value, json};

fn fixture(test: impl FnOnce(Api<'_>, Api<'_>, &str, &str)) {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let outsider = GitAccount::create(&db, root.path(), &base, "outsider");
    let api = Api::new(&base, &owner);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Almanac","path":"almanac","visibility":"private"}),
    );
    let project = api.post("/api/v4/projects",json!({"name":"leaf","namespace_id":group["id"],"visibility":"private","initialize_with_readme":true,"default_branch":"main"}));
    test(
        api,
        Api::new(&base, &outsider),
        &format!("/api/v4/groups/{}", group["id"]),
        &format!("/api/v4/projects/{}", project["id"]),
    );
}

fn read(api: Api<'_>, path: &str, status: u16) -> (String, String) {
    let file = tempfile::NamedTempFile::new().unwrap();
    let (actual, headers, body) = request_with_headers(
        api.base,
        path,
        &["--header", &api.user.private],
        file.path(),
    );
    assert_eq!(actual, status, "GET {path}: {body}");
    (headers, body)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_issue_references_use_the_requested_namespace() {
    fixture(|api, outsider, parent, project| {
        let other = api.post(&format!("{project}/issues"), json!({"title":"Other"}));
        let child = api.post(
            "/api/v4/groups",
            json!({"name":"Delivery","path":"delivery","parent_id":api.get(parent)["id"],"visibility":"private"}),
        );
        let nested = api.post(
            "/api/v4/projects",
            json!({"name":"parcel","namespace_id":child["id"],"visibility":"private"}),
        );
        let issues = format!("/api/v4/projects/{}/issues", nested["id"]);
        let issue = api.post(&issues, json!({"title":"Shipment"}));
        assert_ne!(other["id"], issue["id"]);
        assert_eq!(other["iid"], issue["iid"]);
        let short = format!("#{}", issue["iid"]);
        let full = format!("almanac/delivery/parcel{short}");
        let item = api.get(&format!("{issues}/{}", issue["iid"]));
        assert_eq!(item["references"]["relative"], short);
        let direct = format!("/api/v4/groups/{}", child["id"]);
        for (group, relative) in [
            (direct.as_str(), format!("parcel{short}")),
            (parent, full.clone()),
        ] {
            let path = format!("{group}/issues?search=Shipment&per_page=1");
            outsider.expect("GET", &path, None, 404);
            let rows = api.get(&path);
            assert_eq!(rows[0]["id"], issue["id"]);
            assert_eq!(rows[0]["_links"], item["_links"], "{path}");
            assert_eq!(
                rows[0]["references"],
                json!({"short":short, "relative":relative, "full":full}),
                "{path}"
            );
        }

        let page = api.get(&format!("{parent}/issues?per_page=2"));
        let rows = page.as_array().expect("group issues must be an array");
        assert_eq!(rows.len(), 2);
        for (expected, relative) in [(&other, format!("leaf{short}")), (&item, full)] {
            let row = rows
                .iter()
                .find(|row| row["id"] == expected["id"])
                .expect("both the direct and nested issues must be listed");
            assert_eq!(row["references"]["relative"], relative);
            assert_eq!(row["_links"], expected["_links"]);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_issue_links_use_the_project_api_path() {
    fixture(|api, outsider, group, project| {
        let issue = api.post(&format!("{project}/issues"), json!({"title":"Shipment"}));
        let path = format!("{project}/issues/{}", issue["iid"]);
        api.put(&path, json!({"state_event":"close"}));
        let collection = format!("{group}/issues?state=closed");
        outsider.expect("GET", &collection, None, 404);
        let rows = api.get(&collection);
        assert_eq!(rows[0]["id"], issue["id"]);
        let url = format!("{}{path}", api.base);
        assert_eq!(
            rows[0]["_links"],
            json!({
                "self": url,
                "notes": format!("{url}/notes"),
                "project": format!("{}{project}", api.base),
                "award_emoji": format!("{url}/award_emoji"),
                "closed_as_duplicate_of": null
            })
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn work_item_links_follow_the_cursor_in_both_directions() {
    fixture(|api, outsider, group, project| {
        for title in ["Zebra", "Amber", "North"] {
            api.post(&format!("{project}/issues"), json!({"title":title}));
        }
        api.put(
            &format!("{project}/issues/2"),
            json!({"state_event":"close"}),
        );
        for scope in [project, group, "/api/v4/namespaces/almanac"] {
            let path = format!(
                "{scope}/-/work_items?include_descendants=true&order_by=title&sort=asc&per_page=2"
            );
            outsider.expect("GET", &path, None, 404);
            let (headers, body) = read(api, &path, 200);
            let first: Value = serde_json::from_str(&body).unwrap();
            assert_eq!(first[0]["title"], "Amber");
            assert_eq!(first[1]["title"], "North");
            let cursor = header_value(&headers, "x-next-cursor").unwrap();
            let link = header_value(&headers, "link").unwrap();
            let url = link
                .strip_prefix('<')
                .unwrap()
                .strip_suffix(">; rel=\"next\"")
                .unwrap();
            assert!(url.ends_with(&format!("cursor={cursor}")));
            let (last, body) = read(api, url.strip_prefix(api.base).unwrap(), 200);
            let rows: Value = serde_json::from_str(&body).unwrap();
            assert_eq!(rows.as_array().unwrap().len(), 1);
            assert_eq!(rows[0]["title"], "Zebra");
            assert_eq!(header_value(&last, "link"), None);
            let previous = header_value(&last, "x-prev-cursor").unwrap();
            let (back, body) = read(api, &format!("{path}&cursor={previous}"), 200);
            assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), first);
            assert_eq!(header_value(&back, "link"), Some(link));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_merge_requests_require_a_filter_beyond_pagination() {
    fixture(|api, _, _, project| {
        api.post(
            &format!("{project}/repository/commits"),
            json!({"branch":"feature","start_branch":"main","commit_message":"Add feature",
                   "actions":[{"action":"create","file_path":"topic.txt","content":"Topic"}]}),
        );
        api.post(
            &format!("{project}/merge_requests"),
            json!({"title":"Active","source_branch":"feature","target_branch":"main"}),
        );

        for query in [
            r#"{ rows: mergeRequests(first: 1, authorUsername: "owner") { count } }"#,
            r#"{ rows: mergeRequests(first: 1, draft: false) { count } }"#,
            r#"{ rows: mergeRequests(state: opened, first: 1) { count } }"#,
        ] {
            let response = graphql(api, query, json!({}));
            assert!(response.get("errors").is_none(), "{response}");
            assert_eq!(response["data"]["rows"]["count"], 1);
        }

        for query in [
            r#"{ currentUser { username } rows: mergeRequests(first: 1) { count } }"#,
            r#"{ currentUser { username } rows: mergeRequests(includeArchived: true) { count } }"#,
            r#"{ currentUser { username } rows: mergeRequests { count } }"#,
            r#"{ currentUser { username } rows: mergeRequests(sort: CREATED_DESC, first: 1) { count } }"#,
            r#"{ currentUser { username } rows: mergeRequests(authorUsername: "  ") { count } }"#,
            r#"{ currentUser { username } rows: mergeRequests(assigneeUsernames: []) { count } }"#,
            r#"query Missing($author: String) {
                currentUser { username } rows: mergeRequests(authorUsername: $author) { count }
            }"#,
        ] {
            let response = graphql(api, query, json!({}));
            let errors = response["errors"].as_array().expect("filter error");
            assert_eq!(errors.len(), 1);
            assert_eq!(
                errors[0]["message"],
                "You must provide at least one filter argument for this query"
            );
            assert_eq!(errors[0]["path"], json!(["rows"]));
            assert_eq!(
                response["data"],
                json!({"currentUser":{"username":"owner"},"rows":null})
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn work_item_fields_extend_the_four_default_keys() {
    fixture(|api, _, group, project| {
        for title in ["Beta", "Alpha"] {
            api.post(&format!("{project}/issues"), json!({"title":title}));
        }
        for scope in [project, group, "/api/v4/namespaces/almanac"] {
            let path = format!(
                "{scope}/-/work_items?include_descendants=true&order_by=title&sort=asc&per_page=1"
            );
            let mut rows = api.get(&path);
            assert_eq!(rows[0]["title"], "Alpha");
            assert_eq!(rows[0].as_object().unwrap().len(), 4);
            for key in ["id", "global_id", "iid", "title"] {
                assert!(rows[0].get(key).is_some());
            }
            rows[0]["state"] = json!("opened");
            assert_eq!(api.get(&format!("{path}&fields=state")), rows);
        }
    });
}

fn publish(api: Api<'_>, project: &str, tag: &str) -> Value {
    api.post(
        &format!("{project}/releases"),
        json!({"tag_name":tag,"ref":"main","name":"Version one","description":"First release"}),
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_releases_track_readable_project_releases() {
    fixture(|api, outsider, group, project| {
        let path = format!("{group}/releases");
        let check = |tags: &[&str]| {
            let (headers, body) = read(api, &path, 200);
            assert_eq!(
                header_value(&headers, "x-total").unwrap(),
                tags.len().to_string()
            );
            let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
            assert_eq!(
                rows.iter()
                    .map(|r| r["tag_name"].as_str().unwrap())
                    .collect::<Vec<_>>(),
                tags
            );
        };
        check(&[]);
        publish(api, project, "v1.0.1");
        let item = format!("{project}/releases/v1.0.1");
        assert_eq!(api.get(&item)["name"], "Version one");
        outsider.expect("GET", &path, None, 404);
        check(&["v1.0.1"]);
        assert_eq!(
            api.get(&format!("{path}?simple=true"))[0]
                .as_object()
                .unwrap()
                .len(),
            6
        );
        api.expect("DELETE", &item, None, 200);
        check(&[]);
        assert_eq!(
            api.get(&format!("{project}/repository/tags/v1.0.1"))["name"],
            "v1.0.1"
        );
    });
}

fn guide(api: Api<'_>, release: &str) -> Value {
    api.post(&format!("{release}/assets/links"),json!({"name":"Guide","url":"https://example.invalid/guide","direct_asset_path":"/docs/guide.txt","link_type":"other"}))
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn latest_release_redirects_asset_lists_and_links() {
    fixture(|api, outsider, _, project| {
        let path = format!("{project}/releases");
        publish(api, project, "v1");
        publish(api, project, "v2");
        let link = guide(api, &format!("{path}/v2"));
        let latest = format!("{path}/permalink/latest/assets/links");
        let check = |tag: &str, suffix: &str| {
            let (headers, _) = read(api, &format!("{latest}{suffix}"), 302);
            let target = format!("{path}/{tag}/assets/links{suffix}");
            assert_eq!(
                header_value(&headers, "location").unwrap(),
                format!("{}{target}", api.base)
            );
            api.get(&target)
        };
        outsider.expect("GET", &latest, None, 404);
        assert_eq!(check("v2", "")[0], link);
        assert_eq!(check("v2", "?per_page=7")[0], link);
        assert_eq!(check("v2", &format!("/{}", link["id"])), link);
        api.expect("DELETE", &format!("{path}/v2"), None, 200);
        assert_eq!(check("v1", ""), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleting_a_release_returns_no_deleted_links_and_retains_the_tag() {
    fixture(|api, _, _, project| {
        for tag in ["v2", "v1"] {
            publish(api, project, tag);
            let path = format!("{project}/releases/{tag}");
            let link = guide(api, &path);
            if tag == "v1" {
                api.expect(
                    "DELETE",
                    &format!("{path}/assets/links/{}", link["id"]),
                    None,
                    200,
                );
            }
            let removed: Value =
                serde_json::from_str(&api.expect("DELETE", &path, None, 200)).unwrap();
            assert_eq!(removed["tag_name"], tag);
            assert_eq!(removed["assets"]["links"], json!([]));
            assert_eq!(
                api.get(&format!("{project}/repository/tags/{tag}"))["name"],
                tag
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn release_links_expose_the_direct_url_without_the_input_path() {
    fixture(|api, _, group, project| {
        publish(api, project, "v1");
        let path = format!("{project}/releases/v1");
        let links = format!("{path}/assets/links");
        let mut expected = guide(api, &path);
        let id = expected["id"].clone();
        assert_eq!(
            expected,
            json!({"name":"Guide","id":id,"link_type":"other","url":"https://example.invalid/guide","direct_asset_url":format!("{}/almanac/leaf/-/releases/v1/downloads/docs/guide.txt",api.base)})
        );
        let item = format!("{links}/{id}");
        expected["name"] = json!("Copy");
        assert_eq!(api.put(&item, json!({"name":"Copy"})), expected);
        assert_eq!(api.get(&item), expected);
        assert_eq!(api.get(&links), json!([expected]));
        for release in [
            api.put(&path, json!({"name":"Updated"})),
            api.get(&path),
            api.get(&format!("{project}/releases"))[0].clone(),
            api.get(&format!("{group}/releases"))[0].clone(),
        ] {
            assert_eq!(release["assets"]["links"], json!([expected]));
        }
        let removed: Value = serde_json::from_str(&api.expect("DELETE", &item, None, 200)).unwrap();
        assert_eq!(removed, expected);
    });
}

fn label(api: Api<'_>, scope: &str, name: &str) -> Value {
    api.post(
        &format!("{scope}/labels"),
        json!({"name":name,"color":"#113366","description":"Example"}),
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn label_subscriptions_persist_per_viewer_and_return_not_modified_on_retry() {
    fixture(|api, outsider, group, project| {
        for (scope, name) in [(project, "projectWatch"), (group, "groupWatch")] {
            let item = label(api, scope, name);
            let path = format!("{scope}/labels/{}", item["id"]);
            outsider.expect("POST", &format!("{path}/subscribe"), Some(json!({})), 404);
            for (action, want) in [("subscribe", true), ("unsubscribe", false)] {
                let url = format!("{path}/{action}");
                assert_eq!(api.post(&url, json!({}))["subscribed"], want);
                assert_eq!(api.get(&path)["subscribed"], want);
                assert_eq!(
                    api.get(&format!("{scope}/labels?search={name}"))[0]["subscribed"],
                    want
                );
                assert!(api.expect("POST", &url, Some(json!({})), 304).is_empty());
            }
        }
        api.post(
            &format!("{group}/members"),
            json!({"username":"outsider","access_level":20}),
        );
        api.post(&format!("{group}/labels/groupWatch/subscribe"), json!({}));
        assert_eq!(
            api.get(&format!("{project}/labels/groupWatch"))["subscribed"],
            true
        );
        assert_eq!(
            outsider.get(&format!("{project}/labels/groupWatch"))["subscribed"],
            false
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn promote_project_labels_by_id_and_by_collection_name() {
    fixture(|api, outsider, group, project| {
        api.post(
            &format!("{project}/members"),
            json!({"username":"outsider","access_level":40}),
        );
        for (name, legacy) in [("Movecurrent", false), ("Movelegacy", true)] {
            let item = label(api, project, name);
            let visible = |scope: &str| {
                api.get(&format!(
                    "{scope}/labels?include_ancestor_groups=false&search={name}"
                ))
            };
            let (path, input) = if legacy {
                (format!("{project}/labels/promote"), json!({"name":name}))
            } else {
                (
                    format!("{project}/labels/{}/promote", item["id"]),
                    json!({}),
                )
            };
            outsider.expect("PUT", &path, Some(input.clone()), 403);
            assert_eq!(visible(project)[0]["name"], name);
            assert_eq!(visible(group), json!([]));
            let promoted = api.put(&path, input.clone());
            assert_eq!(promoted["name"], name);
            assert_eq!(visible(project), json!([]));
            assert_eq!(visible(group), json!([promoted]));
            api.expect("PUT", &path, Some(input), 404);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn label_collections_update_and_delete_by_name() {
    fixture(|api, outsider, group, project| {
        for scope in [group, project] {
            let item = label(api, scope, "Old");
            let collection = format!("{scope}/labels");
            let path = format!("{collection}/{}", item["id"]);
            let update = json!({"name":"Old","new_name":"Renamed","color":"#336699"});
            let edited = api.put(&collection, update);
            assert_eq!(edited["name"], "Renamed");
            assert_eq!(edited["color"], "#336699");
            assert_eq!(api.get(&path), edited);
            let name = Some(json!({"name":"Renamed"}));
            outsider.expect("DELETE", &collection, name.clone(), 404);
            assert_eq!(api.get(&path), edited);
            api.expect("DELETE", &collection, name.clone(), 204);
            api.expect("GET", &path, None, 404);
            api.expect("DELETE", &collection, name, 404);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_issues_require_a_filter_beyond_pagination() {
    fixture(|api, _, _, project| {
        api.post(&format!("{project}/issues"), json!({"title":"Active"}));

        for query in [
            r#"{ rows: issues(first: 1, authorUsername: "owner") { count } }"#,
            r#"{ rows: issues(first: 1, confidential: false) { count } }"#,
            r#"{ rows: issues(state: opened, first: 1) { count } }"#,
        ] {
            let response = graphql(api, query, json!({}));
            assert!(response.get("errors").is_none(), "{response}");
            assert_eq!(response["data"]["rows"]["count"], 1);
        }

        for query in [
            r#"{ currentUser { username } rows: issues(first: 1) { count } }"#,
            r#"{ currentUser { username } rows: issues(includeArchived: true) { count } }"#,
            r#"{ currentUser { username } rows: issues { count } }"#,
            r#"{ currentUser { username } rows: issues(sort: CREATED_DESC, first: 1) { count } }"#,
            r#"{ currentUser { username } rows: issues(authorUsername: "  ") { count } }"#,
            r#"{ currentUser { username } rows: issues(assigneeUsernames: []) { count } }"#,
            r#"query Missing($author: String) {
                currentUser { username } rows: issues(authorUsername: $author) { count }
            }"#,
        ] {
            let response = graphql(api, query, json!({}));
            let errors = response["errors"].as_array().expect("filter error");
            assert_eq!(errors.len(), 1);
            assert_eq!(
                errors[0]["message"],
                "You must provide at least one filter argument for this query"
            );
            assert_eq!(errors[0]["path"], json!(["rows"]));
            assert_eq!(
                response["data"],
                json!({"currentUser":{"username":"owner"},"rows":null})
            );
        }
    });
}

fn graphql(api: Api<'_>, query: &str, variables: Value) -> Value {
    let payload = json!({"query":query,"variables":variables});
    let (status, body) = super::request(
        api.base,
        "/api/graphql",
        &["--header", &api.user.bearer, "--json", &payload.to_string()],
    );
    assert_eq!(status, 200, "{body}");
    serde_json::from_str(&body).unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_issues_include_archived_projects_only_when_requested() {
    fixture(|api, outsider, group, project| {
        let active = api.post(
            "/api/v4/projects",
            json!({"name":"active","visibility":"private","initialize_with_readme":true,"default_branch":"main"}),
        );
        let active = format!("/api/v4/projects/{}", active["id"]);
        for (path, title) in [(active.as_str(), "Active"), (project, "Archived")] {
            api.post(&format!("{path}/issues"), json!({"title":title}));
        }

        let query = r#"query Archived($include: Boolean) {
            implicit: issues(authorUsername: "owner", first: 1) {
                count nodes { title } pageInfo { hasNextPage }
            }
            selected: issues(authorUsername: "owner", includeArchived: $include) {
                count nodes { title }
            }
        }"#;
        let read = |viewer, value| {
            let response = graphql(viewer, query, json!({"include": value}));
            assert!(response.get("errors").is_none(), "{response}");
            response["data"].clone()
        };
        for (target, status) in [(project, 201), (group, 200)] {
            api.expect("POST", &format!("{target}/archive"), None, status);
            for flag in [Some(false), None, Some(true)] {
                let data = read(api, json!(flag));
                assert_eq!(
                    data["implicit"],
                    json!({"count":1,"nodes":[{"title":"Active"}],"pageInfo":{"hasNextPage":false}})
                );
                let selected = &data["selected"];
                if flag == Some(true) {
                    let nodes = selected["nodes"].as_array().unwrap();
                    assert_eq!(selected["count"], 2);
                    assert_eq!(nodes.len(), 2);
                    assert!(nodes.contains(&json!({"title":"Active"})));
                    assert!(nodes.contains(&json!({"title":"Archived"})));
                } else {
                    assert_eq!(selected, &json!({"count":1,"nodes":[{"title":"Active"}]}));
                }
            }
            assert_eq!(
                read(outsider, json!(true))["selected"],
                json!({"count":0,"nodes":[]})
            );
            api.expect("POST", &format!("{target}/unarchive"), None, status);
            assert_eq!(read(api, json!(false))["selected"]["count"], 2);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn work_item_updates_assign_and_clear_project_and_group_milestones() {
    fixture(|api, outsider, group, project| {
        let query = "mutation($input: WorkItemUpdateInput!) { workItemUpdate(input:$input) { errors workItem { features { milestone { milestone { id title } } } } } }";
        for (scope, title) in [(project, "Project"), (group, "Group")] {
            let milestone = api.post(&format!("{scope}/milestones"), json!({"title":title}));
            let issue = api.post(&format!("{project}/issues"), json!({"title":"Editing"}));
            let path = format!("{project}/issues/{}", issue["iid"]);
            let gid = format!("gid://gitlab/Milestone/{}", milestone["id"]);
            let mut vars = json!({"input":{"id":format!("gid://gitlab/WorkItem/{}",issue["id"]),"milestoneWidget":{"milestoneId":gid}}});
            let denied = graphql(outsider, query, vars.clone());
            assert!(denied.get("errors").is_some());
            assert!(api.get(&path)["milestone"].is_null());
            for _ in 0..2 {
                let reply = graphql(api, query, vars.clone());
                let result = &reply["data"]["workItemUpdate"];
                assert_eq!(result["errors"], json!([]), "{reply}");
                assert_eq!(
                    result["workItem"]["features"]["milestone"]["milestone"],
                    json!({"id":gid,"title":title})
                );
                assert_eq!(api.get(&path)["milestone"]["id"], milestone["id"]);
            }
            vars["input"]["milestoneWidget"]["milestoneId"] = Value::Null;
            assert_eq!(
                graphql(api, query, vars)["data"]["workItemUpdate"]["errors"],
                json!([])
            );
            assert!(api.get(&path)["milestone"].is_null());
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_merge_requests_include_archived_projects_only_when_requested() {
    fixture(|api, outsider, group, project| {
        let active = api.post(
            "/api/v4/projects",
            json!({"name":"active","visibility":"private","initialize_with_readme":true,"default_branch":"main"}),
        );
        let active = format!("/api/v4/projects/{}", active["id"]);
        for (path, title) in [(active.as_str(), "Active"), (project, "Archived")] {
            api.post(
                &format!("{path}/repository/commits"),
                json!({"branch":"feature","start_branch":"main","commit_message":"Add feature",
                       "actions":[{"action":"create","file_path":"topic.txt","content":title}]}),
            );
            api.post(
                &format!("{path}/merge_requests"),
                json!({"title":title,"source_branch":"feature","target_branch":"main"}),
            );
        }

        let query = r#"query Archived($include: Boolean) {
            implicit: mergeRequests(authorUsername: "owner", first: 1) {
                count nodes { title } pageInfo { hasNextPage }
            }
            selected: mergeRequests(authorUsername: "owner", includeArchived: $include) {
                count nodes { title }
            }
        }"#;
        let read = |viewer, value| {
            let response = graphql(viewer, query, json!({"include": value}));
            assert!(response.get("errors").is_none(), "{response}");
            response["data"].clone()
        };
        for (target, status) in [(project, 201), (group, 200)] {
            api.expect("POST", &format!("{target}/archive"), None, status);
            for flag in [Some(false), None, Some(true)] {
                let data = read(api, json!(flag));
                assert_eq!(
                    data["implicit"],
                    json!({"count":1,"nodes":[{"title":"Active"}],"pageInfo":{"hasNextPage":false}})
                );
                let selected = &data["selected"];
                if flag == Some(true) {
                    let nodes = selected["nodes"].as_array().unwrap();
                    assert_eq!(selected["count"], 2);
                    assert_eq!(nodes.len(), 2);
                    assert!(nodes.contains(&json!({"title":"Active"})));
                    assert!(nodes.contains(&json!({"title":"Archived"})));
                } else {
                    assert_eq!(selected, &json!({"count":1,"nodes":[{"title":"Active"}]}));
                }
            }
            assert_eq!(
                read(outsider, json!(true))["selected"],
                json!({"count":0,"nodes":[]})
            );
            api.expect("POST", &format!("{target}/unarchive"), None, status);
            assert_eq!(read(api, json!(false))["selected"]["count"], 2);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_request_iids_filter_before_pagination() {
    fixture(|api, outsider, group, project| {
        let list = format!("{project}/merge_requests");
        let create = |branch: &str| {
            api.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch, "start_branch":"main", "commit_message":branch,
                    "actions":[{"action":"create","file_path":"topic.txt","content":branch}]
                }),
            );
            api.post(
                &list,
                json!({"title":branch,"source_branch":branch,"target_branch":"main"}),
            )
        };
        let first = create("first");
        create("middle");
        let last = create("last");
        let (a, b) = (&first["iid"], &last["iid"]);
        api.put(&format!("{list}/{b}"), json!({"state_event":"close"}));

        let path = format!("{list}?iids%5B%5D={a}&iids%5B%5D={b}&per_page=1&view=simple");
        outsider.expect("GET", &path, None, 404);
        let (headers, body) = read(api, &path, 200);
        assert_eq!(header_value(&headers, "x-total"), Some("2"));
        assert_eq!(header_value(&headers, "x-total-pages"), Some("2"));
        assert_eq!(header_value(&headers, "x-next-page"), Some("2"));
        let page: Vec<Value> = serde_json::from_str(&body).unwrap();
        assert_eq!(page.len(), 1);
        assert_eq!(page[0]["id"], last["id"]);
        assert_eq!(page[0]["state"], "closed");
        assert!(page[0].get("author").is_none());

        let next = header_value(&headers, "link")
            .unwrap()
            .split(", ")
            .find_map(|s| s.strip_suffix(">; rel=\"next\""))
            .unwrap()
            .strip_prefix('<')
            .unwrap()
            .strip_prefix(api.base)
            .unwrap();
        let (headers, body) = read(api, next, 200);
        assert_eq!(header_value(&headers, "x-total"), Some("2"));
        assert_eq!(header_value(&headers, "x-prev-page"), Some("1"));
        let page: Vec<Value> = serde_json::from_str(&body).unwrap();
        assert_eq!(page.len(), 1);
        assert_eq!(page[0]["id"], first["id"]);
        assert_eq!(page[0]["state"], "opened");

        let opened = api.get(&format!("{list}?iids={a},{b},{a}&state=opened"));
        assert_eq!(opened.as_array().unwrap().len(), 1);
        assert_eq!(opened[0]["id"], first["id"]);
        assert_eq!(api.get(&format!("{list}?iids%5B%5D=99999")), json!([]));
        assert_eq!(api.get(&list).as_array().unwrap().len(), 3);
        for scope in [group, "/api/v4"] {
            let other = format!("{scope}/merge_requests?scope=all&iids%5B%5D={a}");
            assert_eq!(api.get(&other).as_array().unwrap().len(), 3);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_sidebar_edits_use_project_scoped_choices_and_require_write_access() {
    fixture(|owner, peer, _, project| {
        owner.post(
            &format!("{project}/members"),
            json!({"username":"outsider","access_level":20}),
        );
        owner.post(
            &format!("{project}/repository/commits"),
            json!({"branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide.md","content":"Test"}]}),
        );
        let mr = owner.post(
            &format!("{project}/merge_requests"),
            json!({"title":"Guide","source_branch":"topic","target_branch":"main"}),
        );
        let path = format!("{project}/merge_requests/{}", mr["iid"]);
        let milestone = owner.post(&format!("{project}/milestones"), json!({"title":"Launch"}));
        let label = owner.post(
            &format!("{project}/labels"),
            json!({"name":"Guide","color":"#fefefe"}),
        );
        let change = |actor: Api<'_>, field: &str, mut input: Value| {
            input["projectPath"] = json!("almanac/leaf");
            input["iid"] = json!(mr["iid"].to_string());
            let query = format!(
                "mutation($input: MergeRequestSet{field}Input!) {{
                change: mergeRequestSet{field}(input: $input) {{
                    errors mergeRequest {{ iid assignees {{ nodes {{ username }} }}
                        milestone {{ title }} labels {{ nodes {{ title }} }} }}
                }}
            }}"
            );
            graphql(actor, &query, json!({"input":input}))
        };
        let labels = json!({"labelIds":[format!("gid://gitlab/ProjectLabel/{}", label["id"])],
                            "operationMode":"REPLACE"});
        let milestone = json!({"milestoneId":format!("gid://gitlab/Milestone/{}",milestone["id"])});
        let assignees = json!({"assigneeUsernames":["owner"]});
        for (field, values) in [
            ("Assignees", &assignees),
            ("Labels", &labels),
            ("Milestone", &milestone),
        ] {
            let denied = change(peer, field, values.clone());
            assert!(
                denied["data"]["change"]["mergeRequest"].is_null(),
                "{denied}"
            );
            let updated = change(owner, field, values.clone());
            assert_eq!(updated["data"]["change"]["errors"], json!([]), "{updated}");
            assert_eq!(
                updated["data"]["change"]["mergeRequest"]["iid"],
                mr["iid"].to_string()
            );
        }
        let other = peer.post("/api/v4/projects", json!({"name":"other"}));
        let private = peer.post(
            &format!("/api/v4/projects/{}/labels", other["id"]),
            json!({"name":"Other","color":"#abcdef"}),
        );
        let denied = change(
            owner,
            "Labels",
            json!({"labelIds":[format!("gid://gitlab/ProjectLabel/{}", private["id"])]}),
        );
        assert!(
            denied["data"]["change"]["mergeRequest"].is_null(),
            "{denied}"
        );
        let saved = owner.get(&path);
        assert_eq!(saved["assignees"][0]["username"], "owner");
        assert_eq!(saved["milestone"]["title"], "Launch");
        assert_eq!(saved["labels"], json!(["Guide"]));
        let mut remove = labels;
        remove["operationMode"] = json!("REMOVE");
        change(owner, "Labels", remove);
        change(owner, "Milestone", json!({"milestoneId":null}));
        change(owner, "Assignees", json!({"assigneeUsernames":[]}));
        let cleared = owner.get(&path);
        assert_eq!(cleared["labels"], json!([]));
        assert!(cleared["milestone"].is_null());
        assert_eq!(cleared["assignees"], json!([]));
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_sidebar_preserves_same_named_label_ids() {
    fixture(|owner, peer, group, project| {
        let group_label = label(owner, group, "triage");
        let project_label = label(owner, project, "triage");
        let inherited = format!("gid://gitlab/GroupLabel/{}", group_label["id"]);
        let local = format!("gid://gitlab/ProjectLabel/{}", project_label["id"]);
        owner.post(
            &format!("{project}/repository/commits"),
            json!({"branch":"topic","start_branch":"main","commit_message":"Add guide",
                "actions":[{"action":"create","file_path":"guide.md","content":"Test"}]}),
        );
        let mr = owner.post(
            &format!("{project}/merge_requests"),
            json!({"title":"Guide","source_branch":"topic","target_branch":"main"}),
        );
        let change = |actor, mode: &str, ids: &[&str]| {
            graphql(actor, "mutation($input: MergeRequestSetLabelsInput!) {
                mergeRequestSetLabels(input:$input) { errors mergeRequest { labels { nodes { id } } } }
            }", json!({"input":{"projectPath":"almanac/leaf","iid":mr["iid"].to_string(),
                "labelIds":ids,"operationMode":mode}}))
        };
        let check = |mode: &str, ids: &[&str], expected: &[&str]| {
            let reply = change(owner, mode, ids);
            let result = &reply["data"]["mergeRequestSetLabels"];
            assert_eq!(result["errors"], json!([]), "{reply}");
            let nodes = &result["mergeRequest"]["labels"]["nodes"];
            assert_eq!(
                nodes.as_array().map(Vec::len),
                Some(expected.len()),
                "{reply}"
            );
            for id in expected {
                assert!(
                    nodes
                        .as_array()
                        .is_some_and(|rows| rows.iter().any(|row| row["id"] == *id)),
                    "{reply}"
                );
            }
        };
        check("APPEND", &[&inherited], &[&inherited]);
        check("APPEND", &[&inherited], &[&inherited]);
        check("APPEND", &[&local], &[&inherited, &local]);
        assert!(change(peer, "REMOVE", &[&local])["errors"].is_array());
        check("REMOVE", &[&inherited], &[&local]);
        check("REMOVE", &[&inherited], &[&local]);
        check("REPLACE", &[&inherited], &[&inherited]);
        check("REPLACE", &[], &[]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_merge_requests_exclude_reviewer_by_integer_id() {
    fixture(|api, peer, _, project| {
        let list = format!("{project}/merge_requests");
        let filtered = format!("{list}?not%5Breviewer_id%5D");
        let owner = api.get("/api/v4/user")["id"].clone();
        let reviewer = peer.get("/api/v4/user")["id"].clone();
        peer.expect("GET", &format!("{filtered}={owner}"), None, 404);
        api.post(
            &format!("{project}/members"),
            json!({"username":"outsider","access_level":20}),
        );
        let create = |branch: &str| {
            api.post(
                &format!("{project}/repository/commits"),
                json!({
                    "branch":branch, "start_branch":"main", "commit_message":branch,
                    "actions":[{"action":"create","file_path":"topic.txt","content":branch}]
                }),
            );
            api.post(
                &list,
                json!({"title":branch,"source_branch":branch,"target_branch":"main"}),
            )
        };
        let unassigned = create("unassigned");
        let assigned = create("assigned");
        api.put(
            &format!("{list}/{}", assigned["iid"]),
            json!({"reviewer_ids":[reviewer]}),
        );
        let current = api.get(&format!("{list}?reviewer_id=Any"));
        assert_eq!(current.as_array().unwrap().len(), 1);
        assert_eq!(current[0]["id"], assigned["id"]);
        assert_eq!(current[0]["reviewers"][0]["id"], reviewer);

        for invalid in ["Any", "None"] {
            let body = api.expect("GET", &format!("{filtered}={invalid}"), None, 400);
            assert_eq!(
                serde_json::from_str::<Value>(&body).unwrap(),
                json!({"error":"not[reviewer_id] is invalid"})
            );
        }
        let other = api.get(&format!("{filtered}={owner}"));
        assert_eq!(other.as_array().unwrap().len(), 2);
        let (headers, body) = read(api, &format!("{filtered}={reviewer}&per_page=1"), 200);
        assert_eq!(header_value(&headers, "x-total"), Some("1"));
        let page: Vec<Value> = serde_json::from_str(&body).unwrap();
        assert_eq!(page.len(), 1);
        assert_eq!(page[0]["id"], unassigned["id"]);
        assert_eq!(page[0]["reviewers"], json!([]));
        assert_eq!(api.get(&format!("{filtered}=99999999")), json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merge_request_simple_view_is_scoped_to_the_three_collections() {
    fixture(|api, outsider, group, project| {
        let commit = api.post(
            &format!("{project}/repository/commits"),
            json!({
                "branch":"topic","start_branch":"main","commit_message":"Cover",
                "actions":[{"action":"create","file_path":"cover.txt","content":"Cover"}]
            }),
        );
        let list = format!("{project}/merge_requests");
        let mr = api.post(
            &list,
            json!({"title":"Cover","source_branch":"topic","target_branch":"main"}),
        );
        for order in [
            "created_at",
            "label_priority",
            "milestone_due",
            "popularity",
            "priority",
            "title",
            "updated_at",
            "merged_at",
        ] {
            assert_eq!(
                api.get(&format!("{list}?order_by={order}"))[0]["id"],
                mr["id"]
            );
        }
        let simple = api.get(&format!("{list}?view=simple"));
        assert_eq!(simple[0]["id"], mr["id"]);
        assert_eq!(simple[0].as_object().unwrap().len(), 9);
        assert!(simple[0].get("should_remove_source_branch").is_none());
        assert_eq!(mr.get("should_remove_source_branch"), Some(&Value::Null));
        for scope in [project, group, "/api/v4"] {
            let path = format!("{scope}/merge_requests");
            assert_eq!(api.get(&format!("{path}?view=simple")), simple);
            let full = api.get(&path);
            assert_eq!(full[0]["id"], mr["id"]);
            assert!(full[0].get("author").is_some());
            assert_eq!(
                full[0].get("should_remove_source_branch"),
                Some(&Value::Null),
                "full collection {scope}"
            );
            let invalid = format!("{path}?order_by=closed_at");
            let error = api.expect("GET", &invalid, None, 400);
            assert_eq!(
                serde_json::from_str::<Value>(&error).unwrap(),
                json!({"error":"order_by does not have a valid value"})
            );
            for view in ["full", "Simple", ""] {
                let url = format!("{path}?view={view}");
                let error = api.expect("GET", &url, None, 400);
                assert_eq!(
                    serde_json::from_str::<Value>(&error).unwrap(),
                    json!({"error":"view does not have a valid value"})
                );
            }
        }
        let all = "/api/v4/merge_requests?scope=all&view=simple";
        assert_eq!(api.get(all), simple);
        assert_eq!(outsider.get(all), json!([]));
        let grouped = format!("{group}/merge_requests?view=simple");
        outsider.expect("GET", &grouped, None, 404);

        let check_relation = |path: &str| {
            let full = api.get(path);
            assert_eq!(full[0]["id"], mr["id"]);
            assert!(full[0].get("author").is_some());
            assert_eq!(api.get(&format!("{path}?order_by=closed_at")), full);
            for view in ["simple", "full"] {
                assert_eq!(api.get(&format!("{path}?view={view}")), full);
            }
        };
        let sha = commit["id"].as_str().unwrap();
        check_relation(&format!(
            "{project}/repository/commits/{sha}/merge_requests"
        ));
        for (scope, title) in [(group, "Group"), (project, "Project")] {
            let milestones = format!("{scope}/milestones");
            let id = api.post(&milestones, json!({"title":title}))["id"].clone();
            api.put(&format!("{list}/{}", mr["iid"]), json!({"milestone_id":id}));
            check_relation(&format!("{milestones}/{id}/merge_requests"));
            let filtered = api.get(&format!("{list}?milestone={title}&view=simple"));
            assert_eq!(filtered[0]["id"], mr["id"]);
            assert_eq!(filtered[0].as_object().unwrap().len(), 9);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_milestones_list_visible_issues_and_merge_requests() {
    fixture(|api, outsider, group, project| {
        let milestone = api.post(&format!("{group}/milestones"), json!({"title":"Group"}));
        let base = format!("{group}/milestones/{}", milestone["id"]);
        for suffix in ["issues", "merge_requests"] {
            let path = format!("{base}/{suffix}");
            outsider.expect("GET", &path, None, 404);
            assert_eq!(api.get(&path), json!([]));
        }
        api.post(&format!("{project}/repository/commits"),json!({"branch":"topic","start_branch":"main","commit_message":"Cover","actions":[{"action":"create","file_path":"cover.txt","content":"Cover"}]}));
        for (suffix, fields) in [
            ("issues", json!({"title":"Paper"})),
            (
                "merge_requests",
                json!({"title":"Cover","source_branch":"topic","target_branch":"main"}),
            ),
        ] {
            let item = api.post(&format!("{project}/{suffix}"), fields);
            let path = format!("{project}/{suffix}/{}", item["iid"]);
            api.put(&path, json!({"milestone_id":milestone["id"]}));
            let detail = api.get(&path);
            assert_eq!(detail["milestone"]["id"], milestone["id"]);
            for _ in 0..2 {
                let rows = api.get(&format!("{base}/{suffix}"));
                assert_eq!(rows.as_array().unwrap().len(), 1);
                for key in ["project_id", "title", "state"] {
                    assert_eq!(rows[0][key], detail[key]);
                }
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn promote_project_milestones_with_their_dates_and_assignments() {
    fixture(|api, outsider, group, project| {
        let path = format!("{project}/milestones");
        let target = format!("{group}/milestones");
        let milestone=api.post(&path,json!({"title":"Shared","description":"Notes","start_date":"2027-04-01","due_date":"2027-04-07"}));
        let issue = api.post(
            &format!("{project}/issues"),
            json!({"title":"Paper","milestone_id":milestone["id"]}),
        );
        api.post(
            &format!("{project}/releases"),
            json!({"tag_name":"v1","ref":"main","milestones":["Shared"]}),
        );
        let promote = format!("{path}/{}/promote", milestone["id"]);
        outsider.expect("POST", &promote, Some(json!({})), 404);
        assert_eq!(api.get(&path)[0]["title"], "Shared");
        assert_eq!(api.get(&target), json!([]));
        api.expect("POST", &promote, Some(json!({})), 200);
        api.expect("POST", &promote, Some(json!({})), 404);
        for _ in 0..2 {
            assert_eq!(api.get(&path), json!([]));
            let promoted = &api.get(&target)[0];
            for key in ["title", "description", "start_date", "due_date"] {
                assert_eq!(promoted[key], milestone[key]);
            }
            assert_eq!(
                api.get(&format!("{project}/issues/{}", issue["iid"]))["milestone"]["id"],
                promoted["id"]
            );
            assert_eq!(
                api.get(&format!("{project}/releases/v1"))["milestones"][0]["id"],
                promoted["id"]
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_labels_distinguish_omitted_and_empty_descriptions() {
    fixture(|api, outsider, _, project| {
        let labels = format!("{project}/labels");
        for (name, description) in [
            ("Omitted", None),
            ("Empty", Some("")),
            ("Written", Some("Example")),
        ] {
            let mut input = json!({"name":name,"color":"#336699"});
            if let Some(text) = description {
                input["description"] = json!(text);
            }
            let created = api.post(&labels, input);
            let path = format!("{labels}/{}", created["id"]);
            outsider.expect("PUT", &path, Some(json!({"description":"Denied"})), 404);
            for item in [
                created,
                api.get(&format!("{labels}/{name}")),
                api.get(&format!("{labels}?search={name}"))[0].clone(),
                api.put(&path, json!({"color":"#234567"})),
                api.get(&path),
            ] {
                assert_eq!(item.get("description"), Some(&json!(description)), "{name}");
                assert_eq!(item["description_html"], description.unwrap_or_default());
            }
            let updated = api.put(&path, json!({"description":"**Notes**"}));
            assert_eq!(updated["description"], "**Notes**");
            assert_eq!(updated["description_html"], "<strong>Notes</strong>");
            let cleared = api.put(&labels, json!({"name":name,"description":""}));
            assert_eq!(cleared["description"], "");
            assert_eq!(api.get(&path)["description"], "");
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_label_description_can_be_cleared_to_null() {
    fixture(|api, outsider, _, project| {
        let labels = format!("{project}/labels");
        let created = api.post(
            &labels,
            json!({"name":"Ink","color":"#336699","description":"Example"}),
        );
        let path = format!("{labels}/{}", created["id"]);
        let clear = json!({"description":null});
        outsider.expect("PUT", &path, Some(clear.clone()), 404);
        assert_eq!(api.get(&path)["description"], "Example");
        for item in [
            api.put(&path, clear.clone()),
            api.get(&path),
            api.put(&path, json!({"color":"#234567"})),
            api.put(&path, clear),
        ] {
            assert_eq!(item.get("description"), Some(&serde_json::Value::Null));
            assert_eq!(item["description_html"], "");
        }
        api.put(&path, json!({"description":""}));
        assert_eq!(api.get(&path)["description"], "");
        api.put(&labels, json!({"name":"Ink","description":null}));
        assert_eq!(
            api.get(&path).get("description"),
            Some(&serde_json::Value::Null)
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_label_responses_render_the_description_and_subscription() {
    fixture(|api, _, _, project| {
        let created = label(api, project, "Ink");
        let path = format!("{project}/labels/{}", created["id"]);
        for item in [
            created,
            api.get(&format!("{project}/labels?search=Ink"))[0].clone(),
            api.get(&path),
            api.put(&path, json!({"color":"#234567"})),
            api.get(&path),
        ] {
            assert_eq!(item.as_object().unwrap().len(), 10);
            assert_eq!(item["description_html"], "Example");
            assert_eq!(item["subscribed"], false);
        }
        api.post(&format!("{path}/subscribe"), json!({}));
        let updated = api.put(
            &format!("{project}/labels"),
            json!({"name":"Ink","new_name":"InkEdit","description":"**Notes**"}),
        );
        assert_eq!(updated["description_html"], "<strong>Notes</strong>");
        assert_eq!(updated["subscribed"], true);
    });
}

fn board_with_lists(api: Api<'_>, project: &str) -> (String, Value, Value) {
    let board = api.post(&format!("{project}/boards"), json!({"name":"Design"}));
    let lists = format!("{project}/boards/{}/lists", board["id"]);
    let add = |name| api.post(&lists, json!({"label_id":label(api,project,name)["id"]}));
    let maple = add("Maple");
    let notebook = add("Notebook");
    (lists, maple, notebook)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn expand_board_list_at_the_same_position() {
    fixture(|api, _, _, project| {
        let (lists, maple, notebook) = board_with_lists(api, project);
        api.put(
            &format!("{lists}/{}", notebook["id"]),
            json!({"position":0}),
        );
        let board = lists.split('/').nth_back(1).unwrap();
        let id = format!("gid://gitlab/List/{}", maple["id"]);
        for flag in [true, false] {
            let response = graphql(
                api,
                "mutation($id: ListID!, $flag:Boolean) {updateBoardList(input:{listId:$id,position:0,collapsed:$flag}){errors list{title position collapsed}}}",
                json!({"id":id,"flag":flag}),
            );
            let expected = json!({"title":"Maple","position":0,"collapsed":flag});
            assert_eq!(
                response["data"]["updateBoardList"],
                json!({"errors":[],"list":expected}),
                "{response}"
            );
            let saved = graphql(
                api,
                r#"query($id:ListID!,$board:BoardID!){project(fullPath:"almanac/leaf"){board(id:$board){lists(id:$id){nodes{title position collapsed}}}}}"#,
                json!({"board":format!("gid://gitlab/Board/{board}"),"id":id}),
            );
            assert_eq!(
                saved["data"]["project"]["board"]["lists"]["nodes"],
                json!([expected]),
                "{saved}"
            );
            assert_eq!(api.get(&lists)[0]["id"], maple["id"]);
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn recreate_board_lists_with_generic_and_project_label_ids() {
    fixture(|api, _, _, project| {
        let (lists, maple, notebook) = board_with_lists(api, project);
        let board = lists.split('/').nth_back(1).unwrap();
        let mut list = maple["id"].clone();
        for model in ["Label", "ProjectLabel"] {
            let removed = graphql(
                api,
                "mutation($id:ListID!){destroyBoardList(input:{listId:$id}){errors}}",
                json!({"id":format!("gid://gitlab/List/{list}")}),
            );
            assert_eq!(removed["data"]["destroyBoardList"]["errors"], json!([]));
            let reply = graphql(
                api,
                "mutation($boardId:BoardID!,$labelId:LabelID){boardListCreate(input:{boardId:$boardId,labelId:$labelId,position:0}){errors list{title position}}}",
                json!({"boardId":format!("gid://gitlab/Board/{board}"),"labelId":format!("gid://gitlab/{model}/{}",maple["label"]["id"])}),
            );
            assert_eq!(
                reply["data"]["boardListCreate"],
                json!({"list":{"title":"Maple","position":0},"errors":[]}),
                "{reply}"
            );
            let saved = api.get(&lists);
            assert_eq!(saved[0]["label"]["name"], "Maple");
            assert_eq!(saved[1]["id"], notebook["id"]);
            list = saved[0]["id"].clone();
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn destroying_a_board_returns_null_and_keeps_its_sibling() {
    fixture(|api, outsider, _, project| {
        let path = format!("{project}/boards");
        let first = api.post(&path, json!({"name":"Design"}));
        let second = api.post(&path, json!({"name":"Revision"}));
        let mutation = "mutation($id:BoardID!){destroyBoard(input:{id:$id}){board{id}}}";
        let vars = json!({"id":format!("gid://gitlab/Board/{}",second["id"])});
        assert!(
            graphql(outsider, mutation, vars.clone())
                .get("errors")
                .is_some()
        );
        assert_eq!(api.get(&path).as_array().unwrap().len(), 2);
        assert_eq!(
            graphql(api, mutation, vars),
            json!({"data":{"destroyBoard":{"board":null}}})
        );
        let remaining = api.get(&path);
        assert_eq!(remaining.as_array().unwrap().len(), 1);
        assert_eq!(remaining[0]["id"], first["id"]);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deleted_board_and_list_reads_return_the_ce_json_error() {
    fixture(|api, _, _, project| {
        let (lists, _, notebook) = board_with_lists(api, project);
        for path in [
            format!("{lists}/{}", notebook["id"]),
            lists.strip_suffix("/lists").unwrap().to_owned(),
        ] {
            api.get(&path);
            api.expect("DELETE", &path, None, 204);
            let (headers, body) = read(api, &path, 404);
            assert!(
                header_value(&headers, "content-type")
                    .unwrap()
                    .starts_with("application/json")
            );
            assert_eq!(
                serde_json::from_str::<Value>(&body).unwrap(),
                json!({"message":"404 Not found"})
            );
        }
    });
}
