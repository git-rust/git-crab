use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::io::Write;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn pipeline_editor_respects_project_permissions_and_detects_stale_commits() {
    use super::{Api, GitAccount};
    let temp = tempfile::tempdir().expect("temporary pipeline repository");
    let root = temp.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let owner = Api::new(&base, &owner);
    let reader = Api::new(&base, &reader);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"build","initialize_with_readme":true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    owner.post(
        &format!("{scope}/members"),
        json!({"username":"reader","access_level":20}),
    );
    let editor = "/owner/build/-/ci/editor";
    let page = owner.expect("GET", editor, None, 200);
    assert!(
        page.contains("js-pipeline-editor")
            && page.contains("pages.projects.ci.pipeline_editor.show")
    );
    reader.expect("GET", editor, None, 403);
    let head = || owner.get(&format!("{scope}/repository/branches/main"))["commit"]["id"].clone();
    let graphql = |api: Api<'_>, query: &str, variables: Value| {
        let body = api.expect(
            "POST",
            "/api/graphql",
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        serde_json::from_str::<Value>(&body).expect("GraphQL response")
    };
    let tags = include_str!(
        "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/queries/runner_tags.query.graphql"
    );
    owner.post(
        "/api/v4/user/runners",
        json!({"runner_type":"project_type","project_id":project["id"],"tag_list":["verification"]}),
    );
    assert_eq!(
        graphql(owner, tags, json!({}))["data"]["runners"]["nodes"][0]["tagList"],
        json!(["verification"])
    );
    assert_eq!(
        graphql(reader, tags, json!({}))["data"]["runners"]["nodes"],
        json!([])
    );
    let content = "verify:\n  script: echo verified\n";
    let lint = |actor, yaml: &str, dry_run| {
        graphql(
            actor,
            include_str!(
                "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/mutations/ci_lint.mutation.graphql"
            ),
            json!({"projectPath":"owner/build","content":yaml,"ref":"main","dryRun":dry_run}),
        )
    };
    let template = include_str!(
        "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/queries/get_starter_template.query.graphql"
    );
    let starter = graphql(
        owner,
        template,
        json!({"projectPath":"owner/build", "templateName":"Getting-Started"}),
    );
    assert!(
        starter["data"]["project"]["ciTemplate"]["content"]
            .as_str()
            .is_some_and(|text| text.contains("script:"))
    );
    for dry_run in [false, true] {
        let valid = lint(owner, content, dry_run);
        let config = &valid["data"]["ciLint"]["config"];
        assert_eq!(config["status"], "VALID");
        assert_eq!(
            config["stages"][0]["groups"][0]["jobs"][0]["name"],
            "verify"
        );
    }
    assert_eq!(
        lint(owner, "verify: [", false)["data"]["ciLint"]["config"]["status"],
        "INVALID"
    );
    assert!(lint(reader, content, false)["errors"].is_array());
    let save = |api, action: &str, sha: &Value, file: &str, yaml: &str, branch: &str| {
        graphql(
            api,
            include_str!(
                "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/mutations/commit_ci_file.mutation.graphql"
            ),
            json!({"action":action,"projectPath":"owner/build","branch":branch,"startBranch":"main",
            "message":"Configure pipeline","filePath":file,"lastCommitId":sha,"content":yaml}),
        )
    };
    let latest_commit = include_str!(
        "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/queries/latest_commit_sha.query.graphql"
    );
    let original = graphql(
        owner,
        latest_commit,
        json!({"projectPath":"owner/build","ref":"main"}),
    )["data"]["project"]["repository"]["tree"]["lastCommit"]["sha"]
        .clone();
    assert_eq!(original, head());
    let file = ".gitlab-ci.yml";
    for (actor, name) in [(reader, file), (owner, "other.yml")] {
        let denied = save(actor, "CREATE", &original, name, content, "main");
        assert!(denied["errors"].is_array());
        assert!(denied["data"]["commitCreate"]["commit"].is_null());
        assert_eq!(head(), original);
    }
    let created = save(owner, "CREATE", &original, file, content, "main");
    let current = head();
    assert_ne!(current, original);
    assert_eq!(created["data"]["commitCreate"]["commit"]["sha"], current);
    let stale = save(owner, "UPDATE", &original, file, "stale", "main");
    assert!(stale["errors"].is_array());
    assert!(stale["data"]["commitCreate"]["commit"].is_null());
    assert_eq!(head(), current);
    let changed = save(
        owner,
        "UPDATE",
        &current,
        file,
        "test: {script: echo changed}",
        "main",
    );
    assert_ne!(head(), current);
    assert_eq!(changed["data"]["commitCreate"]["commit"]["sha"], head());
    let latest = head();
    let proposed = save(owner, "UPDATE", &latest, file, content, "fix/ci");
    assert!(proposed["data"]["commitCreate"]["commit"]["sha"].is_string());
    assert_eq!(head(), latest);
    let read = graphql(
        owner,
        include_str!(
            "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/queries/blob_content.query.graphql"
        ),
        json!({"projectPath":"owner/build","path":file,"ref":"fix/ci"}),
    );
    assert_eq!(
        read["data"]["project"]["repository"]["blobs"]["nodes"][0]["rawBlob"],
        content
    );
    let pipeline = graphql(
        owner,
        include_str!(
            "../../frontend/vendor/gitlab/ci/pipeline_editor/graphql/queries/get_pipeline_iid.query.graphql"
        ),
        json!({"fullPath":"owner/build","sha":original}),
    );
    assert!(pipeline.get("errors").is_none());
    assert!(pipeline["data"]["project"]["pipeline"].is_null());
    owner.put(&scope, json!({"builds_access_level":"disabled"}));
    assert!(save(owner, "UPDATE", &latest, file, content, "main")["errors"].is_array());
    assert_eq!(head(), latest);
    owner.expect("GET", editor, None, 403);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_blobs_report_text_paths_and_lfs_metadata_with_code_access() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let bytes = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&bytes).unwrap().trim();
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Bearer {token}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument)
    };
    let (_owner_headers, owner) = account("owner");
    let (_visitor_headers, visitor) = account("visitor");
    let (_app, base) = serve(postgres.forge(), root);
    let post = |path: &str, data: Value| {
        let (status, body) = request(
            &base,
            &format!("/api/v4{path}"),
            &["-H", &owner, "--json", &data.to_string()],
        );
        assert_eq!(status, 201, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let create = |name, visibility| {
        post(
            "/projects",
            json!({"name":name, "visibility":visibility, "default_branch":"main",
                   "initialize_with_readme":false}),
        )
    };
    let public = create("public-blobs", "public");
    let private = create("private-blobs", "private");
    let readme = "# Blob fixture\n\nOrdinary repository text.\n";
    let write = |project: &Value, file: &str, content: &str| {
        post(
            &format!("/projects/{}/repository/files/{file}", project["id"]),
            json!({"branch":"main", "commit_message":"Add blob fixture", "content":content}),
        )
    };
    write(&public, "README.md", readme);
    post(
        &format!("/projects/{}/repository/files/tool.sh", public["id"]),
        json!({"branch":"main", "commit_message":"Add executable fixture",
               "content":"#!/bin/sh\ntrue\n", "execute_filemode":true}),
    );
    write(
        &public,
        ".gitattributes",
        "*.bin filter=lfs diff=lfs merge=lfs -text\n",
    );
    write(&public, "asset.bin", &"x".repeat(3333));
    write(&private, "README.md", "Private blob fixture\n");
    let graphql = |actor: Option<&str>, project: &Value| {
        let query = json!({
            "query": "query($path: ID!) {
                project(fullPath: $path) {
                    repository {
                        __typename empty rootRef
                        branch: blobs(paths: [\"README.md\", \"missing.md\", \"README.md\"],
                                      ref: \"main\", refType: HEADS) {
                            __typename
                            nodes { __typename id oid mode name path size rawSize webPath rawPath rawTextBlob historyPath permalinkPath }
                        }
                        defaultRef: blobs(paths: [\"README.md\"]) {
                            nodes { id webPath rawPath }
                        }
                        executable: blobs(paths: [\"tool.sh\"], ref: \"main\") {
                            nodes { mode }
                        }
                        storage: blobs(paths: [\"README.md\", \"asset.bin\"], ref: \"main\") {
                            nodes { path size rawSize storedExternally externalStorage }
                        }
                    }
                }
            }",
            "variables":{"path":project["path_with_namespace"]},
        })
        .to_string();
        let mut options = vec!["--json", &query];
        if let Some(actor) = actor {
            options.extend(["-H", actor]);
        }
        let (status, body) = request(&base, "/api/graphql", &options);
        assert_eq!(status, 200, "{body}");
        let response: Value = serde_json::from_str(&body).unwrap();
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["project"].clone()
    };

    let (status, body) = request(
        &base,
        &format!(
            "/api/v4/projects/{}/repository/files/README.md?ref=main",
            public["id"]
        ),
        &[],
    );
    assert_eq!(status, 200, "{body}");
    let file: Value = serde_json::from_str(&body).unwrap();
    let blob_id = format!("gid://gitlab/Blob/{}", file["blob_id"].as_str().unwrap());
    let base_path = public["path_with_namespace"].as_str().unwrap();
    let web = format!("/{base_path}/-/blob/main/README.md");
    let raw = format!("/{base_path}/-/raw/main/README.md");
    let readme_size = readme.len().to_string();
    let history = format!("/{base_path}/-/commits/main/README.md?ref_type=heads");
    let commit = file["commit_id"].as_str().unwrap();
    let permalink = format!("/{base_path}/-/blob/{commit}/README.md");
    assert_ne!(file["commit_id"], file["last_commit_id"]);

    let result = graphql(None, &public);
    let repository = &result["repository"];
    assert_eq!(repository["__typename"], "Repository");
    assert_eq!(repository["empty"], false);
    assert_eq!(repository["rootRef"], "main");
    assert_eq!(
        repository["branch"]["__typename"],
        "RepositoryBlobConnection"
    );
    let expected = json!({
        "__typename":"RepositoryBlob", "id":blob_id, "oid":file["blob_id"], "mode":"100644",
        "name":"README.md", "path":"README.md", "historyPath":history, "permalinkPath":permalink,
        "size":readme_size, "rawSize":readme_size,
        "webPath":format!("{web}?ref_type=heads"), "rawPath":format!("{raw}?ref_type=heads"),
        "rawTextBlob":readme,
    });
    assert_eq!(repository["branch"]["nodes"], json!([expected, expected]));
    assert_eq!(
        repository["executable"]["nodes"],
        json!([{"mode":"100755"}])
    );
    let (status, body) = request(&base, &history, &[]);
    assert_eq!(status, 200);
    assert!(body.contains("js-commit-list"));
    let (status, body) = request(&base, &permalink, &[]);
    assert_eq!(status, 200);
    assert!(body.contains(commit) && body.contains("README.md"));
    assert_eq!(
        repository["defaultRef"]["nodes"],
        json!([{"id":blob_id, "webPath":web, "rawPath":raw}])
    );
    assert_eq!(
        repository["storage"]["nodes"],
        json!([
            {"path":"README.md", "size":readme_size, "rawSize":readme_size,
             "storedExternally":null, "externalStorage":null},
            {"path":"asset.bin", "size":"129", "rawSize":"3333",
             "storedExternally":true, "externalStorage":"lfs"},
        ])
    );

    assert_eq!(graphql(None, &private), Value::Null);
    assert_eq!(graphql(Some(&visitor), &private), Value::Null);
    let private_result = graphql(Some(&owner), &private);
    assert_eq!(
        private_result["repository"]["branch"]["nodes"][0]["rawTextBlob"],
        "Private blob fixture\n"
    );

    let query = |actor: Option<&str>, document: &str, variables: Value| {
        let payload = json!({"query":document, "variables":variables}).to_string();
        let mut options = vec!["--json", &payload];
        if let Some(actor) = actor {
            options.extend(["-H", actor]);
        }
        let (status, body) = request(&base, "/api/graphql", &options);
        assert_eq!(status, 200, "{body}");
        let response: Value = serde_json::from_str(&body).unwrap();
        assert!(response.get("errors").is_none(), "{response}");
        response["data"].clone()
    };
    let project_info = |actor: Option<&str>, project: &Value| {
        query(
            actor,
            "query getProjectInfo($projectPath: ID!) {
                project(fullPath: $projectPath) {
                    id
                    userPermissions { __typename pushCode downloadCode createMergeRequestIn forkProject }
                    repository { rootRef }
                }
            }",
            json!({"projectPath":project["path_with_namespace"]}),
        )["project"]
            .clone()
    };
    let permissions = |push, download, merge_request, fork| {
        json!({"__typename":"ProjectPermissions", "pushCode":push, "downloadCode":download,
               "createMergeRequestIn":merge_request, "forkProject":fork})
    };
    let stock_blob_info = include_str!(
        "../../frontend/vendor/gitlab/app/graphql/queries/repository/blob_info.query.graphql"
    );
    let stock_readme = |actor: Option<&str>, project: &Value| {
        query(
            actor,
            stock_blob_info,
            json!({"projectPath": project["path_with_namespace"], "filePath":["README.md"],
                   "ref":"main", "refType":"HEADS", "shouldFetchRawText":true}),
        )["project"]["repository"]["blobs"]["nodes"][0]
            .clone()
    };
    let anonymous_readme = stock_readme(None, &public);
    assert_eq!(anonymous_readme["rawTextBlob"], readme);
    assert_eq!(anonymous_readme["language"], "markdown");
    assert_eq!(anonymous_readme["simpleViewer"]["fileType"], "text");
    assert_eq!(anonymous_readme["richViewer"]["fileType"], "markup");
    assert_eq!(
        anonymous_readme["projectBlobPathRoot"],
        format!("/{base_path}/-/blob/main")
    );
    assert_eq!(anonymous_readme["canModifyBlob"], false);
    assert_eq!(anonymous_readme["canCurrentUserPushToBranch"], false);
    assert_eq!(stock_readme(Some(&visitor), &private), Value::Null);
    let private_readme = stock_readme(Some(&owner), &private);
    assert_eq!(private_readme["canModifyBlob"], true);
    assert_eq!(private_readme["canCurrentUserPushToBranch"], true);

    let public_anon = project_info(None, &public);
    assert_eq!(public_anon["repository"], json!({"rootRef":"main"}));
    assert_eq!(
        public_anon["userPermissions"],
        permissions(false, true, false, false)
    );
    assert_eq!(
        project_info(Some(&visitor), &public)["userPermissions"],
        permissions(false, true, true, true),
    );
    assert_eq!(project_info(Some(&visitor), &private), Value::Null);
    let private_owner = project_info(Some(&owner), &private);
    assert_eq!(private_owner["repository"], json!({"rootRef":"main"}));
    assert_eq!(
        private_owner["userPermissions"],
        permissions(true, true, true, true)
    );

    let (status, body) = request(&base, "/api/v4/user", &["-H", &visitor]);
    assert_eq!(status, 200, "{body}");
    let visitor_id = serde_json::from_str::<Value>(&body).unwrap()["id"].clone();
    let private_api = format!("/projects/{}", private["id"]);
    post(
        &format!("{private_api}/members"),
        json!({"user_id":visitor_id, "access_level":20}),
    );
    assert_eq!(
        project_info(Some(&visitor), &private)["userPermissions"],
        permissions(false, true, true, true),
    );
    let (status, body) = request(
        &base,
        &format!("/api/v4{private_api}/archive"),
        &["-H", &owner, "-X", "POST"],
    );
    assert_eq!(status, 201, "{body}");
    let archived_readme = stock_readme(Some(&owner), &private);
    assert_eq!(archived_readme["archived"], true);
    assert_eq!(archived_readme["canModifyBlob"], false);
    assert_eq!(archived_readme["canCurrentUserPushToBranch"], false);
    for actor in [&owner, &visitor] {
        assert_eq!(
            project_info(Some(actor), &private)["userPermissions"],
            permissions(false, true, false, true),
        );
    }

    let app_info = "query getApplicationInfo { gitpodEnabled }";
    let gitpod_info = "query getUserGitpodInfo {
        currentUser { id gitpodEnabled preferencesGitpodPath profileEnableGitpodPath }
    }";
    assert_eq!(
        query(None, app_info, json!({})),
        json!({"gitpodEnabled":false})
    );
    assert_eq!(
        query(None, gitpod_info, json!({})),
        json!({"currentUser":null})
    );
    let user = query(Some(&visitor), gitpod_info, json!({}));
    assert_eq!(
        user["currentUser"],
        json!({"id":format!("gid://gitlab/User/{visitor_id}"), "gitpodEnabled":false,
               "preferencesGitpodPath":null, "profileEnableGitpodPath":null}),
    );
}
