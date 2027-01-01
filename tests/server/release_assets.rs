use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use serde_json::{Value, json};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn original_release_mutations_preserve_authorization_and_writes() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let writer = credential("writer");
    let reader = credential("reader");
    let outsider = credential("outsider");
    let (_app, base) = serve(postgres.forge(), root.path());
    let post = |path: &str, body: Value| {
        let (status, response) = request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", &owner, "--json", &body.to_string()],
        );
        assert_eq!(status, 201, "{path}: {response}");
        serde_json::from_str::<Value>(&response).unwrap()
    };
    let project = post(
        "/projects",
        json!({"name":"release-graphql","visibility":"private","initialize_with_readme":true}),
    );
    let scope = format!("/projects/{}", project["id"]);
    for (user, level) in [("writer", 30), ("reader", 20)] {
        post(
            &format!("{scope}/members"),
            json!({"username":user,"access_level":level}),
        );
    }
    let milestones = post(&format!("{scope}/milestones"), json!({"title":"Stable"}));
    for tag in ["stable/one", "protected/one"] {
        post(
            &format!("{scope}/releases"),
            json!({"tag_name":tag,"ref":project["default_branch"],"name":"Original"}),
        );
    }
    post(
        &format!("{scope}/protected_tags"),
        json!({"name":"protected/*","create_access_level":40}),
    );
    const UPDATE: &str = "mutation updateRelease($input: ReleaseUpdateInput!) {\n  releaseUpdate(input: $input) {\n    errors\n    __typename\n  }\n}";
    const CREATE: &str = "mutation createRelease($input: ReleaseCreateInput!) {
        releaseCreate(input: $input) {
            release { id links { selfUrl __typename } __typename }
            warnings @gl_introduced(version: \"19.6.0\")
            errors
        }
    }";
    let mutation =
        |auth: Option<&str>, operation: &str, query: &str, tag: &str, mut input: Value| {
            input["projectPath"] = json!("owner/release-graphql");
            input["tagName"] = json!(tag);
            let payload =
                json!({"operationName":operation,"query":query,"variables":{"input":input}});
            let payload = payload.to_string();
            let mut options = vec!["--json", payload.as_str()];
            if let Some(auth) = auth {
                options.extend(["--header", auth]);
            }
            let (status, response) = request(&base, "/api/graphql", &options);
            assert_eq!(status, 200, "{response}");
            serde_json::from_str::<Value>(&response).unwrap()
        };
    let query = |auth, tag, input| mutation(auth, "updateRelease", UPDATE, tag, input);
    let stable = || {
        let path = format!("/api/v4{scope}/releases/stable%2Fone");
        let (status, body) = request(&base, &path, &["--header", &owner]);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let fields = json!({"name":"Edited","description":"Edited notes","releasedAt":"2026-03-15T08:00:00Z","milestones":["Stable"]});
    const DELETE: &str = "mutation deleteRelease($input:ReleaseDeleteInput!){
        releaseDelete(input:$input){release{id} errors clientMutationId}
    }";
    for denied in [None, Some(reader.as_str()), Some(outsider.as_str())] {
        let response = mutation(denied, "deleteRelease", DELETE, "missing", json!({}));
        assert!(response["data"]["releaseDelete"].is_null());
        assert_eq!(response["errors"][0]["path"], json!(["releaseDelete"]));
        let response = query(denied, "stable/one", fields.clone());
        assert!(response["data"]["releaseUpdate"].is_null());
        assert_eq!(response["errors"][0]["path"], json!(["releaseUpdate"]));
        assert_eq!(
            response["errors"][0]["message"],
            "The resource that you are attempting to access does not exist or you don't have permission to perform this action"
        );
    }
    let missing = mutation(
        Some(&writer),
        "deleteRelease",
        DELETE,
        "missing",
        json!({"clientMutationId":"missing-release"}),
    );
    assert_eq!(
        missing,
        json!({"data":{"releaseDelete":{"release":null,"errors":["Release does not exist"],
            "clientMutationId":"missing-release"}}})
    );
    assert_eq!(stable()["name"], "Original");
    let protected = query(Some(&writer), "protected/one", fields.clone());
    assert_eq!(
        protected["data"]["releaseUpdate"]["errors"],
        json!(["Access Denied"])
    );
    assert!(protected.get("errors").is_none());
    let delete_protected = |actor: &str| {
        mutation(
            Some(actor),
            "deleteRelease",
            DELETE,
            "protected/one",
            json!({"clientMutationId":"protected-delete"}),
        )
    };
    assert_eq!(
        delete_protected(&writer)["data"]["releaseDelete"]["errors"],
        json!(["Access Denied"])
    );
    let deleted = delete_protected(&owner);
    assert!(deleted["data"]["releaseDelete"]["release"]["id"].is_string());
    assert_eq!(deleted["data"]["releaseDelete"]["errors"], json!([]));
    assert_eq!(
        request(
            &base,
            &format!("/api/v4{scope}/repository/tags/protected%2Fone"),
            &["--header", &writer],
        )
        .0,
        200
    );
    assert_eq!(
        delete_protected(&writer),
        json!({"data":{"releaseDelete":{"release":null,"errors":["Release does not exist"],
            "clientMutationId":"protected-delete"}}})
    );
    for denied in [&reader, &outsider] {
        assert_eq!(
            delete_protected(denied)["errors"][0]["path"],
            json!(["releaseDelete"])
        );
    }
    assert_eq!(
        request(
            &base,
            &format!("/api/v4{scope}/releases/protected%2Fone"),
            &["--header", &writer, "-X", "DELETE"],
        )
        .0,
        403
    );
    for (key, expected) in [
        (
            "releasedAt",
            "if the releasedAt argument is provided, it cannot be null",
        ),
        (
            "milestones",
            "if the milestones argument is provided, it cannot be null",
        ),
        ("description", "A null release description is not supported"),
    ] {
        let mut invalid = fields.clone();
        invalid[key] = Value::Null;
        let response = query(Some(&writer), "stable/one", invalid);
        assert_eq!(response["errors"][0]["message"], expected);
    }
    let mut invalid = fields.clone();
    invalid["assets"] = json!({"links":[]});
    assert!(
        query(Some(&writer), "stable/one", invalid)["errors"]
            .as_array()
            .is_some_and(|errors| !errors.is_empty())
    );
    assert_eq!(stable()["name"], "Original");
    let saved = query(Some(&writer), "stable/one", fields);
    assert_eq!(
        saved,
        json!({"data":{"releaseUpdate":{"errors":[],"__typename":"ReleaseUpdatePayload"}}})
    );
    let saved = stable();
    assert_eq!(saved["name"], "Edited");
    assert_eq!(saved["description"], "Edited notes");
    assert_eq!(saved["milestones"][0]["id"], milestones["id"]);
    assert!(
        saved["released_at"]
            .as_str()
            .unwrap()
            .starts_with("2026-03-15T08:00:00")
    );
    let restored_title = query(Some(&writer), "stable/one", json!({"name":null}));
    assert_eq!(restored_title["data"]["releaseUpdate"]["errors"], json!([]));
    assert_eq!(stable()["name"], "stable/one");

    let branch = project["default_branch"].as_str().unwrap();
    let create = |auth, tag, input| mutation(auth, "createRelease", CREATE, tag, input);
    let input = json!({"name":"Published", "description":"Release notes", "milestones":["Stable"],
        "ref":branch, "releasedAt":null, "tagMessage":"", "assets":{"links":[]}});
    for denied in [None, Some(reader.as_str()), Some(outsider.as_str())] {
        let response = create(denied, "unpublished", input.clone());
        assert!(response["data"]["releaseCreate"].is_null());
        assert_eq!(response["errors"][0]["path"], json!(["releaseCreate"]));
        assert_eq!(
            response["errors"][0]["message"],
            "The resource that you are attempting to access does not exist or you don't have permission to perform this action"
        );
    }
    let mut missing_ref = input.clone();
    missing_ref["ref"] = Value::Null;
    for (tag, input, message) in [
        (
            "protected/new",
            input.clone(),
            "You are not allowed to create this tag as it is protected.",
        ),
        ("missing-ref", missing_ref, "Ref is not specified"),
        ("stable/one", input.clone(), "Release already exists"),
    ] {
        let response = create(Some(&writer), tag, input);
        assert_eq!(
            response,
            json!({"data":{"releaseCreate":{
            "release":null,"warnings":[],"errors":[message]}}})
        );
    }
    assert_eq!(stable()["description"], "Edited notes");
    for tag in ["protected%2Fnew", "missing-ref", "unpublished"] {
        for route in ["releases", "repository/tags"] {
            assert_eq!(
                request(
                    &base,
                    &format!("/api/v4{scope}/{route}/{tag}"),
                    &["--header", &owner]
                )
                .0,
                404
            );
        }
    }

    let tag = post(
        &format!("{scope}/repository/tags"),
        json!({"tag_name":"existing/one","ref":branch}),
    );
    let original_commit = &tag["commit"]["id"];
    let existing = create(Some(&writer), "existing/one", input.clone());
    let mut annotated = input;
    annotated["tagMessage"] = json!("Synthetic tag annotation");
    annotated["releasedAt"] = json!("2024-05-01T10:00:00Z");
    annotated["assets"] = json!({"links":[{"name":"Notes","url":"https://example.invalid/docs",
        "linkType":"RUNBOOK","directAssetPath":"/docs/notes"}]});
    let added = create(Some(&writer), "new/annotated", annotated);
    for (tag, response) in [("existing%2Fone", existing), ("new%2Fannotated", added)] {
        assert!(response.get("errors").is_none(), "{response}");
        let release = &response["data"]["releaseCreate"];
        assert_eq!(release["errors"], json!([]));
        assert_eq!(release["warnings"], json!([]));
        assert_eq!(release["release"]["__typename"], "Release");
        assert!(
            release["release"]["id"]
                .as_str()
                .unwrap()
                .starts_with("gid://gitlab/Release/")
        );
        assert_eq!(release["release"]["links"]["__typename"], "ReleaseLinks");
        assert_eq!(
            release["release"]["links"]["selfUrl"],
            format!("{base}/owner/release-graphql/-/releases/{tag}")
        );
        let get = |route: &str| {
            let (status, body) = request(
                &base,
                &format!("/api/v4{scope}/{route}/{tag}"),
                &["--header", &owner],
            );
            assert_eq!(status, 200, "{body}");
            serde_json::from_str::<Value>(&body).unwrap()
        };
        let metadata = get("releases");
        let saved_tag = get("repository/tags");
        assert_eq!(&metadata["commit"]["id"], original_commit);
        assert_eq!(&saved_tag["commit"]["id"], original_commit);
        assert_eq!(metadata["description"], "Release notes");
        assert_eq!(metadata["milestones"][0]["id"], milestones["id"]);
        if tag == "new%2Fannotated" {
            assert_eq!(
                saved_tag["message"].as_str().unwrap().trim(),
                "Synthetic tag annotation"
            );
            assert!(
                metadata["released_at"]
                    .as_str()
                    .unwrap()
                    .starts_with("2024-05-01T10:00:00")
            );
            assert_eq!(metadata["assets"]["links"][0]["link_type"], "runbook");
            let link = &metadata["assets"]["links"][0];
            assert!(link.get("direct_asset_path").is_none());
            assert!(
                link["direct_asset_url"]
                    .as_str()
                    .unwrap()
                    .ends_with("/downloads/docs/notes")
            );
        }
    }
}

fn release_project(api: super::Api) -> String {
    let project = api.post("/api/v4/projects", json!({"name":"lab","visibility":"private","initialize_with_readme":true,"default_branch":"main"}));
    let path = format!("/api/v4/projects/{}", project["id"]);
    api.post(&format!("{path}/releases"),json!({"name":"demo","tag_name":"v1","ref":"main","description":"test","released_at":"2040-03-01T12:00:00Z"}));
    path
}

fn graphql(api: super::Api, query: &str, variables: Value) -> Value {
    let body = api.expect(
        "POST",
        "/api/graphql",
        Some(json!({"query":query,"variables":variables})),
        200,
    );
    let response: Value = serde_json::from_str(&body).expect("GraphQL response");
    assert!(response.get("errors").is_none(), "{response}");
    response["data"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_release_changes_return_the_affected_release() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let api = super::Api::new(&base, &owner);
    let path = format!("{}/releases", release_project(api));
    api.post(&path, json!({"name":"second","tag_name":"v2","ref":"main"}));
    let id = |tag: &str| {
        graphql(
            api,
            r#"query($tag:String!){project(fullPath:"owner/lab"){release(tagName:$tag){id}}}"#,
            json!({"tag":tag}),
        )["project"]["release"]["id"]
            .clone()
    };
    let first = id("v1");
    let second = id("v2");
    assert!(first.is_string() && second.is_string() && first != second);
    let update = graphql(
        api,
        "mutation($input:ReleaseUpdateInput!){releaseUpdate(input:$input){errors release{id tagName name}}}",
        json!({"input":{"projectPath":"owner/lab","tagName":"v1","name":"renamed"}}),
    );
    assert_eq!(
        update["releaseUpdate"],
        json!({"errors":[],"release":{"id":first,"tagName":"v1","name":"renamed"}})
    );
    let delete = |api: super::Api, client_id: &str| {
        graphql(
            api,
            "mutation($input:ReleaseDeleteInput!){releaseDelete(input:$input){clientMutationId errors release{id tagName name}}}",
            json!({"input":{"projectPath":"owner/lab","tagName":"v2","clientMutationId":client_id}}),
        )["releaseDelete"].clone()
    };
    assert_eq!(
        delete(api, "first"),
        json!({"clientMutationId":"first","errors":[],"release":{"id":second,"tagName":"v2","name":"second"}})
    );
    let verify = |base: &str| {
        let api = super::Api::new(base, &owner);
        assert_eq!(
            delete(api, "again"),
            json!({"clientMutationId":"again","errors":["Release does not exist"],"release":null})
        );
        api.expect("DELETE", &format!("{path}/v2"), None, 404);
        assert_eq!(api.get(&format!("{path}/v1"))["name"], "renamed");
        api.expect("GET", &format!("{path}/v2"), None, 404);
    };
    verify(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    verify(&base);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_release_link_create_delete_return_the_same_asset() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let api = super::Api::new(&base, &owner);
    let links = format!("{}/releases/v1/assets/links", release_project(api));
    let created = graphql(
        api,
        "mutation($input:ReleaseAssetLinkCreateInput!){releaseAssetLinkCreate(input:$input){errors link{id name url directAssetPath}}}",
        json!({"input":{"projectPath":"owner/lab","tagName":"v1","name":"doc","url":"https://example.invalid/document","directAssetPath":"/docs/guide.txt"}}),
    );
    let stored = api.get(&links);
    assert_eq!(stored.as_array().map(Vec::len), Some(1));
    let id = format!("gid://gitlab/Releases::Link/{}", stored[0]["id"]);
    let expected = json!({"errors":[],"link":{"id":id,"name":"doc","url":"https://example.invalid/document","directAssetPath":"/docs/guide.txt"}});
    assert_eq!(created["releaseAssetLinkCreate"], expected);
    let deleted = graphql(
        api,
        "mutation($input:ReleaseAssetLinkDeleteInput!){releaseAssetLinkDelete(input:$input){errors link{id name url directAssetPath}}}",
        json!({"input":{"id":id}}),
    );
    assert_eq!(deleted["releaseAssetLinkDelete"], expected);
    assert_eq!(api.get(&links), json!([]));
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    assert_eq!(super::Api::new(&base, &owner).get(&links), json!([]));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_release_link_update_reuses_permissions_and_preserves_omitted_fields() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let reader = super::GitAccount::create(&db, dir.path(), &base, "reader");
    let api = super::Api::new(&base, &owner);
    let path = release_project(api);
    api.post(
        &format!("{path}/members"),
        json!({"username":"reader","access_level":20}),
    );
    let links = format!("{path}/releases/v1/assets/links");
    let url = "https://example.invalid/document";
    let created = api.post(
        &links,
        json!({"name":"doc","url":url,"direct_asset_path":"/docs/guide.txt"}),
    );
    let id = format!("gid://gitlab/Releases::Link/{}", created["id"]);
    let query = "mutation($input:ReleaseAssetLinkUpdateInput!){releaseAssetLinkUpdate(input:$input){errors link{id name url directAssetPath linkType}}}";
    let run = |actor: super::Api<'_>, input: Value| {
        let body = actor.expect(
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":{"input":input}})),
            200,
        );
        serde_json::from_str::<Value>(&body).expect("GraphQL response")
    };
    let versions = || {
        let sql = "SELECT l.xmin,r.xmin FROM release_links l
                   JOIN project_releases r ON r.id=l.release_id";
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            sql,
        ]))
    };
    let before = versions();
    let changes = json!({"id":id,"name":"guide"});
    for input in [
        changes.clone(),
        json!({"id":id}),
        json!({"id":id,"name":null}),
    ] {
        let denied = run(super::Api::new(&base, &reader), input);
        assert!(denied["errors"][0]["message"].is_string());
        assert!(denied["data"]["releaseAssetLinkUpdate"].is_null());
    }
    let invalid = run(api, json!({"id":id,"name":"unexpected","linkType":null}));
    assert_eq!(
        invalid["errors"][0]["message"],
        "if the linkType argument is provided, it cannot be null"
    );
    assert!(invalid["data"]["releaseAssetLinkUpdate"].is_null());
    assert_eq!(api.get(&links), json!([created]));
    for (input, expected) in [
        (
            json!({"id":id,"url":"https://example.invalid/other","name":null}),
            json!(["Name can't be blank"]),
        ),
        (
            json!({"id":id,"name":"unexpected","url":null}),
            json!(["Url can't be blank", "Url must be a valid URL"]),
        ),
    ] {
        let result = run(api, input);
        assert!(result.get("errors").is_none(), "{result}");
        assert_eq!(
            result["data"]["releaseAssetLinkUpdate"],
            json!({"link":null,"errors":expected})
        );
        assert_eq!(api.get(&links), json!([created]));
    }
    let unchanged = graphql(api, query, json!({"input":{"id":id}}));
    assert_eq!(
        unchanged["releaseAssetLinkUpdate"],
        json!({"errors":[],"link":{"id":id,"name":"doc","url":url,"directAssetPath":"/docs/guide.txt","linkType":"OTHER"}})
    );
    assert_eq!(api.get(&links), json!([created]));
    assert_eq!(versions(), before);
    api.expect(
        "PUT",
        &format!("{links}/{}", created["id"]),
        Some(json!({})),
        400,
    );
    let saved = graphql(api, query, json!({"input":changes}));
    assert_eq!(
        saved["releaseAssetLinkUpdate"],
        json!({"errors":[],"link":{"id":id,"name":"guide","url":url,"directAssetPath":"/docs/guide.txt","linkType":"OTHER"}})
    );
    let cleared = graphql(
        api,
        query,
        json!({"input":{"id":id,"directAssetPath":null,"linkType":"IMAGE"}}),
    );
    assert_eq!(
        cleared["releaseAssetLinkUpdate"],
        json!({"errors":[],"link":{"id":id,"name":"guide","url":url,"directAssetPath":null,"linkType":"IMAGE"}})
    );
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    let list = super::Api::new(&base, &owner).get(&links);
    assert_eq!(list.as_array().map(Vec::len), Some(1));
    assert_eq!(list[0]["id"], created["id"]);
    assert_eq!(list[0]["name"], "guide");
    assert_eq!(list[0]["direct_asset_url"], url);
    assert_eq!(list[0]["link_type"], "image");
    assert_eq!(list[0]["url"], url);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_release_statistics_link_to_tag_and_state_for_code_readers() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let reporter = super::GitAccount::create(&db, dir.path(), &base, "reporter");
    let api = super::Api::new(&base, &owner);
    let path = release_project(api);
    api.post(
        &format!("{path}/members"),
        json!({"username":"reporter","access_level":20}),
    );
    let tag = "stable/v1+build";
    api.post(
        &format!("{path}/releases"),
        json!({"name":"extra","tag_name":tag,"ref":"main"}),
    );
    let check = |base: &str| {
        for (actor, editable) in [(&owner, true), (&reporter, false)] {
            let data = graphql(
                super::Api::new(base, actor),
                r#"query($tag:String!){project(fullPath:"owner/lab"){release(tagName:$tag){links{selfUrl editUrl openedIssuesUrl closedIssuesUrl openedMergeRequestsUrl mergedMergeRequestsUrl closedMergeRequestsUrl}}}}"#,
                json!({"tag":tag}),
            );
            let links = &data["project"]["release"]["links"];
            assert!(links["selfUrl"].is_string());
            assert_eq!(links["editUrl"].is_string(), editable);
            for (field, kind, state) in [
                ("openedIssuesUrl", "issues", "opened"),
                ("closedIssuesUrl", "issues", "closed"),
                ("openedMergeRequestsUrl", "merge_requests", "opened"),
                ("mergedMergeRequestsUrl", "merge_requests", "merged"),
                ("closedMergeRequestsUrl", "merge_requests", "closed"),
            ] {
                let url = url::Url::parse(links[field].as_str().expect("filtered URL"))
                    .expect("absolute URL");
                assert_eq!(url.origin().ascii_serialization(), base);
                assert_eq!(url.path(), format!("/owner/lab/-/{kind}"));
                let pairs: std::collections::HashMap<_, _> = url.query_pairs().collect();
                assert_eq!(pairs["scope"], "all");
                assert_eq!(pairs["state"], state);
                assert_eq!(pairs["release_tag"], tag);
            }
        }
    };
    check(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn graphql_release_sort_matches_the_ce_dropdown_and_schema() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let api = super::Api::new(&base, &owner);
    let path = release_project(api);
    api.post(
        &format!("{path}/releases"),
        json!({"tag_name":"v2","ref":"main","released_at":"2039-03-01T12:00:00Z"}),
    );
    let schema = graphql(
        api,
        r#"{__type(name:"ReleaseSort"){enumValues{name}}}"#,
        json!({}),
    );
    let mut choices: Vec<_> = schema["__type"]["enumValues"]
        .as_array()
        .expect("sort choices")
        .iter()
        .map(|value| value["name"].as_str().expect("sort name"))
        .collect();
    choices.sort_unstable();
    assert_eq!(
        choices,
        [
            "CREATED_ASC",
            "CREATED_DESC",
            "RELEASED_AT_ASC",
            "RELEASED_AT_DESC"
        ]
    );
    let check = |base: &str| {
        let api = super::Api::new(base, &owner);
        let query = "query allReleases($fullPath:ID!,$sort:ReleaseSort){project(fullPath:$fullPath){releases(sort:$sort,first:2){nodes{tagName}}}}";
        for (sort, tags) in [
            ("CREATED_DESC", ["v2", "v1"]),
            ("CREATED_ASC", ["v1", "v2"]),
            ("RELEASED_AT_DESC", ["v1", "v2"]),
            ("RELEASED_AT_ASC", ["v2", "v1"]),
        ] {
            let data = graphql(api, query, json!({"fullPath":"owner/lab","sort":sort}));
            assert_eq!(
                data["project"]["releases"]["nodes"],
                json!([{"tagName":tags[0]},{"tagName":tags[1]}])
            );
        }
    };
    check(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base);
}

fn response_header<'a>(headers: &'a str, name: &str) -> Option<&'a str> {
    headers.lines().find_map(|line| {
        let (key, value) = line.split_once(':')?;
        key.eq_ignore_ascii_case(name).then(|| value.trim())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, curl and tar"]
fn release_asset_bookmarks_follow_the_live_tag_and_project_permissions() {
    let root = tempfile::Builder::new()
        .prefix("forge-release-assets-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let reader = credential("reader");
    let outsider = credential("outsider");
    let password_file = root.path().join("password");
    fs::write(&password_file, "local-test-password").unwrap();
    checked(
        postgres
            .forge()
            .args(["set-password", "reader"])
            .stdin(fs::File::open(password_file).unwrap()),
    );
    let (_app, base) = serve(postgres.forge(), root.path());
    let cookies = root.path().join("reader.cookies");
    let cookies = cookies.to_str().unwrap();
    let (status, html) = request(&base, "/users/sign_in", &["--cookie-jar", cookies]);
    assert_eq!(status, 200);
    let csrf = html
        .split_once("name=\"csrf-token\" content=\"")
        .unwrap()
        .1
        .split_once('"')
        .unwrap()
        .0;
    assert_eq!(
        request(
            &base,
            "/users/sign_in",
            &[
                "--cookie",
                cookies,
                "--cookie-jar",
                cookies,
                "--header",
                &format!("Origin: {base}"),
                "--data-urlencode",
                "user[login]=reader",
                "--data-urlencode",
                "user[password]=local-test-password",
                "--data-urlencode",
                &format!("authenticity_token={csrf}"),
            ],
        )
        .0,
        303
    );
    let reader_session = ["--cookie", cookies];

    let write = |path: &str, method: &str, input: Value, expected: u16| {
        let input = input.to_string();
        let (status, body) = request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", &owner, "--request", method, "--json", &input],
        );
        assert_eq!(status, expected, "{method} {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let post = |path: &str, input: Value| write(path, "POST", input, 201);
    let response_headers = |path: &str, options: &[&str]| {
        let mut args = options.to_vec();
        args.extend(["--dump-header", "-", "--output", "/dev/null"]);
        request(&base, path, &args)
    };
    let assert_redirect = |path: &str, destination: &str, auth: &[&str]| {
        let (status, headers) = response_headers(path, auth);
        assert_eq!(status, 302, "{path}: {headers}");
        assert_eq!(response_header(&headers, "Location"), Some(destination));
    };

    let group = post("/groups", json!({"name":"team","path":"team"}));
    let child = post(
        "/groups",
        json!({"name":"tools","path":"tools","parent_id":group["id"]}),
    );
    let private = post(
        "/projects",
        json!({"name":"demo","namespace_id":child["id"],"initialize_with_readme":true}),
    );
    let id = private["id"].as_i64().unwrap();
    post(
        &format!("/projects/{id}/members"),
        json!({"username":"reader","access_level":20}),
    );
    let releases = format!("/projects/{id}/releases");
    let branch = private["default_branch"].as_str().unwrap();
    let archive_url = format!("{base}/api/v4/projects/{id}/repository/archive.tar.gz");
    let release = |tag: &str, date: &str| {
        post(
            &releases,
            json!({"tag_name":tag,"ref":branch,"released_at":date}),
        )
    };
    let latest = release("stable/current", "2024-06-02T00:00:00Z");
    let previous = release("old", "2024-06-01T00:00:00Z");
    for source in latest["assets"]["sources"].as_array().unwrap() {
        let url = source["url"].as_str().unwrap();
        let path = url.strip_prefix(base.as_str()).unwrap();
        let filename = format!("demo-stable-current.{}", source["format"].as_str().unwrap());
        assert_eq!(
            path,
            format!("/team/tools/demo/-/archive/stable/current/{filename}")
        );
        let media = if source["format"] == "zip" {
            "application/zip"
        } else {
            "application/octet-stream"
        };
        for options in [
            vec!["--header", owner.as_str()],
            vec!["--header", owner.as_str(), "--head"],
        ] {
            let (status, headers) = response_headers(path, &options);
            assert_eq!(status, 200, "{path}: {headers}");
            assert_eq!(response_header(&headers, "Content-Type"), Some(media));
            let disposition = response_header(&headers, "Content-Disposition").unwrap();
            assert!(disposition.starts_with(&format!("attachment; filename=\"{filename}\"")));
            assert_eq!(
                response_header(&headers, "x-commit-id"),
                latest["commit"]["id"].as_str()
            );
        }
        assert_redirect(path, "/users/sign_in", &[]);
        assert_eq!(response_headers(path, &reader_session).0, 200);
        assert_eq!(
            response_headers(
                &path.replace("/stable/current/", "/stable%2Fcurrent/"),
                &reader_session
            )
            .0,
            200
        );
        assert_eq!(response_headers(path, &["--header", &outsider]).0, 404);
    }
    let attach = |tag: &str, release: &Value| {
        let commit = release["commit"]["id"].as_str().unwrap();
        let target = format!("{archive_url}?sha={commit}");
        let link = post(
            &format!("{releases}/{tag}/assets/links"),
            json!({"name":"Archive","url":target,"direct_asset_path":"/bin/source.tar.gz"}),
        );
        (link, target)
    };
    let (link, archive) = attach("stable%2Fcurrent", &latest);
    let (_, old_archive) = attach("old", &previous);
    let prefix = "/team/tools/demo/-/releases";
    let tag_page = format!("{prefix}/stable%2Fcurrent");
    let latest_page = format!("{prefix}/permalink/latest");
    for form in [format!("{prefix}/new"), format!("{tag_page}/edit")] {
        assert_redirect(&form, "/users/sign_in", &[]);
        assert_eq!(request(&base, &form, &reader_session).0, 404);
    }
    assert_eq!(latest["_links"]["self"], format!("{base}{tag_page}"));
    for path in [prefix, &tag_page, &tag_page.replace("%2F", "/")] {
        let (status, html) = request(&base, path, &reader_session);
        assert_eq!(status, 200);
        let mount = if path == prefix {
            "js-releases-page"
        } else {
            "js-show-release-page"
        };
        assert!(html.contains(&format!("id=\"{mount}\"")));
        assert!(!html.contains("data-new-release-path="));
        assert_redirect(path, "/users/sign_in", &[]);
    }
    assert_redirect(&latest_page, "/users/sign_in", &[]);
    assert_redirect(
        &format!("{latest_page}?order_by=created_at&sample=1"),
        &format!("{base}{tag_page}?sample=1"),
        &reader_session,
    );
    let latest_link = format!("{prefix}/permalink/latest/downloads/bin/source.tar.gz");
    let tagged_link = format!("{prefix}/stable%2Fcurrent/downloads/bin/source.tar.gz");
    let reader_auth = ["--header", reader.as_str()];
    assert_redirect(
        &format!("{latest_link}?order_by=created_at&view=files"),
        &format!("{base}{tagged_link}?view=files"),
        &reader_session,
    );
    assert_redirect(&latest_link, "/users/sign_in", &reader_auth);
    let (status, headers) = response_headers(
        &format!("{latest_link}?private_token=local-marker&access_token=local-marker&view=files"),
        &[],
    );
    assert_eq!(status, 302);
    let return_path = response_header(&headers, "Set-Cookie")
        .unwrap()
        .split_once(';')
        .unwrap()
        .0
        .strip_prefix("forge_return_to=")
        .unwrap();
    let return_path = String::from_utf8(URL_SAFE_NO_PAD.decode(return_path).unwrap()).unwrap();
    assert_eq!(return_path.split_once('?').unwrap().1, "view=files");
    assert_redirect(&tagged_link, &archive, &reader_auth);
    assert_redirect(&tagged_link.replace("%2F", "/"), &archive, &reader_auth);
    post(
        &format!("{releases}/stable%2Fcurrent/assets/links"),
        json!({"name":"Manual","url":"https://example.invalid/manual","direct_asset_path":"/manual"}),
    );
    let warning = format!("{tag_page}/downloads/manual");
    assert_redirect(&warning, "/users/sign_in", &[]);
    assert_eq!(request(&base, &warning, &["--header", &outsider]).0, 404);
    let (status, html) = request(&base, &warning, &reader_session);
    assert_eq!(status, 200);
    assert!(html.contains("user-logged-in") && html.contains("https://example.invalid/manual"));
    let (status, html) = request(
        &base,
        &format!("{warning}?private_token=local-marker"),
        &reader_auth,
    );
    assert_eq!(status, 200);
    assert!(html.contains("user-logged-out") && !html.contains("local-marker"));
    let api_latest_asset = format!("/api/v4{releases}/permalink/latest/downloads/bin");
    let api_tagged_asset = format!("/api/v4{releases}/stable%2Fcurrent/downloads/bin");
    assert_redirect(
        &format!("{api_latest_asset}/source.tar.gz?order_by=created_at&sample=1"),
        &format!("{api_tagged_asset}/source.tar.gz?sample=1"),
        &reader_auth,
    );
    assert_redirect(
        &format!("{api_tagged_asset}/source.tar.gz?sample=1"),
        &archive,
        &reader_auth,
    );
    assert_redirect(
        &format!("{api_latest_asset}/missing.zip"),
        &format!("{api_tagged_asset}/missing.zip"),
        &reader_auth,
    );
    assert_eq!(
        request(
            &base,
            &format!("{api_tagged_asset}/missing.zip"),
            &reader_auth
        )
        .0,
        404
    );
    assert_eq!(link["direct_asset_url"], format!("{base}{tagged_link}"));
    for path in [
        latest_link.as_str(),
        tagged_link.as_str(),
        "/owner/missing/-/releases/v1/downloads/asset",
    ] {
        assert_redirect(path, "/users/sign_in", &[]);
    }
    assert_eq!(
        request(&base, &tagged_link, &["--header", &outsider]).0,
        404
    );
    let archive_file = root.path().join("source.tar.gz");
    assert_eq!(
        request(
            &base,
            &latest_link,
            &[
                "--cookie",
                cookies,
                "--location",
                "--max-redirs",
                "2",
                "--output",
                archive_file.to_str().unwrap(),
            ],
        )
        .0,
        200
    );
    let files = checked(Command::new("tar").arg("-tzf").arg(archive_file));
    assert!(
        String::from_utf8(files)
            .unwrap()
            .lines()
            .any(|entry| entry.ends_with("/README.md"))
    );

    let link_api = format!("{releases}/stable%2Fcurrent/assets/links/{}", link["id"]);
    write(
        &link_api,
        "PUT",
        json!({"direct_asset_path":"/bin/new.tar.gz"}),
        200,
    );
    assert_eq!(request(&base, &tagged_link, &reader_auth).0, 404);
    assert_redirect(
        &tagged_link.replace("source.tar.gz", "new.tar.gz"),
        &archive,
        &reader_auth,
    );
    write(&link_api, "DELETE", Value::Null, 200);
    assert_eq!(
        request(
            &base,
            &tagged_link.replace("source.tar.gz", "new.tar.gz"),
            &reader_auth
        )
        .0,
        404
    );
    write(
        &format!("{releases}/stable%2Fcurrent"),
        "DELETE",
        Value::Null,
        200,
    );
    let old_link = format!("{prefix}/old/downloads/bin/source.tar.gz");
    assert_eq!(request(&base, &tag_page, &reader_session).0, 404);
    assert_redirect(
        &latest_page,
        &format!("{base}{prefix}/old"),
        &reader_session,
    );
    assert_redirect(&latest_link, &format!("{base}{old_link}"), &reader_session);
    assert_redirect(&old_link, &old_archive, &reader_auth);

    let git_directory = root.path().join("tag-deletion-client");
    checked(Command::new("git").arg("init").arg(&git_directory));
    let token = fs::read_to_string(root.path().join("owner")).unwrap();
    let token = token.trim().strip_prefix("Authorization: Bearer ").unwrap();
    let basic = base64::engine::general_purpose::STANDARD.encode(format!("owner:{token}"));
    let owner_auth = ["--header", owner.as_str()];
    let refs = format!("/api/v4/projects/{id}/repository");
    for tag in ["delete-rest", "delete-git"] {
        let created = release(tag, "2024-06-03T00:00:00Z");
        let archive = created["assets"]["sources"][0]["url"].as_str().unwrap();
        let archive = archive.strip_prefix(base.as_str()).unwrap();
        assert_eq!(response_headers(archive, &owner_auth).0, 200);
        let tag_api = format!("{refs}/tags/{tag}");
        if tag == "delete-rest" {
            assert_eq!(
                request(
                    &base,
                    &tag_api,
                    &["--header", &owner, "--request", "DELETE"]
                )
                .0,
                204
            );
        } else {
            checked(
                Command::new("git")
                    .current_dir(&git_directory)
                    .env("GIT_CONFIG_COUNT", "1")
                    .env("GIT_CONFIG_KEY_0", "http.extraHeader")
                    .env(
                        "GIT_CONFIG_VALUE_0",
                        format!("Authorization: Basic {basic}"),
                    )
                    .env("GIT_TERMINAL_PROMPT", "0")
                    .args([
                        "push",
                        &format!("{base}/team/tools/demo.git"),
                        &format!(":refs/tags/{tag}"),
                    ]),
            );
        }
        let release_api = format!("/api/v4{releases}/{tag}");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(8);
        loop {
            let status = request(&base, &release_api, &owner_auth).0;
            if status == 404 {
                break;
            }
            assert!(tag == "delete-git" && status == 200 && std::time::Instant::now() < deadline);
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        assert_eq!(request(&base, &tag_api, &owner_auth).0, 404);
        assert_eq!(response_headers(archive, &owner_auth).0, 404);
        assert_eq!(
            request(&base, &format!("{refs}/tags/old"), &owner_auth).0,
            200
        );
        assert_eq!(
            request(&base, &format!("{refs}/branches/{branch}"), &owner_auth).0,
            200
        );
        assert_redirect(
            &latest_page,
            &format!("{base}{prefix}/old"),
            &reader_session,
        );
    }

    let public = post(
        "/projects",
        json!({"name":"public","visibility":"public","initialize_with_readme":true}),
    );
    let public_page = "/owner/public/-/releases";
    assert_eq!(request(&base, &format!("{public_page}/new"), &[]).0, 404);
    assert_eq!(request(&base, public_page, &[]).0, 200);
    assert_eq!(
        request(&base, &format!("{public_page}/permalink/latest"), &[]).0,
        404
    );
    post(
        &format!("/projects/{}/releases", public["id"]),
        json!({
            "tag_name":"v1","ref":public["default_branch"],
            "assets":{"links":[{
                "name":"Public asset",
                "url":"https://example.invalid/release?x=1&y=2",
                "direct_asset_path":"/asset"
            }]}
        }),
    );
    let (status, html) = request(&base, &format!("{public_page}/v1"), &[]);
    assert_eq!(status, 200);
    assert!(html.contains("id=\"js-show-release-page\"") && html.contains("user-logged-out"));
    assert_redirect(
        &format!("{public_page}/permalink/latest"),
        &format!("{base}{public_page}/v1"),
        &[],
    );
    for suffix in ["", "/v1"] {
        let api = format!("/api/v4/projects/{}/releases{suffix}", public["id"]);
        assert_eq!(request(&base, &api, &[]).0, 200);
    }
    post("/projects", json!({"name":"empty","visibility":"public"}));
    for suffix in ["", "/v1", "/permalink/latest"] {
        let path = format!("/owner/empty/-/releases{suffix}");
        let (status, headers) = response_headers(&path, &[]);
        assert_eq!(status, 303);
        assert_eq!(
            response_header(&headers, "Location"),
            Some(format!("{base}/owner/empty").as_str())
        );
    }
    let link = "/owner/public/-/releases/v1/downloads/asset";
    let (status, headers) = response_headers(link, &[]);
    assert_eq!(status, 200, "{headers}");
    assert!(response_header(&headers, "Location").is_none());
    assert_eq!(
        response_header(&headers, "Cache-Control"),
        Some("private, no-store")
    );
    assert_eq!(
        response_header(&headers, "Referrer-Policy"),
        Some("no-referrer")
    );
    let (status, body) = request(&base, link, &[]);
    assert_eq!(status, 200);
    assert!(body.contains(r#"data-page="projects:releases:downloads""#));
    assert!(body.contains("js-super-sidebar") && body.contains("user-logged-out"));
    assert!(body.contains("<h2>You are being redirected away from GitCrab</h2>"));
    assert!(body.contains("Do not continue unless you trust the author and source."));
    assert!(
        body.contains("href=\"https://example.invalid/release?x=1&amp;y=2\" target=\"_blank\" rel=\"noopener noreferrer\"")
    );
    let public_id = public["id"].as_i64().unwrap();
    let public_project = format!("/projects/{public_id}");
    let archive_page = "/owner/public/-/archive/v1/public-v1.zip";
    let archive_commit = || {
        let (status, headers) = response_headers(archive_page, &["--head"]);
        assert_eq!(status, 200, "{headers}");
        response_header(&headers, "x-commit-id").unwrap().to_owned()
    };
    let original = archive_commit();
    post(
        &format!("{public_project}/repository/files/release-change.txt"),
        json!({"branch":public["default_branch"],"content":"New commit","commit_message":"Move tag target"}),
    );
    let tag_path = format!("/api/v4{public_project}/repository/tags/v1");
    assert_eq!(
        request(
            &base,
            &tag_path,
            &["--header", &owner, "--request", "DELETE"]
        )
        .0,
        204
    );
    assert_eq!(response_headers(archive_page, &["--head"]).0, 404);
    let moved = post(
        &format!("{public_project}/repository/tags"),
        json!({"tag_name":"v1","ref":public["default_branch"]}),
    );
    let moved_commit = moved["commit"]["id"].as_str().unwrap();
    assert_ne!(moved_commit, original);
    assert_eq!(archive_commit(), moved_commit);
    assert_eq!(
        request(&base, &format!("/api/v4{public_project}/releases/v1"), &[]).0,
        404
    );
    post(
        &format!("{public_project}/releases"),
        json!({"tag_name":"v1","name":"Replacement release"}),
    );
    write(
        &format!("{public_project}/releases/v1"),
        "DELETE",
        Value::Null,
        200,
    );
    assert_eq!(archive_commit(), moved_commit);
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl"]
fn project_overview_links_visible_releases_and_available_environments() {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let reader = auth_for(&db, "reader");
    let guest = auth_for(&db, "guest");
    let (_app, base) = serve(db.forge(), root.path());
    let post = |path: &str, data: Value| api(&base, path, &owner, "POST", Some(data), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"stats","visibility":"private","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let path = "/owner/stats";
    for (name, level) in [("reader", 20), ("guest", 10)] {
        post(
            &format!("{scope}/members"),
            json!({"username":name,"access_level":level}),
        );
    }
    let sidebar = |account: &tempfile::NamedTempFile| {
        let header = format!("@{}", account.path().display());
        let (status, html) = request(&base, path, &["-H", &header]);
        assert_eq!(status, 200);
        html.split_once(r#"data-testid="project-page-sidebar">"#)
            .unwrap()
            .1
            .split_once("</aside>")
            .unwrap()
            .0
            .to_owned()
    };
    let empty = sidebar(&owner);
    assert!(!empty.contains("/-/releases"));
    assert!(!empty.contains("/-/environments"));

    // The sidebar may time out before scheduling the initial measurement.
    // Request it once, then observe completion without queuing more work.
    post(&format!("{scope}/repository_size"), json!({}));
    let repo = super::wait_for(15, "the README measurement to settle", || {
        let result = checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            "SELECT u.project_id FROM project_repository_usage u JOIN public.forge_projects p ON p.id=u.project_id
             WHERE p.owner='owner' AND p.name='stats' AND u.commit_count=1
             AND NOT EXISTS (SELECT FROM project_repository_tasks t
                             WHERE t.project_id=u.project_id AND t.kind='measure')",
        ]));
        let id = std::str::from_utf8(&result).unwrap().trim();
        (!id.is_empty()).then(|| root.path().join("repos").join(format!("{id}.git")))
    });
    let publish = |tag: &str, expected: u16| {
        let header = format!("@{}", owner.path().display());
        let payload =
            json!({"tag_name":tag,"ref":project["default_branch"],"name":tag}).to_string();
        let (status, body) = request(
            &base,
            &format!("{scope}/releases"),
            &["-H", &header, "--json", &payload],
        );
        let result: Value = serde_json::from_str(&body).unwrap();
        let busy = result["message"] == "Repository is busy; retry";
        assert_eq!(
            status, expected,
            "POST release {tag}, repository busy={busy}"
        );
        assert_eq!(busy, expected == 409);
    };
    let create =
        |name: &str| post(&format!("{scope}/environments"), json!({"name":name}))["id"].clone();
    publish("v1", 201);
    let first = create("production");
    let one = sidebar(&reader);
    assert!(one.contains(r#"href="/owner/stats/-/releases""#));
    assert!(one.contains(r#"href="/owner/stats/-/environments""#));
    assert!(one.contains(r#"class="project-stat-value">1</strong> Release</a>"#));
    assert!(one.contains(r#"class="project-stat-value">1</strong> Environment</a>"#));
    let jar = root.path().join("reader.cookies");
    let jar = jar.to_str().unwrap();
    super::integration_commands::login(&db, &base, "reader", jar);
    for page in ["releases", "environments"] {
        let destination = format!("{path}/-/{page}");
        assert_eq!(
            request(&base, &destination, &["--cookie", jar]).0,
            200,
            "{page}"
        );
    }
    publish("v2", 201);
    let second = create("staging");
    let two = sidebar(&owner);
    assert!(two.contains(">2</strong> Releases</a>"));
    assert!(two.contains(">2</strong> Environments</a>"));
    assert!(two.find("#rocket-launch").unwrap() < two.find("#environment").unwrap());
    assert!(!sidebar(&guest).contains("project-stats"));

    // Hold the same lock as housekeeping. A busy repository must reject a
    // distinct release before creating a tag, without retrying the write.
    let lock = fs::File::open(repo).unwrap();
    lock.lock().unwrap();
    publish("busy", 409);
    drop(lock);
    let tag = format!("{scope}/repository/tags/busy");
    api(&base, &tag, &owner, "GET", None, 404);

    let stop = |id: &Value| {
        let row = api(
            &base,
            &format!("{scope}/environments/{id}/stop"),
            &owner,
            "POST",
            Some(json!({"force":true})),
            200,
        );
        assert_eq!(row["state"], "stopped");
    };
    stop(&first);
    assert!(sidebar(&reader).contains(">1</strong> Environment</a>"));
    stop(&second);
    assert!(!sidebar(&reader).contains("/-/environments"));
    create("preview");
    api(
        &base,
        &scope,
        &owner,
        "PUT",
        Some(
            json!({"releases_access_level":"disabled","builds_access_level":"disabled","public_jobs":false}),
        ),
        200,
    );
    for account in [&owner, &reader] {
        let disabled = sidebar(account);
        assert!(disabled.contains("project-stats"));
        assert!(!disabled.contains("/-/releases"));
        assert!(!disabled.contains("/-/environments"));
    }
}

fn with_releases(check: impl Fn(&str, &str, &tempfile::NamedTempFile, bool)) {
    use super::deploy_keys::{api, auth_for};

    let dir = tempfile::tempdir().expect("test repository");
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let outsider = auth_for(&db, "outsider");
    let (app, base) = serve(db.forge(), dir.path());
    let post = |path: &str, input| api(&base, path, &owner, "POST", Some(input), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"releases","visibility":"private","default_branch":"main","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    post(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Add guide",
            "actions":[{"action":"create","file_path":"guide","content":"new"}]
        }),
    );
    let list = format!("{scope}/releases");
    for (tag, branch) in [("v1.0", "main"), ("stable/v2.0", "topic")] {
        post(
            &list,
            json!({"tag_name":tag,"ref":branch,"description":"**Notes** for release"}),
        );
    }
    api(&base, &list, &outsider, "GET", None, 404);
    check(&base, &scope, &owner, false);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base, &scope, &owner, true);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn release_code_paths_follow_each_commit_and_escape_tag_names() {
    with_releases(|base, scope, owner, _| {
        let get = |url: &str| super::deploy_keys::api(base, url, owner, "GET", None, 200);
        let path = format!("{scope}/releases");
        let list = get(&path);
        let rows = list.as_array().expect("release list");
        assert_eq!(rows.len(), 2);
        for (tag, branch) in [("v1.0", "main"), ("stable/v2.0", "topic")] {
            let encoded = tag.replace('/', "%2F");
            let branch = get(&format!("{scope}/repository/branches/{branch}"));
            let sha = branch["commit"]["id"].as_str().expect("commit SHA");
            let detail = get(&format!("{path}/{encoded}"));
            for row in [
                rows.iter()
                    .find(|row| row["tag_name"] == tag)
                    .expect("listed tag"),
                &detail,
            ] {
                assert_eq!(row["commit"]["id"], sha);
                assert_eq!(
                    row["commit_path"],
                    format!("/owner/releases/-/commit/{sha}")
                );
                assert_eq!(row["tag_path"], format!("/owner/releases/-/tags/{encoded}"));
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn release_html_is_opt_in_and_tracks_edits_after_restart() {
    with_releases(|base, scope, owner, restarted| {
        use super::deploy_keys::api;
        let list = format!("{scope}/releases");
        let detail = format!("{list}/v1.0");
        let check = |raw: &str, html: &str| {
            for query in [
                "",
                "?include_html_description=false",
                "?include_html_description=true",
            ] {
                let releases = api(base, &format!("{list}{query}"), owner, "GET", None, 200);
                let item = api(base, &format!("{detail}{query}"), owner, "GET", None, 200);
                let row = releases
                    .as_array()
                    .expect("release list")
                    .iter()
                    .find(|row| row["tag_name"] == "v1.0")
                    .expect("release");
                for value in [row, &item] {
                    assert_eq!(value["description"], raw);
                    if query.ends_with("=true") {
                        assert!(
                            value["description_html"]
                                .as_str()
                                .is_some_and(|s| s.contains(html))
                        );
                    } else {
                        assert!(value.get("description_html").is_none());
                    }
                }
            }
        };
        if !restarted {
            check("**Notes** for release", "<strong>Notes</strong>");
            api(
                base,
                &detail,
                owner,
                "PUT",
                Some(json!({"description":"*Edited* notes"})),
                200,
            );
        }
        check("*Edited* notes", "<em>Edited</em>");
    });
}
