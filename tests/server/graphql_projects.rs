use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use serde_json::{Value, json};
use std::io::Write;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn organization_accepts_a_nullable_current_organization_id() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "orgowner");
    let (_app, base) = serve(db.forge(), root.path());
    let id = "gid://gitlab/Organizations::Organization/1";
    let query = json!({
        "query": "query CurrentOrganization($id: OrganizationsOrganizationID) {
            implicit: organization { __typename id }
            explicitNull: organization(id: null) { __typename id }
            supplied: organization(id: $id) { __typename id }
        }",
        "variables": {"id": id}
    });
    let signed_in = api(
        &base,
        "/api/graphql",
        &owner,
        "POST",
        Some(query.clone()),
        200,
    );
    assert!(signed_in.get("errors").is_none(), "{signed_in}");
    let expected = json!({"__typename": "Organization", "id": id});
    assert_eq!(
        signed_in["data"],
        json!({"implicit": expected, "explicitNull": expected, "supplied": expected})
    );

    let (status, body) = request(&base, "/api/graphql", &["--json", &query.to_string()]);
    assert_eq!(status, 200);
    let anonymous: Value = serde_json::from_str(&body).unwrap();
    assert!(anonymous.get("errors").is_none(), "{anonymous}");
    assert_eq!(
        anonymous["data"],
        json!({"implicit": null, "explicitNull": null, "supplied": null})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn namespace_path_returns_the_leaf_for_nested_groups_projects_and_users() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "pathowner");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |route: &str, body: Value| api(&base, route, &owner, "POST", Some(body), 201);
    let parent = create(
        "/api/v4/groups",
        json!({"name":"Parent Team","path":"path-parent","visibility":"private"}),
    );
    let child = create(
        "/api/v4/groups",
        json!({"name":"Nested Team","path":"path-child","parent_id":parent["id"],"visibility":"private"}),
    );
    create(
        "/api/v4/projects",
        json!({"name":"Sample App","path":"path-app","namespace_id":child["id"],"visibility":"private"}),
    );
    let response = api(
        &base,
        "/api/graphql",
        &owner,
        "POST",
        Some(json!({"query": r#"query NamespacePaths {
            parent: namespace(fullPath: "path-parent") { path fullPath }
            child: namespace(fullPath: "path-parent/path-child") { name path fullPath }
            project: namespace(fullPath: "path-parent/path-child/path-app") { name path fullPath }
            user: namespace(fullPath: "pathowner") { path fullPath }
        }"#})),
        200,
    );
    assert!(response.get("errors").is_none());
    assert_eq!(
        response["data"],
        json!({
            "parent": {"path":"path-parent","fullPath":"path-parent"},
            "child": {"name":"Nested Team","path":"path-child","fullPath":"path-parent/path-child"},
            "project": {"name":"Sample App","path":"path-app","fullPath":"path-parent/path-child/path-app"},
            "user": {"path":"pathowner","fullPath":"pathowner"}
        })
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn contributed_projects_exclude_personal_by_default_before_pagination() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"contrib","path":"contrib","visibility":"private"})),
        201,
    );
    // The personal project would take the first page if filtered after slicing.
    for name in ["mine", "first", "second"] {
        let mut body = json!({"name":name,"path":name,"visibility":"private"});
        if name != "mine" {
            body["namespace_id"] = group["id"].clone();
        }
        let project = api(&base, "/api/v4/projects", &owner, "POST", Some(body), 201);
        api(
            &base,
            &format!("/api/v4/projects/{}/issues", project["id"]),
            &owner,
            "POST",
            Some(json!({"title":"Contribution"})),
            201,
        );
    }

    let groups = ["contrib/first", "contrib/second"];
    let all = ["owner/mine", "contrib/first", "contrib/second"];
    for (argument, expected) in [
        ("", groups.as_slice()),
        ("includePersonal: false", groups.as_slice()),
        ("includePersonal: null", groups.as_slice()),
        ("includePersonal: true", all.as_slice()),
    ] {
        let query = format!(
            "query Contributions($after: String) {{ currentUser {{
                contributedProjects(sort: ID_ASC, first: 1, after: $after {argument}) {{
                    count nodes {{ fullPath }} pageInfo {{ endCursor hasNextPage }}
                }}
            }} }}"
        );
        let mut after = Value::Null;
        for (index, path) in expected.iter().enumerate() {
            let reply = api(
                &base,
                "/api/graphql",
                &owner,
                "POST",
                Some(json!({"query":query,"variables":{"after":after}})),
                200,
            );
            assert!(reply.get("errors").is_none(), "{reply}");
            let page = &reply["data"]["currentUser"]["contributedProjects"];
            assert_eq!(page["count"], expected.len(), "{argument}");
            assert_eq!(page["nodes"], json!([{"fullPath":path}]), "{argument}");
            assert_eq!(page["pageInfo"]["hasNextPage"], index + 1 < expected.len());
            after = page["pageInfo"]["endCursor"].clone();
            assert!(after.is_string());
        }
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn initial_commit_hint_tracks_default_branch_protection() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "initialowner");
    let peer = auth_for(&db, "initialpeer");
    let (_app, base) = serve(db.forge(), root.path());
    let user = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"Initial","path":"initial","visibility":"private"})),
        201,
    );
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    let path = format!("{}/{}", members, user["id"]);
    let check = |actor, allowed: bool| {
        let response = api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({
                "query":"query Initial($path: ID!) { group(fullPath: $path) { fullPath canPushInitialCommit } namespace(fullPath: $path) { fullPath canPushInitialCommit } }",
                "variables":{"path":"initial"}
            })),
            200,
        );
        assert!(response.get("errors").is_none());
        for key in ["group", "namespace"] {
            let item = &response["data"][key];
            assert_eq!(item["fullPath"], "initial");
            assert_eq!(item["canPushInitialCommit"], allowed);
        }
    };
    check(&owner, true);
    for (index, level) in [20, 30, 40, 30].into_iter().enumerate() {
        let granted = if index == 0 {
            api(
                &base,
                &members,
                &owner,
                "POST",
                Some(json!({"user_id":user["id"],"access_level":level})),
                201,
            )
        } else {
            api(
                &base,
                &path,
                &owner,
                "PUT",
                Some(json!({"access_level":level})),
                200,
            )
        };
        assert_eq!(granted["access_level"], level);
        let saved = api(&base, &path, &owner, "GET", None, 200);
        assert_eq!(saved["access_level"], level);
        check(&peer, level >= 40);
    }
    check(&owner, true);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn contributed_and_starred_projects_sort_by_path_in_both_directions() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let (_app, base) = serve(db.forge(), root.path());
    let post = |actor, path: &str, body: Value| api(&base, path, actor, "POST", Some(body), 201);
    let group = post(
        &owner,
        "/api/v4/groups",
        json!({"name":"Team", "path":"team", "visibility":"private"}),
    );
    let contribute = |actor, id| {
        post(actor, &format!("/api/v4/projects/{id}/star"), json!({}));
        post(
            actor,
            &format!("/api/v4/projects/{id}/issues"),
            json!({"title":"Project sort control"}),
        );
    };
    let mut ids = Vec::new();
    for (name, path) in [
        ("April", "path-b"),
        ("June", "path-c"),
        ("March", "path-a"),
        ("May", "path-b"),
    ] {
        let mut input =
            json!({"name":name, "path":path, "visibility":"private", "default_branch":"main"});
        if name == "May" {
            input["namespace_id"] = group["id"].clone();
        }
        let project = post(&owner, "/api/v4/projects", input);
        let id = project["id"].as_i64().unwrap();
        ids.push(id);
        contribute(&owner, id);
    }
    let query = "query Lists($sort: ProjectSort, $contributed: String, $starred: String) {
        currentUser {
            contributedProjects(sort: $sort, includePersonal: true, first: 2, after: $contributed) {
                nodes { fullPath } pageInfo { endCursor hasNextPage }
            }
            starredProjects(sort: $sort, first: 2, after: $starred) {
                nodes { fullPath } pageInfo { endCursor hasNextPage }
            }
        }
    }";
    let page = |actor, variables: Value| {
        let reply = api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["currentUser"].clone()
    };
    let fields = ["contributedProjects", "starredProjects"];
    // CE uses descending ID to break equal paths in either direction.
    // The two path-b projects straddle the page boundary.
    let [a, b, c, other_b] = [
        "owner/path-a",
        "owner/path-b",
        "owner/path-c",
        "team/path-b",
    ];
    for (sort, [one, two, three, four]) in [
        ("NAME_ASC", [b, c, a, other_b]),
        ("ID_DESC", [other_b, a, c, b]),
        ("PATH_ASC", [a, other_b, b, c]),
        ("PATH_DESC", [c, other_b, b, a]),
    ] {
        let first = page(&owner, json!({"sort":sort}));
        let next = page(
            &owner,
            json!({
                "sort":sort,
                "contributed":first[fields[0]]["pageInfo"]["endCursor"],
                "starred":first[fields[1]]["pageInfo"]["endCursor"]
            }),
        );
        for field in fields {
            for (result, left, right, more) in
                [(&first, one, two, true), (&next, three, four, false)]
            {
                assert_eq!(
                    result[field]["nodes"],
                    json!([{"fullPath":left},{"fullPath":right}]),
                    "{field} {sort}"
                );
                assert_eq!(result[field]["pageInfo"]["hasNextPage"], more);
            }
        }
    }

    // Existing stars and contributions must not grant access after removal.
    let peer_id = api(&base, "/api/v4/user", &peer, "GET", None, 200)["id"]
        .as_i64()
        .unwrap();
    let members = format!("/api/v4/projects/{}/members", ids[0]);
    post(
        &owner,
        &members,
        json!({"user_id":peer_id,"access_level":30}),
    );
    contribute(&peer, ids[0]);
    let visible = page(&peer, json!({"sort":"PATH_ASC"}));
    api(
        &base,
        &format!("{members}/{peer_id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    let revoked = page(&peer, json!({"sort":"PATH_DESC"}));
    for field in fields {
        assert_eq!(visible[field]["nodes"], json!([{"fullPath":b}]));
        assert_eq!(revoked[field]["nodes"], json!([]));
        assert_eq!(revoked[field]["pageInfo"]["endCursor"], Value::Null);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_cursors_counts_and_mutations_recheck_access() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let credential = |token: &str| {
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "PRIVATE-TOKEN: {}", token.trim()).unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument)
    };
    let account = |username| {
        let bytes = checked(postgres.forge().args(["create-user", username]));
        credential(std::str::from_utf8(&bytes).unwrap())
    };
    let (_owner_headers, owner) = account("owner");
    let (_peer_headers, peer) = account("visitor");
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: &str, path: &str, data: Option<Value>, expected| {
        let mut options = vec![];
        if !actor.is_empty() {
            options.extend(["-H", actor]);
        }
        let body = data.map(|body| body.to_string());
        if let Some(data) = &body {
            options.extend(["--json", data]);
        }
        let (status, reply) = request(&base, path, &options);
        assert_eq!(status, expected, "{path}: {reply}");
        serde_json::from_str::<Value>(&reply).unwrap()
    };
    let graph = |actor: &str, query: &str, variables| {
        let reply = api(
            actor,
            "/api/graphql",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"].clone()
    };
    for argument in ["", ", trending: true", ", trending: false"] {
        let query = format!(
            r#"{{ projects(first: 1, search: "zz-compat-no-results"{argument}) {{ nodes {{ fullPath }} }} }}"#
        );
        assert_eq!(
            graph("", &query, json!({})),
            json!({"projects":{"nodes":[]}})
        );
    }
    let metadata = api(&owner, "/api/v4/version", None, 200);
    assert_eq!(api(&peer, "/api/v4/metadata", None, 200), metadata);
    for path in ["/api/v4/version", "/api/v4/metadata"] {
        assert_eq!(
            api("", path, None, 401),
            json!({"message":"401 Unauthorized"})
        );
    }
    let meta_query = "{metadata{version revision enterprise plan kas {enabled version externalUrl externalK8sProxyUrl}}}";
    assert_eq!(graph(&peer, meta_query, json!({}))["metadata"], metadata);
    assert!(graph("", meta_query, json!({}))["metadata"].is_null());
    let peer_id = api(&peer, "/api/v4/user", None, 200)["id"].clone();
    let mut ids = Vec::new();
    for (name, level) in [("Gamma", 20), ("Alpha", 30), ("Beta", 40)] {
        let project = api(
            &owner,
            "/api/v4/projects",
            Some(json!({"name":name,"default_branch":"main",
            "path":format!("glrs26-141cd6dd-{}",name.to_lowercase()),"visibility":"private"})),
            201,
        );
        let id = project["id"].as_i64().unwrap();
        ids.push(id);
        api(
            &owner,
            &format!("/api/v4/projects/{id}/members"),
            Some(json!({"user_id":peer_id,"access_level":level})),
            201,
        );
    }
    let pages = r#"{project(fullPath:"owner/glrs26-141cd6dd-alpha"){
        pagesDeployments(first:1,active:true){count nodes{id} pageInfo{hasNextPage endCursor}}
    }}"#;
    assert_eq!(
        graph(&owner, pages, json!({}))["project"]["pagesDeployments"],
        json!({"count":0,"nodes":[],"pageInfo":{"hasNextPage":false,"endCursor":null}})
    );
    assert_eq!(graph("", pages, json!({})), json!({"project":null}));
    let query = r#"query($search:String, $sort:String, $first:Int, $after:String="", $before:String, $last:Int,
                       $minAccessLevel:AccessLevelEnum, $ids:[ID!]){
        projects(search:$search,sort:$sort,first:$first,after:$after,last:$last,before:$before,
                 membership:true,minAccessLevel:$minAccessLevel,ids:$ids,active:true,visibilityLevel:private){
            count limited:count(limit:1) pageInfo{hasPreviousPage hasNextPage startCursor endCursor}
            edges{cursor node{name}} nodes{name starCount openIssuesCount}
        }}"#;
    let page = |variables| graph(&peer, query, variables)["projects"].clone();
    let first = page(json!({"first":2,"search":"glrs26-141cd6dd"}));
    assert_eq!(first["count"], 3);
    assert_eq!(first["limited"], 2);
    assert_eq!(first["nodes"][0]["name"], "Gamma");
    assert_eq!(first["pageInfo"]["hasNextPage"], true);
    assert_eq!(
        first["pageInfo"]["startCursor"],
        first["edges"][0]["cursor"]
    );
    assert_eq!(
        first["pageInfo"]["startCursor"],
        URL_SAFE_NO_PAD.encode(format!(r#"{{"similarity":"0.8","id":"{}"}}"#, ids[0]))
    );
    let next =
        page(json!({"first":2,"search":"glrs26-141cd6dd","after":first["pageInfo"]["endCursor"]}));
    assert_eq!(next["count"], 3);
    assert_eq!(next["nodes"][0]["name"], "Alpha");
    assert_eq!(next["pageInfo"]["hasPreviousPage"], true);
    let back =
        page(json!({"last":2,"search":"glrs26-141cd6dd","before":next["pageInfo"]["startCursor"]}));
    assert_eq!(back["nodes"], first["nodes"]);
    let empty = page(json!({"first":0}));
    assert_eq!(empty["count"], 3);
    assert_eq!(empty["nodes"], json!([]));
    assert_eq!(empty["pageInfo"]["hasNextPage"], true);
    assert_eq!(page(json!({"ids":[]}))["count"], 0);
    for variables in [
        json!({"after":"invalid"}),
        json!({"ids":["42"]}),
        json!({"sort":"name_asc","after":first["pageInfo"]["endCursor"]}),
        json!({"first":1,"last":1}),
    ] {
        let invalid = api(
            &peer,
            "/api/graphql",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(invalid.get("errors").is_some(), "{invalid}");
        assert!(invalid["data"]["projects"].is_null());
    }
    assert_eq!(
        page(json!({"sort":"stars_asc"}))["nodes"][0]["name"],
        "Beta"
    );
    let filter = json!({"minAccessLevel":"DEVELOPER","sort":"name_asc"});
    let filtered = page(filter.clone());
    assert_eq!(filtered["count"], 2);
    assert_eq!(filtered["nodes"][0]["name"], "Alpha");
    let star = "mutation($input:StarProjectInput!){starProject(input:$input){count errors}}";
    let project = format!("gid://gitlab/Project/{}", ids[1]);
    let path = format!("/api/v4/projects/{}", ids[1]);
    let edit = |actor: &str, description: Value, expected| {
        let payload = json!({"description":description}).to_string();
        let (status, body) = request(
            &base,
            &path,
            &["-H", actor, "-X", "PUT", "--json", &payload],
        );
        assert_eq!(status, expected, "{body}");
        let reply = serde_json::from_str::<Value>(&body).unwrap();
        if status == 200 {
            assert_eq!(reply["description"], description);
            assert_eq!(api(&owner, &path, None, 200)["description"], description);
        }
        reply
    };
    edit(&owner, json!("Обновлённое описание"), 200);
    assert_eq!(
        edit(&peer, json!("denied"), 403)["message"],
        "403 Forbidden"
    );
    assert_eq!(
        api(&owner, &path, None, 200)["description"],
        "Обновлённое описание"
    );
    edit(&owner, json!(""), 200);
    edit(&owner, Value::Null, 200);
    assert_eq!(
        edit(&owner, json!("x".repeat(2001)), 400)["message"]["description"],
        json!(["is too long (maximum is 2000 characters)"])
    );
    assert!(api(&owner, &path, None, 200)["description"].is_null());
    api(
        &owner,
        &format!("/api/v4/projects/{}/repository/files/lib.rs", ids[1]),
        Some(
            json!({"branch":"main","content":"pub fn version() {}","commit_message":"Add Rust source"}),
        ),
        201,
    );
    let languages = r#"{projects(programmingLanguageName:"RuSt"){count nodes{name}}}"#;
    assert_eq!(
        graph(&peer, languages, json!({}))["projects"],
        json!({"count":1,"nodes":[{"name":"Alpha"}]})
    );
    let input = json!({"input":{"projectId":project,"starred":true}});
    assert_eq!(graph(&peer, star, input)["starProject"]["count"], "1");
    assert_eq!(page(filter.clone())["nodes"][0]["starCount"], 1);
    let (status, body) = request(
        &base,
        &format!("/api/v4/projects/{}/members/{peer_id}", ids[1]),
        &["-H", &owner, "-X", "DELETE"],
    );
    assert_eq!(status, 204, "{body}");
    let revoked = page(filter);
    assert_eq!(revoked["count"], 1);
    assert_eq!(revoked["nodes"][0]["name"], "Beta");
    assert_eq!(graph(&peer, languages, json!({}))["projects"]["count"], 0);
    assert_eq!(page(json!({"ids":[project]}))["count"], 0);
    assert_eq!(
        edit(&peer, json!("revoked"), 404)["message"],
        "404 Project Not Found"
    );
    assert!(api(&owner, &path, None, 200)["description"].is_null());
    let denied = api(
        &peer,
        "/api/graphql",
        Some(json!({"query":star,"variables":{"input":{"projectId":project,"starred":false}}})),
        200,
    );
    assert!(denied.get("errors").is_some());
    checked(postgres.forge().args(["grant-instance-admin", "owner"]));
    let owner_id = api(&owner, "/api/v4/user", None, 200)["id"].clone();
    let pat = api(
        &owner,
        &format!("/api/v4/users/{owner_id}/personal_access_tokens"),
        Some(json!({"name":"project-list-reader","scopes":["read_api"]})),
        201,
    );
    let (_reader_headers, reader) = credential(pat["token"].as_str().unwrap());
    assert_eq!(
        graph(&reader, query, json!({"ids":[project]}))["projects"]["nodes"][0]["starCount"],
        1
    );
    let mixed = json!([{"query":meta_query},{"query":star,"variables":{"input":{"projectId":project,"starred":true}}}]);
    let (status, body) = request(
        &base,
        "/api/graphql",
        &["-H", &reader, "--json", &mixed.to_string()],
    );
    assert_eq!(status, 403, "{body}");
    assert_eq!(
        graph(&owner, query, json!({"ids":[project]}))["projects"]["nodes"][0]["starCount"],
        1
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn projects_sort_is_private_to_the_user_and_distinguishes_omission_from_null() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let (_app, base) = serve(db.forge(), root.path());
    let graphql = |actor: &tempfile::NamedTempFile, query: &str, variables: Value| {
        api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":query,"variables":variables})),
            200,
        )
    };
    let read = |actor: &tempfile::NamedTempFile| {
        let reply = graphql(
            actor,
            "query { currentUser { userPreferences { projectsSort wikiUseAutoCommitMessage } } }",
            json!({}),
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["currentUser"]["userPreferences"].clone()
    };
    // Explore Projects sends this selection even when another preference is omitted.
    let update = |input: Value| {
        graphql(
            &owner,
            "mutation userPreferencesUpdateMutation($input: UserPreferencesUpdateInput!) {
                userPreferencesUpdate(input: $input) { userPreferences { projectsSort } }
            }",
            json!({"input":input}),
        )
    };
    let save = |input: Value, expected: Value| {
        let reply = update(input);
        assert!(reply.get("errors").is_none(), "{reply}");
        assert_eq!(
            reply["data"]["userPreferencesUpdate"]["userPreferences"],
            json!({"projectsSort":expected})
        );
    };
    let initial = json!({"projectsSort":null,"wikiUseAutoCommitMessage":false});
    assert_eq!(read(&owner), initial);
    for _ in 0..2 {
        save(json!({"projectsSort":"NAME_DESC"}), json!("NAME_DESC"));
        assert_eq!(read(&owner)["projectsSort"], "NAME_DESC");
    }
    // Omission inside an inline input also keeps the saved selection. An
    // unrelated omitted variable must not turn a requested reset into a no-op.
    for (default, variables, expected) in [
        ("", json!({"wiki":true}), json!("NAME_DESC")),
        ("", json!({"sort":null}), Value::Null),
        (" = NAME_ASC", json!({}), json!("NAME_ASC")),
        (" = null", json!({}), Value::Null),
        (
            " = NAME_ASC",
            json!({"sort":"NAME_DESC"}),
            json!("NAME_DESC"),
        ),
    ] {
        let query = format!(
            "mutation($sort: ProjectSort{default}, $wiki: Boolean) {{
                userPreferencesUpdate(input: {{projectsSort: $sort, wikiUseAutoCommitMessage: $wiki}}) {{
                    userPreferences {{ projectsSort wikiUseAutoCommitMessage }}
                }}
            }}"
        );
        let reply = graphql(&owner, &query, variables);
        assert!(reply.get("errors").is_none(), "{reply}");
        let want = json!({"projectsSort":expected,"wikiUseAutoCommitMessage":true});
        assert_eq!(
            reply["data"]["userPreferencesUpdate"]["userPreferences"],
            want
        );
        assert_eq!(read(&owner), want);
        assert_eq!(read(&reader), initial);
    }
    save(json!({"wikiUseAutoCommitMessage":true}), json!("NAME_DESC"));
    let invalid = update(json!({"projectsSort":"NOT_A_SORT"}));
    assert!(invalid.get("errors").is_some());
    assert_eq!(
        read(&owner),
        json!({"projectsSort":"NAME_DESC","wikiUseAutoCommitMessage":true})
    );
    assert_eq!(read(&reader), initial);
    save(json!({"projectsSort":null}), Value::Null);
    assert_eq!(
        read(&owner),
        json!({"projectsSort":null,"wikiUseAutoCommitMessage":true})
    );
    assert_eq!(read(&reader), initial);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn direct_project_members_can_read_group_paths_without_admin_rights() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("temporary server directory");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "groupowner");
    let reporter = auth_for(&db, "directreporter");
    let (_app, base) = serve(db.forge(), root.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({
            "name":"Root Team", "path":"root-team","visibility":"private"
        })),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({
            "name":"sample","namespace_id":group["id"], "visibility":"private"
        })),
        201,
    );
    let lookup = |actor| {
        let reply = api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":r#"{
            project(fullPath:"root-team/sample") { userPermissions { readProject adminProject } }
            namespace(fullPath:"root-team") { name path fullPath }
            group(fullPath:"root-team") { name path fullPath }
        }"#})),
            200,
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"].clone()
    };
    let hidden = json!({"project":null,"namespace":null,"group":null});
    assert_eq!(lookup(&reporter), hidden);
    let user = api(&base, "/api/v4/user", &reporter, "GET", None, 200);
    let members = format!("/api/v4/projects/{}/members", project["id"]);
    api(
        &base,
        &members,
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":20})),
        201,
    );
    let restricted = api(
        &base,
        "/api/graphql",
        &reporter,
        "POST",
        Some(
            json!({"query":r#"{ group(fullPath:"root-team"){...Counts} } fragment Counts on Group { total:groupMembersCount }"#}),
        ),
        200,
    );
    assert_eq!(restricted["data"], json!({"group":null}), "{restricted}");
    for (actor, admin) in [(&owner, true), (&reporter, false)] {
        let data = lookup(actor);
        assert_eq!(
            data["project"]["userPermissions"],
            json!({"readProject":true,"adminProject":admin})
        );
        for field in ["namespace", "group"] {
            assert_eq!(
                data[field],
                json!({"name":"Root Team","path":"root-team","fullPath":"root-team"})
            );
        }
    }
    api(
        &base,
        &format!("{members}/{}", user["id"]),
        &owner,
        "DELETE",
        None,
        204,
    );
    assert_eq!(lookup(&reporter), hidden);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_issue_matches_project_lookup_before_and_after_a_note() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "issueowner");
    let peer = auth_for(&db, "issuepeer");
    let (_app, base) = serve(db.forge(), root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"sample","path":"sample","visibility":"private"})),
        201,
    );
    let route = format!("/api/v4/projects/{}/issues", project["id"]);
    let issue = api(
        &base,
        &route,
        &owner,
        "POST",
        Some(json!({"title":"Verify participants"})),
        201,
    );
    let scoped = api(
        &base,
        "/api/graphql",
        &owner,
        "POST",
        Some(
            json!({"query":r#"{project(fullPath:"issueowner/sample"){issue(iid:"1"){id iid title}}}"#}),
        ),
        200,
    );
    let expected = &scoped["data"]["project"]["issue"];
    assert_eq!(expected["title"], issue["title"], "{scoped}");
    let query = json!({"query":format!("query($id:IssueID!){{ issue(id:$id){{id iid title}} literal:issue(id:{}){{id iid title}} }}",expected["id"]),"variables":{"id":expected["id"]}});
    for after_note in [false, true] {
        if after_note {
            api(
                &base,
                &format!("{route}/1/notes"),
                &owner,
                "POST",
                Some(json!({"body":"A note"})),
                201,
            );
        }
        let response = api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(query.clone()),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        assert_eq!(
            response["data"],
            json!({"issue":expected,"literal":expected})
        );
    }
    let hidden = api(&base, "/api/graphql", &peer, "POST", Some(query), 200);
    assert_eq!(
        hidden["data"],
        json!({"issue":null,"literal":null}),
        "{hidden}"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn root_connections_accept_ce_filters_and_limit_user_and_topic_results() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "listowner");
    let _peer = auth_for(&db, "listpeer");
    let (_app, base) = serve(db.forge(), root.path());
    let gql = |query: &str| {
        api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({"query":query})),
            200,
        )
    };
    let response = gql(r#"{currentUser{id}
        groups(search:"team",allAvailable:true,sort:"similarity"){count}
        users(usernames:["listowner","listpeer"],first:1){__typename nodes{id}}
        zero:users(usernames:["listowner"],first:0){nodes{id}}
        topics(search:"missing",first:1){__typename nodes{id}}
    }"#);
    assert!(response.get("errors").is_none(), "{response}");
    let data = &response["data"];
    assert_eq!(
        data["users"],
        json!({"__typename":"UserCoreConnection","nodes":[data["currentUser"]]})
    );
    assert_eq!(data["zero"]["nodes"], json!([]));
    assert_eq!(
        data["topics"],
        json!({"__typename":"TopicConnection","nodes":[]})
    );
    let counts = gql(r#"{users(usernames:["listowner"]){nodes{n:groupCount projectCount}}}"#);
    assert!(counts.get("errors").is_some(), "{counts}");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn tag_mutations_validate_skip_and_use_the_repository_write_policy() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "tagowner");
    let peer = auth_for(&db, "tagpeer");
    let (_app, base) = serve(db.forge(), root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"tags","visibility":"private","initialize_with_readme":true})),
        201,
    );
    let route = format!("/api/v4/projects/{}/repository/tags/release", project["id"]);
    let run = |actor, op: &str, skip: bool| {
        let mut input = json!({"name":"release","projectPath":"tagowner/tags"});
        if op == "Create" {
            input["ref"] = json!("main");
        }
        let query = format!(
            "mutation($i:Tag{op}Input!){{__typename tag{op}(input:$i) @skip(if:{skip}){{errors}}}}"
        );
        let response = api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":query,"variables":{"i":input}})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        assert_eq!(response["data"]["__typename"], "Mutation");
        response["data"][format!("tag{op}")]["errors"].clone()
    };
    for op in ["Create", "Delete"] {
        assert!(run(&owner, op, true).is_null());
    }
    assert_eq!(run(&owner, "Create", false), json!([]));
    assert_ne!(run(&peer, "Delete", false), json!([]));
    api(&base, &route, &owner, "GET", None, 200);
    assert_eq!(run(&owner, "Delete", false), json!([]));
    api(&base, &route, &owner, "GET", None, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_ci_update_accepts_qa_form_and_query_token() -> anyhow::Result<()> {
    use super::{Api, GitAccount};
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let account = |name: &str| -> anyhow::Result<_> {
        let bytes = checked(db.forge().args(["create-user", name]));
        let token = std::str::from_utf8(&bytes)?.trim();
        let path = root.path().join(format!("{name}.token"));
        std::fs::write(&path, token)?;
        Ok((
            GitAccount::with_token(root.path(), &base, name, token),
            format!("private_token@{}", path.display()),
        ))
    };
    let (owner, owner_query) = account("ciowner")?;
    let (_, outsider_query) = account("cipeer")?;
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"pipelines","visibility":"private","initialize_with_readme":true}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let read = || api.get(&path)["ci_skip_branch_pipelines_for_mrs"].clone();
    assert_eq!(read(), false);

    let update = |auth: &str, enabled: bool| -> serde_json::Result<Value> {
        let form = format!(
            r#"query=mutation {{
                projectCiCdSettingsUpdate(input: {{
                    fullPath: "ciowner/pipelines"
                    skipBranchPipelinesForMrs: {enabled}
                }}) {{ ciCdSettings {{ skipBranchPipelinesForMrs }} errors }}
            }}"#
        );
        let (status, body) = request(
            &base,
            "/api/graphql",
            &["--url-query", auth, "--data-urlencode", &form],
        );
        assert_eq!(status, 200);
        serde_json::from_str(&body)
    };
    for enabled in [true, true, false] {
        let response = update(&owner_query, enabled)?;
        assert!(response.get("errors").is_none());
        let payload = &response["data"]["projectCiCdSettingsUpdate"];
        assert_eq!(payload["errors"], json!([]));
        assert_eq!(
            payload["ciCdSettings"]["skipBranchPipelinesForMrs"],
            enabled
        );
        assert_eq!(read(), enabled);
        let denied = update(&outsider_query, !enabled)?;
        assert!(denied["errors"].as_array().is_some_and(|e| !e.is_empty()));
        assert_eq!(read(), enabled);
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_form_selects_the_named_operation_and_limits_the_document() -> anyhow::Result<()> {
    use super::{Api, GitAccount};
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "formowner");
    let api = Api::new(&base, &owner);
    api.post(
        "/api/v4/projects",
        json!({"name":"forms","visibility":"private"}),
    );
    let form = |variables: &str| {
        request(
            &base,
            "/api/graphql",
            &[
                "-H",
                &owner.private,
                "--data-urlencode",
                "query=query Other { __typename } query Read($path: ID!) { project(fullPath: $path) { name } }",
                "--data-urlencode",
                "operationName=Read",
                "--data-urlencode",
                variables,
            ],
        )
    };
    let (status, body) = form(r#"variables={"path":"formowner/forms"}"#);
    assert_eq!(status, 200);
    let result: Value = serde_json::from_str(&body)?;
    assert_eq!(result["data"]["project"]["name"], "forms");
    let anonymous = request(&base, "/api/graphql", &["--data", "query={__typename}"]);
    assert_eq!(anonymous.0, 415);
    assert_eq!(form("variables={").0, 400);
    assert_eq!(form("query=duplicate").0, 400);
    let large = root.path().join("large");
    std::fs::write(&large, vec![b' '; 128 * 1024])?;
    assert_eq!(form(&format!("variables@{}", large.display())).0, 413);
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_ci_switches_persist_independently_of_shared_runners() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "switchowner");
    let peer = auth_for(&db, "switchpeer");
    let (app, base) = serve(db.forge(), root.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"switches","path":"switches","visibility":"private"})),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"empty","namespace_id":group["id"],"visibility":"private"})),
        201,
    );
    assert_eq!(project["group_runners_enabled"], true);
    let route = format!("/api/v4/projects/{}", project["id"]);
    let query = r#"{project(fullPath:"switches/empty"){ciCdSettings{skipBranchPipelinesForMrs groupRunnersEnabled}}}"#;
    let read = |base: &str, skip: bool, group: bool| {
        let response = api(
            base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({"query":query})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        assert_eq!(
            response["data"]["project"]["ciCdSettings"],
            json!({"skipBranchPipelinesForMrs":skip,"groupRunnersEnabled":group})
        );
        let detail = api(base, &route, &owner, "GET", None, 200);
        assert_eq!(detail["group_runners_enabled"], group);
        assert_eq!(
            detail["shared_runners_enabled"],
            project["shared_runners_enabled"]
        );
    };
    let update = |base: &str, actor: &tempfile::NamedTempFile, field: &str, value: bool| {
        let data = api(
            base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({
                "query":"mutation($input:ProjectCiCdSettingsUpdateInput!){projectCiCdSettingsUpdate(input:$input){errors ciCdSettings{skipBranchPipelinesForMrs groupRunnersEnabled}}}",
                "variables":{"input":{"fullPath":"switches/empty",(field):value}}
            })),
            200,
        );
        if actor.path() == peer.path() {
            assert!(data.get("errors").is_some(), "{data}");
            return;
        }
        assert!(data.get("errors").is_none(), "{data}");
        let payload = &data["data"]["projectCiCdSettingsUpdate"];
        assert_eq!(payload["errors"], json!([]), "{data}");
        assert_eq!(payload["ciCdSettings"][field], value);
    };
    read(&base, false, true);
    update(&base, &peer, "groupRunnersEnabled", false);
    read(&base, false, true);
    update(&base, &owner, "skipBranchPipelinesForMrs", true);
    read(&base, true, true);
    update(&base, &owner, "groupRunnersEnabled", false);
    read(&base, true, false);
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    read(&base, true, false);
    let user = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    api(
        &base,
        &format!("{route}/members"),
        &owner,
        "POST",
        Some(json!({"user_id":user["id"],"access_level":40})),
        201,
    );
    let detail = api(&base, &route, &peer, "GET", None, 200);
    assert_eq!(detail["group_runners_enabled"], false);
    update(&base, &owner, "skipBranchPipelinesForMrs", false);
    update(&base, &owner, "groupRunnersEnabled", true);
    read(&base, false, true);
}
