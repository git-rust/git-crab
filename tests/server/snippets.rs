use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
    str,
};

fn git(root: &Path) -> Command {
    let mut command = Command::new("git");
    command
        .env("GIT_CONFIG_GLOBAL", root)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("NO_PROXY", "127.0.0.1")
        .env("no_proxy", "127.0.0.1");
    command
}

fn sql(postgres: &Postgres, statement: &str) -> String {
    String::from_utf8(checked(Command::new("psql").args([
        "--no-psqlrc",
        "--tuples-only",
        "--no-align",
        "--set=ON_ERROR_STOP=1",
        "--dbname",
        postgres.dsn.as_str(),
        "--command",
        statement,
    ])))
    .unwrap()
    .trim()
    .to_owned()
}

fn credential(postgres: &Postgres, root: &Path, user: &str) -> (String, PathBuf) {
    let token = String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
    let credential = format!("{user}:{}", token.trim());
    let header_file = root.join(format!("{user}.header"));
    fs::write(
        &header_file,
        format!("Authorization: Bearer {}\n", token.trim()),
    )
    .unwrap();
    let git_file = root.join(format!("{user}.gitconfig"));
    fs::write(
        &git_file,
        format!(
            "[http]\n    extraHeader = Authorization: Basic {}\n",
            STANDARD.encode(credential)
        ),
    )
    .unwrap();
    (format!("@{}", header_file.display()), git_file)
}

fn snippet_content(
    base: &str,
    actor: Option<&str>,
    id: &str,
    project_id: Option<i64>,
    paths: &[&str],
    rich: bool,
) -> Value {
    // Replay the original GitLab FOSS query unchanged, including its type names and directives.
    let query = include_str!(
        "../../tools/frontend/vendor/gitlab/app/graphql/queries/snippet/snippet_blob_content.query.graphql"
    );
    snippet_query(
        base,
        actor,
        id,
        project_id,
        query,
        json!({"paths": paths, "rich": rich}),
    )
}

fn snippet_metadata(base: &str, actor: Option<&str>, id: &str, project_id: Option<i64>) -> Value {
    // Core fields of GitLab FOSS 1d622ae's app/graphql/queries/snippet/snippet.query.graphql.
    let query = "query SnippetMetadata($ids: [SnippetID!], $projectId: ProjectID) {
        snippets(ids: $ids, projectId: $projectId) {
          nodes { id title description visibilityLevel webUrl httpUrlToRepo }
        }
      }";
    snippet_query(base, actor, id, project_id, query, json!({}))["nodes"].clone()
}

fn snippet_query(
    base: &str,
    actor: Option<&str>,
    id: &str,
    project_id: Option<i64>,
    query: &str,
    mut variables: Value,
) -> Value {
    variables["ids"] = json!([id]);
    variables["projectId"] =
        json!(project_id.map(|number| format!("gid://gitlab/Project/{number}")));
    let payload = json!({"query": query, "variables": variables}).to_string();
    let mut args = vec!["--json", payload.as_str()];
    if let Some(actor) = actor {
        args.extend(["--header", actor]);
    }
    let (status, body) = request(base, "/api/graphql", &args);
    assert_eq!(status, 200, "{body}");
    let response: Value = serde_json::from_str(&body).unwrap();
    assert!(response["errors"].is_null(), "{response}");
    response["data"]["snippets"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn personal_snippet_versions_and_permissions_survive_restore() {
    let root = tempfile::Builder::new()
        .prefix("forge-snippet-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let (owner, owner_git) = credential(&postgres, root.path(), "owner");
    let (peer, peer_git) = credential(&postgres, root.path(), "peer");
    let (namespace, _) = credential(&postgres, root.path(), "snippets");
    let anonymous = root.path().join("anonymous.gitconfig");
    fs::write(&anonymous, "").unwrap();
    let (app, base) = serve(postgres.forge(), root.path());
    let write = |path: &str, credential: &str, method: &str, payload: Value| {
        request(
            &base,
            path,
            &[
                "--header",
                credential,
                "--request",
                method,
                "--json",
                &payload.to_string(),
            ],
        )
    };

    let input = json!({
        "title":"One file", "files":[{"file_path":"lib/demo.txt","content":"first\n"}]
    });
    sql(
        &postgres,
        "CREATE FUNCTION deny_snippet_fixture() RETURNS trigger LANGUAGE plpgsql
             AS $$ BEGIN RAISE EXCEPTION 'fixture commit rejected'; END; $$;
             CREATE CONSTRAINT TRIGGER deny_snippet_fixture AFTER INSERT ON snippets
             DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION deny_snippet_fixture();",
    );
    assert_eq!(
        write("/api/v4/snippets", &owner, "POST", input.clone()).0,
        500
    );
    let rejected = sql(&postgres, "SELECT last_value FROM snippets_id_seq");
    assert_eq!(
        request(&base, &format!("/api/v4/snippets/{rejected}"), &[]).0,
        404
    );
    assert_eq!(sql(&postgres, "SELECT count(*) FROM snippets"), "0");
    let orphan = fs::read_dir(root.path().join("repos"))
        .unwrap()
        .filter_map(Result::ok)
        .find(|entry| entry.path().extension().is_some_and(|ext| ext == "git"))
        .unwrap()
        .file_name();
    sql(
        &postgres,
        "DROP TRIGGER deny_snippet_fixture ON snippets; DROP FUNCTION deny_snippet_fixture();",
    );

    let (status, body) = write("/api/v4/snippets", &owner, "POST", input);
    assert_eq!(status, 201, "{body}");
    let created: Value = serde_json::from_str(&body).unwrap();
    let id = created["id"].as_i64().unwrap();
    let gid = format!("gid://gitlab/PersonalSnippet/{id}");
    let metadata = json!([{
        "id": gid,
        "title": "One file",
        "description": null,
        "visibilityLevel": "internal",
        "webUrl": format!("{base}/-/snippets/{id}"),
        "httpUrlToRepo": format!("{base}/snippets/{id}.git")
    }]);
    assert_eq!(snippet_metadata(&base, Some(&owner), &gid, None), metadata);
    assert_eq!(snippet_metadata(&base, Some(&peer), &gid, None), metadata);
    assert_eq!(snippet_metadata(&base, None, &gid, None), json!([]));
    let path = "lib/demo.txt";
    let resolved = snippet_content(&base, Some(&owner), &gid, None, &[path], false);
    assert_eq!(resolved["__typename"], "SnippetConnection");
    assert_eq!(resolved["nodes"][0]["id"], gid);
    assert_eq!(
        resolved["nodes"][0]["blobs"]["nodes"][0],
        json!({
            "__typename": "SnippetBlob",
            "path": path,
            "plainData": "<span id=\"LC1\" class=\"line\" data-lang=\"plaintext\">first</span>"
        })
    );
    assert_eq!(
        resolved["nodes"][0]["blobs"]["hasUnretrievableBlobs"],
        false
    );
    let rich = snippet_content(&base, Some(&owner), &gid, None, &[path], true);
    assert_eq!(
        rich["nodes"][0]["blobs"]["nodes"][0].get("richData"),
        Some(&Value::Null)
    );
    assert!(
        rich["nodes"][0]["blobs"]["nodes"][0]
            .get("plainData")
            .is_none()
    );
    let missing = snippet_content(&base, Some(&owner), &gid, None, &["missing.txt"], false);
    assert_eq!(missing["nodes"][0]["blobs"]["nodes"], json!([]));
    assert_eq!(missing["nodes"][0]["blobs"]["hasUnretrievableBlobs"], true);
    assert_eq!(
        snippet_content(&base, Some(&peer), &gid, None, &[path], false),
        resolved
    );
    assert_eq!(
        snippet_content(&base, None, &gid, None, &[path], false)["nodes"],
        json!([])
    );
    let wrong_model = format!("gid://gitlab/ProjectSnippet/{id}");
    assert_eq!(
        snippet_content(&base, Some(&owner), &wrong_model, None, &[path], false)["nodes"],
        json!([])
    );

    assert_eq!(created["author"]["username"], "owner");
    assert_eq!(created["project_id"], Value::Null);
    assert_eq!(created["visibility"], "internal");
    let api = format!("/api/v4/snippets/{id}");
    let raw = format!("/-/snippets/{id}/raw");
    let git_path = format!("/snippets/{id}.git");
    assert_eq!(created["http_url_to_repo"], format!("{base}{git_path}"));
    assert_eq!(
        created["files"][0]["raw_url"],
        format!("{base}{raw}/main/lib/demo.txt")
    );
    assert_eq!(
        write(&api, &owner, "PUT", json!({"visibility":"private"})).0,
        200
    );
    assert_eq!(request(&base, &api, &[]).0, 404);
    assert_eq!(request(&base, &raw, &[]).0, 302);
    assert_eq!(request(&base, &raw, &["--header", &peer]).0, 404);
    assert_eq!(
        request(&base, &raw, &["--header", &owner]),
        (200, "first\n".into())
    );
    assert_eq!(
        write(&api, &peer, "PUT", json!({"title":"Other account"})).0,
        404
    );
    let remote = format!("{base}{git_path}");
    for credentials in [&anonymous, &peer_git] {
        assert!(
            !git(credentials)
                .args(["ls-remote", &remote])
                .output()
                .unwrap()
                .status
                .success()
        );
    }
    let checkout = root.path().join("first");
    checked(
        git(&owner_git)
            .args(["clone", "--quiet", &remote])
            .arg(&checkout),
    );
    assert_eq!(
        fs::read_to_string(checkout.join("lib/demo.txt")).unwrap(),
        "first\n"
    );
    let first = String::from_utf8(checked(
        git(&anonymous)
            .arg("-C")
            .arg(&checkout)
            .args(["rev-parse", "HEAD"]),
    ))
    .unwrap();
    let first = first.trim();

    let (status, body) = write(
        &api,
        &owner,
        "PUT",
        json!({
            "visibility":"internal", "files":[{"action":"move","previous_path":"lib/demo.txt","file_path":"moved.txt","content":"second\n"}],
        }),
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(request(&base, &raw, &[]).0, 302);
    assert_eq!(
        request(&base, &raw, &["--header", &peer]),
        (200, "second\n".into())
    );
    let old_raw = format!("{api}/files/{first}/lib%2Fdemo.txt/raw");
    assert_eq!(
        request(&base, &old_raw, &["--header", &peer]),
        (200, "first\n".into())
    );
    assert_eq!(
        request(
            &base,
            &format!("{raw}/main/lib/demo.txt"),
            &["--header", &peer]
        )
        .0,
        404
    );
    assert_eq!(
        request(
            &base,
            &format!("{raw}/main/moved.txt"),
            &["--header", &peer]
        ),
        (200, "second\n".into())
    );

    let (status, headers) = request(
        &base,
        &format!("/snippets/{id}/raw/main/moved.txt"),
        &["--dump-header", "-", "--output", "/dev/null"],
    );
    assert_eq!(status, 301);
    assert!(headers.lines().any(|line| line.eq_ignore_ascii_case(
        &format!("location: {base}{raw}/main/moved.txt")
    )));
    let repo_id = sql(
        &postgres,
        &format!("SELECT repo_id FROM snippets WHERE id={id}"),
    );
    let snippet = root.path().join("repos").join(format!("{repo_id}.git"));
    let object = |reference: &str| {
        String::from_utf8(checked(
            git(&anonymous)
                .arg("--git-dir")
                .arg(&snippet)
                .args(["rev-parse", reference]),
        ))
        .unwrap()
    };
    let second = object("refs/forge/snippet-prepared");
    let second = second.trim();
    assert_ne!(second, first);
    assert_eq!(object("refs/heads/main").trim(), first);
    assert_eq!(
        write(&api, &owner, "PUT", json!({"visibility":"public"})).0,
        200
    );
    assert_eq!(request(&base, &raw, &[]), (200, "second\n".into()));

    let (status, body) = write(
        "/api/v4/projects",
        &namespace,
        "POST",
        json!({
            "name":"tools","visibility":"public","initialize_with_readme":true
        }),
    );
    assert_eq!(status, 201, "{body}");
    let tools = root.path().join("tools");
    checked(
        git(&anonymous)
            .args(["clone", "--quiet", &format!("{base}/snippets/tools.git")])
            .arg(&tools),
    );
    assert!(tools.join("README.md").is_file());

    drop(app);
    let backup = root.path().join("backup");
    checked(
        postgres
            .forge()
            .args(["backup", "--repos"])
            .arg(root.path().join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    checked(
        postgres
            .forge()
            .args(["verify-backup", "--git-fsck", "--source"])
            .arg(&backup),
    );

    assert!(!backup.join("repositories").join(orphan).exists());

    let target = root.path().join("dst");
    fs::create_dir(&target).unwrap();
    let restored = Postgres::start(&target);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(target.join("repos")),
    );
    let (_restored_app, restored_base) = serve(restored.forge(), &target);
    assert_eq!(request(&restored_base, &raw, &[]), (200, "second\n".into()));
    assert_eq!(
        request(&restored_base, &old_raw, &[]),
        (200, "first\n".into())
    );
    let remote = format!("{restored_base}{git_path}");
    let checkout = target.join("clone");
    checked(
        git(&anonymous)
            .args(["clone", "--quiet", &remote])
            .arg(&checkout),
    );
    assert!(!checkout.join("lib/demo.txt").exists());
    assert_eq!(
        fs::read_to_string(checkout.join("moved.txt")).unwrap(),
        "second\n"
    );
    for (revision, expected) in [("HEAD", second), ("HEAD^", first)] {
        let sha = checked(
            git(&anonymous)
                .arg("-C")
                .arg(&checkout)
                .args(["rev-parse", revision]),
        );
        assert_eq!(String::from_utf8(sha).unwrap().trim(), expected);
    }
    let refs = checked(git(&anonymous).args(["ls-remote", "--refs", &remote]));
    assert_eq!(
        String::from_utf8(refs).unwrap(),
        format!("{second}\trefs/heads/main\n")
    );
    let (status, body) = request(&restored_base, &api, &[]);
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["visibility"],
        "public"
    );
    assert_eq!(
        request(
            &restored_base,
            &api,
            &[
                "--header",
                &owner,
                "--request",
                "PUT",
                "--json",
                r#"{"visibility":"private"}"#
            ]
        )
        .0,
        200,
    );
    assert_eq!(request(&restored_base, &raw, &[]).0, 302);
    assert!(
        !git(&peer_git)
            .args(["ls-remote", &remote])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert!(
        git(&owner_git)
            .args(["ls-remote", &remote])
            .output()
            .unwrap()
            .status
            .success()
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn personal_snippet_batches_lists_and_deletion_use_the_same_permissions() {
    let root = tempfile::Builder::new()
        .prefix("snippet-api-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let (owner, owner_git) = credential(&postgres, root.path(), "owner");
    let (peer, peer_git) = credential(&postgres, root.path(), "peer");
    let (app, base) = serve(postgres.forge(), root.path());
    let write = |path: &str, credential: &str, method: &str, payload: Value| {
        request(
            &base,
            path,
            &[
                "--header",
                credential,
                "--request",
                method,
                "--json",
                &payload.to_string(),
            ],
        )
    };
    let create = |credential: &str, body: Value| {
        let (code, body) = write("/api/v4/snippets", credential, "POST", body);
        assert_eq!(code, 201, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let list = |path: &str, auth: &str| {
        let (code, body) = request(&base, path, &["--header", auth]);
        assert_eq!(code, 200, "{body}");
        serde_json::from_str::<Vec<Value>>(&body)
            .unwrap()
            .into_iter()
            .map(|value| value["id"].as_i64().unwrap())
            .collect::<Vec<_>>()
    };
    let public = create(
        &owner,
        json!({
            "title":"Files", "visibility":"private",
            "files":[
                {"file_path":"remove.txt","content":"Remove me\n"},
                {"file_path":"keep.txt","content":"Original\n"},
                {"file_path":"old.txt","content":"Moved verbatim\n"},
            ],
        }),
    );
    let gid = format!("gid://gitlab/PersonalSnippet/{}", public["id"]);
    let ordered = snippet_content(
        &base,
        Some(&owner),
        &gid,
        None,
        &["remove.txt", "keep.txt", "missing.txt", "remove.txt"],
        false,
    );
    let blobs = &ordered["nodes"][0]["blobs"];
    assert_eq!(blobs["hasUnretrievableBlobs"], true);
    let paths: Vec<_> = blobs["nodes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|n| n["path"].as_str().unwrap())
        .collect();
    assert_eq!(paths, ["remove.txt", "keep.txt", "remove.txt"]);
    let repeated = snippet_content(
        &base,
        Some(&owner),
        &gid,
        None,
        &["keep.txt", "keep.txt"],
        false,
    );
    let blobs = &repeated["nodes"][0]["blobs"];
    assert_eq!(blobs["hasUnretrievableBlobs"], true);
    assert_eq!(blobs["nodes"].as_array().unwrap().len(), 2);
    assert_eq!(blobs["nodes"][0], blobs["nodes"][1]);
    assert_eq!(
        public["files"]
            .as_array()
            .unwrap()
            .iter()
            .map(|file| file["path"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["keep.txt", "old.txt", "remove.txt"]
    );
    let id = public["id"].as_i64().unwrap();
    let path = format!("/api/v4/snippets/{id}");
    let remote = public["http_url_to_repo"].as_str().unwrap();
    let first = root.path().join("first");
    checked(
        git(&owner_git)
            .args(["clone", "--quiet", remote])
            .arg(&first),
    );
    let old = checked(
        git(&owner_git)
            .arg("-C")
            .arg(&first)
            .args(["rev-parse", "HEAD"]),
    );
    let old = str::from_utf8(&old).unwrap().trim();

    let (code, body) = write(
        &path,
        &owner,
        "PUT",
        json!({
            "visibility":"public", "files":[
                {"action":"create","content":"Default file\n"},
                {"action":"update","file_path":"keep.txt","content":"Edited\n"},
                {"action":"move","previous_path":"old.txt","file_path":"lib/moved.txt"},
                {"action":"delete","file_path":"remove.txt"},
            ],
        }),
    );
    assert_eq!(code, 200, "{body}");
    let edited: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(edited["visibility"], "public");
    assert_eq!(edited["file_name"], "keep.txt");
    assert_eq!(edited["files"].as_array().unwrap().len(), 3);
    assert_eq!(
        request(&base, &format!("{path}/files/{old}/remove.txt/raw"), &[]),
        (200, "Remove me\n".into())
    );
    assert_eq!(
        request(&base, &format!("{path}/files/main/remove.txt/raw"), &[]).0,
        404
    );
    assert_eq!(
        request(&base, &format!("{path}/raw"), &[]),
        (200, "Edited\n".into())
    );

    let checkout = root.path().join("current");
    checked(
        git(&peer_git)
            .args(["clone", "--quiet", remote])
            .arg(&checkout),
    );
    assert_eq!(
        fs::read_to_string(checkout.join("lib/moved.txt")).unwrap(),
        "Moved verbatim\n"
    );
    assert_eq!(
        fs::read_to_string(checkout.join("snippetfile1.txt")).unwrap(),
        "Default file\n"
    );
    assert!(!checkout.join("old.txt").exists());
    assert_eq!(
        str::from_utf8(&checked(
            git(&peer_git)
                .arg("-C")
                .arg(&checkout)
                .args(["rev-parse", "HEAD^"])
        ))
        .unwrap()
        .trim(),
        old
    );
    let head = checked(git(&peer_git).args(["ls-remote", "--refs", remote]));
    for invalid in [
        json!({"file_name":"legacy.txt"}),
        json!({"visibility":"private","files":[
            {"action":"create","file_path":"rollback.txt","content":"Staged"},
            {"action":"move","previous_path":"missing.txt","file_path":"unexpected.txt"}
        ]}),
    ] {
        assert_eq!(write(&path, &owner, "PUT", invalid).0, 400);
    }
    assert_eq!(
        checked(git(&peer_git).args(["ls-remote", "--refs", remote])),
        head
    );
    assert_eq!(
        request(&base, &format!("{path}/files/main/rollback.txt/raw"), &[]).0,
        404
    );
    assert_eq!(
        request(&base, &format!("{path}/raw"), &[]),
        (200, "Edited\n".into())
    );
    let excessive = (0..11)
        .map(|id| json!({"file_path":format!("limit-{id}.txt"),"content":"sample"}))
        .collect::<Vec<_>>();
    assert_eq!(
        write(
            "/api/v4/snippets",
            &owner,
            "POST",
            json!({"title":"Too many","files":excessive})
        )
        .0,
        400
    );

    let (code, body) = request(
        &base,
        "/api/v4/snippets",
        &[
            "--header",
            &owner,
            "--data-urlencode",
            "title=Own",
            "--data-urlencode",
            "visibility=private",
            "--data-urlencode",
            "file_name=one.txt",
            "--data-urlencode",
            "content=one",
        ],
    );
    assert_eq!(code, 201, "{body}");
    let own = serde_json::from_str::<Value>(&body).unwrap()["id"]
        .as_i64()
        .unwrap();
    let other = create(
        &peer,
        json!({"title":"Other","file_name":"two.txt","content":"two"}),
    )["id"]
        .as_i64()
        .unwrap();
    for route in [
        "/api/v4/snippets",
        "/api/v4/snippets/public",
        "/api/v4/snippets/all",
    ] {
        assert_eq!(request(&base, route, &[]).0, 401);
    }
    assert_eq!(list("/api/v4/snippets?per_page=1&page=2", &owner), [id]);
    assert_eq!(list("/api/v4/snippets", &owner), [own, id]);
    assert_eq!(list("/api/v4/snippets", &peer), [other]);
    assert_eq!(list("/api/v4/snippets/public", &peer), [id]);
    assert_eq!(list("/api/v4/snippets/all", &peer), [other, id]);
    assert!(
        list(
            "/api/v4/snippets/all?created_before=2000-01-01T00:00:00Z",
            &peer
        )
        .is_empty()
    );
    assert_eq!(
        list(
            "/api/v4/snippets/all?created_after=2000-01-01T00:00:00Z",
            &owner
        ),
        [other, own, id]
    );
    let (code, headers) = request(
        &base,
        "/api/v4/snippets?per_page=1",
        &[
            "--header",
            &owner,
            "--dump-header",
            "-",
            "--output",
            "/dev/null",
        ],
    );
    assert_eq!(code, 200);
    assert!(
        headers
            .lines()
            .any(|header| header.eq_ignore_ascii_case("x-total: 2"))
    );

    assert_eq!(
        request(&base, &path, &["--header", &peer, "--request", "DELETE"]).0,
        404
    );
    assert_eq!(
        request(
            &base,
            &path,
            &[
                "--header",
                &owner,
                "--request",
                "DELETE",
                "--header",
                "If-Unmodified-Since: Sat, 01 Jan 2000 00:00:00 GMT"
            ]
        )
        .0,
        412
    );
    let repo_id = sql(
        &postgres,
        &format!("SELECT repo_id FROM snippets WHERE id={id}"),
    );
    let storage = root.path().join("repos").join(format!("{repo_id}.git"));
    assert!(storage.is_dir());
    assert_eq!(
        request(&base, &path, &["--header", &owner, "--request", "DELETE"]),
        (204, String::new())
    );
    assert!(!storage.exists());
    assert_eq!(request(&base, &path, &["--header", &owner]).0, 404);
    assert_eq!(
        request(&base, &format!("{path}/files/{old}/remove.txt/raw"), &[]).0,
        404
    );
    assert!(
        !git(&peer_git)
            .args(["ls-remote", remote])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert_eq!(list("/api/v4/snippets", &owner), [own]);

    drop(app);
    let backup = root.path().join("backup");
    checked(
        postgres
            .forge()
            .args(["backup", "--repos"])
            .arg(root.path().join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    assert!(
        !backup
            .join("repositories")
            .join(format!("{repo_id}.git"))
            .exists()
    );
    let manifest: Value =
        serde_json::from_slice(&fs::read(backup.join("manifest.json")).unwrap()).unwrap();
    assert_eq!(manifest["repositories"].as_array().unwrap().len(), 2);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_snippet_routes_and_global_api_share_membership_and_history() {
    let root = tempfile::Builder::new()
        .prefix("project-snippet-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let (owner, owner_git) = credential(&postgres, root.path(), "owner");
    let (reporter, reporter_git) = credential(&postgres, root.path(), "reporter");
    let (maintainer, _) = credential(&postgres, root.path(), "maintainer");
    let (outside, outside_git) = credential(&postgres, root.path(), "outside");
    let anonymous_git = root.path().join("anonymous.gitconfig");
    fs::write(&anonymous_git, "").unwrap();
    let (app, base) = serve(postgres.forge(), root.path());
    let send = |path: &str, actor: &str, method: &str, body: Value| {
        request(
            &base,
            path,
            &[
                "--header",
                actor,
                "--request",
                method,
                "--json",
                &body.to_string(),
            ],
        )
    };
    let create = |path: &str, actor: &str, body: Value| {
        let (status, body) = send(path, actor, "POST", body);
        assert_eq!(status, 201, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let get = |path: &str, actor: Option<&str>| {
        let headers = actor.map(|token| ["--header", token]);
        request(
            &base,
            path,
            headers.as_ref().map_or(&[] as &[&str], |headers| headers),
        )
    };
    let group = create(
        "/api/v4/groups",
        &owner,
        json!({"name":"team","path":"team"}),
    );
    let child = create(
        "/api/v4/groups",
        &owner,
        json!({"name":"nested","path":"nested","parent_id":group["id"]}),
    );
    let private = create(
        "/api/v4/projects",
        &owner,
        json!({
            "name":"private","namespace_id":child["id"],"initialize_with_readme":true
        }),
    );
    let private_id = private["id"].as_i64().unwrap();
    let private_api = format!("/api/v4/projects/{private_id}/snippets");
    for (user, level) in [("reporter", 20), ("maintainer", 40)] {
        create(
            &format!("/api/v4/projects/{private_id}/members"),
            &owner,
            json!({"username":user,"access_level":level}),
        );
    }
    let input = |title: &str, visibility: &str| json!({"title":title,"visibility":visibility,"files":[{"file_path":"lib/demo.txt","content":"first\n"}]});
    let mut project_snippet = input("Owner snippet", "public");
    project_snippet["description"] = json!("An ordinary project snippet");
    let mine = create(&private_api, &owner, project_snippet);
    let theirs = create(
        &private_api,
        &reporter,
        input("Reporter snippet", "private"),
    );
    let mine_id = mine["id"].as_i64().unwrap();
    let theirs_id = theirs["id"].as_i64().unwrap();
    let gid = format!("gid://gitlab/ProjectSnippet/{mine_id}");
    assert_eq!(
        snippet_metadata(&base, Some(&reporter), &gid, Some(private_id)),
        json!([{
            "id": gid,
            "title": "Owner snippet",
            "description": "An ordinary project snippet",
            "visibilityLevel": "public",
            "webUrl": format!("{base}/team/nested/private/-/snippets/{mine_id}"),
            "httpUrlToRepo": format!("{base}/team/nested/private/snippets/{mine_id}.git")
        }])
    );
    for actor in [None, Some(outside.as_str())] {
        assert_eq!(
            snippet_metadata(&base, actor, &gid, Some(private_id)),
            json!([])
        );
    }
    let paths = ["lib/demo.txt"];
    let fetched = snippet_content(
        &base,
        Some(&reporter),
        &gid,
        Some(private_id),
        &paths,
        false,
    );
    assert_eq!(fetched["nodes"][0]["id"], gid);
    assert_eq!(fetched["nodes"][0]["blobs"]["nodes"][0]["path"], paths[0]);
    assert!(
        fetched["nodes"][0]["blobs"]["nodes"][0]["plainData"]
            .as_str()
            .unwrap()
            .ends_with(">first</span>")
    );
    for actor in [None, Some(outside.as_str())] {
        assert_eq!(
            snippet_content(&base, actor, &gid, Some(private_id), &paths, false)["nodes"],
            json!([])
        );
    }
    assert_eq!(
        snippet_content(&base, Some(&owner), &gid, Some(i64::MAX), &paths, false)["nodes"],
        json!([])
    );

    let mine_url = format!("{private_api}/{mine_id}");
    let theirs_url = format!("{private_api}/{theirs_id}");
    let global_mine = format!("/api/v4/snippets/{mine_id}");
    let global_theirs = format!("/api/v4/snippets/{theirs_id}");
    let raw = format!("/team/nested/private/-/snippets/{mine_id}/raw");
    let remote = format!("{base}/team/nested/private/snippets/{mine_id}.git");
    assert_eq!(mine["project_id"], private_id);
    assert_eq!(mine["http_url_to_repo"], remote);
    assert_eq!(mine["raw_url"], format!("{base}{raw}"));
    assert_eq!(
        mine["files"][0]["raw_url"],
        format!("{base}{raw}/main/lib/demo.txt")
    );
    assert_eq!(get(&mine_url, Some(&reporter)).0, 200);
    assert_eq!(
        get(
            &format!("/api/v4/projects/team%2Fnested%2Fprivate/snippets/{mine_id}"),
            Some(&reporter)
        )
        .0,
        200
    );
    assert_eq!(get(&theirs_url, Some(&owner)).0, 200);
    for actor in [None, Some(outside.as_str())] {
        assert_eq!(get(&mine_url, actor).0, 404);
    }
    assert_eq!(get(&raw, Some(&outside)).0, 404);
    assert_eq!(
        get(&format!("{raw}/main/lib/demo.txt"), Some(&reporter)),
        (200, "first\n".into())
    );
    assert_eq!(
        send(&private_api, &outside, "POST", input("Outside", "public")).0,
        404
    );
    assert_eq!(
        send(
            &private_api,
            &reporter,
            "POST",
            json!({
                "title":"Missing visibility","file_name":"a","content":"example"
            })
        )
        .0,
        400
    );
    assert_eq!(
        send(&mine_url, &reporter, "PUT", json!({"title":"Other author"})).0,
        403
    );
    assert_eq!(
        send(
            &global_mine,
            &reporter,
            "PUT",
            json!({"title":"Other author"})
        )
        .0,
        404
    );
    assert_eq!(send(&global_theirs, &owner, "DELETE", Value::Null).0, 404);
    assert_eq!(
        send(
            &theirs_url,
            &reporter,
            "PUT",
            json!({"content":"Author edit\n"})
        )
        .0,
        200
    );
    assert_eq!(
        send(
            &theirs_url,
            &maintainer,
            "PUT",
            json!({"title":"Maintainer edit"})
        )
        .0,
        200
    );
    assert_eq!(send(&theirs_url, &maintainer, "DELETE", Value::Null).0, 204);
    assert_eq!(get(&theirs_url, Some(&reporter)).0, 404);

    let refs = checked(git(&owner_git).args(["ls-remote", "--refs", &remote]));
    assert_eq!(
        checked(git(&reporter_git).args(["ls-remote", "--refs", &remote])),
        refs
    );
    let cloned = root.path().join("clone");
    checked(
        git(&reporter_git)
            .args(["clone", "--quiet", &remote])
            .arg(&cloned),
    );
    let head = str::from_utf8(&refs)
        .unwrap()
        .split_whitespace()
        .next()
        .unwrap();
    let actual = checked(
        git(&reporter_git)
            .arg("-C")
            .arg(&cloned)
            .args(["rev-parse", "HEAD"]),
    );
    assert_eq!(str::from_utf8(&actual).unwrap().trim(), head);
    assert_eq!(
        get(
            &format!("{mine_url}/files/{head}/lib%2Fdemo.txt/raw"),
            Some(&reporter)
        ),
        (200, "first\n".into())
    );
    assert!(
        !git(&outside_git)
            .args(["ls-remote", &remote])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert!(
        !git(&owner_git)
            .args(["ls-remote", &format!("{base}/snippets/{mine_id}.git")])
            .output()
            .unwrap()
            .status
            .success()
    );
    let (status, data) = get(&global_mine, Some(&owner));
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&data).unwrap()["project_id"],
        private_id
    );
    assert_eq!(get(&global_mine, Some(&outside)).0, 404);
    assert_eq!(
        get(
            &format!("{global_mine}/files/{head}/lib%2Fdemo.txt/raw"),
            Some(&reporter)
        ),
        (200, "first\n".into())
    );
    assert_eq!(
        send(
            &global_mine,
            &owner,
            "PUT",
            json!({"title":"Global owner edit"})
        )
        .0,
        200
    );
    let response: Value = serde_json::from_str(&get(&mine_url, Some(&owner)).1).unwrap();
    assert_eq!(response["title"], "Global owner edit");
    assert_eq!(
        get(&format!("/-/snippets/{mine_id}/raw"), Some(&owner)).0,
        404
    );
    let (status, body) = get("/api/v4/snippets", Some(&owner));
    assert_eq!(status, 200);
    let snippets: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert_eq!(snippets.len(), 1);
    assert_eq!(snippets[0]["id"], mine_id);
    assert_eq!(
        get("/api/v4/snippets/public", Some(&owner)),
        (200, "[]".into())
    );

    let public = create(
        "/api/v4/projects",
        &owner,
        json!({"name":"share","visibility":"public","initialize_with_readme":true}),
    );
    let public_id = public["id"].as_i64().unwrap();
    let public_api = format!("/api/v4/projects/{public_id}/snippets");
    let project_update = format!("/api/v4/projects/{public_id}");
    let published = create(&public_api, &owner, input("Published", "public"));
    let internal = create(&public_api, &owner, input("Internal", "internal"));
    let restricted = create(&public_api, &owner, input("Restricted", "private"));
    let published_url = format!("{public_api}/{}", published["id"]);
    let global_published = format!("/api/v4/snippets/{}", published["id"]);
    let public_remote = published["http_url_to_repo"].as_str().unwrap();
    let body = get(&public_api, Some(&outside));
    assert_eq!(body.0, 200);
    assert_eq!(
        serde_json::from_str::<Vec<Value>>(&body.1)
            .unwrap()
            .into_iter()
            .map(|value| value["id"].clone())
            .collect::<Vec<_>>(),
        [internal["id"].clone(), published["id"].clone()]
    );
    assert_eq!(
        get(
            &format!("{public_api}/{}", restricted["id"]),
            Some(&outside)
        )
        .0,
        404
    );
    assert_eq!(get(&published_url, None).0, 200);
    assert_eq!(
        get(&format!("{global_published}/raw"), None),
        (200, "first\n".into())
    );
    assert_eq!(get(&public_api, None).0, 401);
    assert_eq!(get(&format!("{public_api}/{mine_id}"), Some(&owner)).0, 404);
    assert!(
        !git(&owner_git)
            .args([
                "ls-remote",
                &format!("{base}/owner/share/snippets/{mine_id}.git")
            ])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert_eq!(
        send(&public_api, &outside, "POST", input("Outside", "public")).0,
        403
    );
    assert!(
        git(&anonymous_git)
            .args(["ls-remote", public_remote])
            .output()
            .unwrap()
            .status
            .success()
    );

    assert_eq!(
        send(
            &project_update,
            &owner,
            "PUT",
            json!({"snippets_access_level":"private"})
        )
        .0,
        200
    );
    assert_eq!(get(&published_url, Some(&outside)).0, 403);
    assert_eq!(get(&published_url, Some(&owner)).0, 200);
    assert_eq!(
        send(
            &project_update,
            &owner,
            "PUT",
            json!({"snippets_enabled":false})
        )
        .0,
        200
    );
    assert_eq!(get(&published_url, Some(&owner)).0, 403);
    assert_eq!(get(&global_published, Some(&owner)).0, 404);
    assert!(
        !git(&owner_git)
            .args(["ls-remote", public_remote])
            .output()
            .unwrap()
            .status
            .success()
    );

    assert_eq!(
        send(
            &format!("/api/v4/projects/{private_id}/archive"),
            &owner,
            "POST",
            Value::Null
        )
        .0,
        201
    );
    assert_eq!(get(&mine_url, Some(&reporter)).0, 200);
    assert_eq!(
        send(&mine_url, &owner, "PUT", json!({"title":"Archived edit"})).0,
        403
    );
    assert_eq!(send(&mine_url, &owner, "DELETE", Value::Null).0, 403);
    assert_eq!(
        send(
            &global_mine,
            &owner,
            "PUT",
            json!({"title":"Archived global edit"})
        )
        .0,
        403
    );
    assert_eq!(send(&global_mine, &owner, "DELETE", Value::Null).0, 403);
    assert_eq!(
        checked(git(&owner_git).args(["ls-remote", "--refs", &remote])),
        refs
    );
    assert_eq!(
        send(
            &format!("/api/v4/projects/{private_id}/unarchive"),
            &owner,
            "POST",
            Value::Null
        )
        .0,
        201
    );
    assert_eq!(
        send(
            &format!("/api/v4/projects/{private_id}"),
            &owner,
            "DELETE",
            Value::Null
        )
        .0,
        202
    );
    assert_eq!(get(&mine_url, Some(&owner)).0, 200);
    assert_eq!(get(&mine_url, Some(&outside)).0, 404);
    assert_eq!(
        send(
            &private_api,
            &owner,
            "POST",
            input("Pending deletion", "private")
        )
        .0,
        403
    );
    assert_eq!(send(&mine_url, &owner, "DELETE", Value::Null).0, 403);
    assert_eq!(
        send(
            &format!("/api/v4/projects/{private_id}/restore"),
            &owner,
            "POST",
            Value::Null
        )
        .0,
        201
    );
    assert_eq!(
        checked(git(&owner_git).args(["ls-remote", "--refs", &remote])),
        refs
    );
    let (status, body) = get("/api/v4/snippets/all", Some(&owner));
    assert_eq!(status, 200);
    let snippets: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert_eq!(snippets.len(), 1);
    assert_eq!(snippets[0]["id"], mine_id);

    drop(app);
    let backup = root.path().join("backup");
    checked(
        postgres
            .forge()
            .args(["backup", "--repos"])
            .arg(root.path().join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let repo_id = sql(
        &postgres,
        &format!("SELECT repo_id FROM snippets WHERE id={mine_id}"),
    );
    assert!(
        backup
            .join("repositories")
            .join(format!("{repo_id}.git"))
            .is_dir()
    );
    checked(
        postgres
            .forge()
            .args(["verify-backup", "--git-fsck", "--source"])
            .arg(&backup),
    );
    let target = root.path().join("dst");
    fs::create_dir(&target).unwrap();
    let restored = Postgres::start(&target);
    checked(
        restored
            .forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(target.join("repos")),
    );
    let (_restored_app, restored_base) = serve(restored.forge(), &target);
    assert_eq!(
        request(&restored_base, &global_mine, &["--header", &reporter]).0,
        200
    );
    assert_eq!(
        request(&restored_base, &global_mine, &["--header", &outside]).0,
        404
    );
    assert_eq!(
        request(&restored_base, &global_published, &["--header", &owner]).0,
        404
    );
    let restored_git = format!("{restored_base}/team/nested/private/snippets/{mine_id}.git");
    assert_eq!(
        checked(git(&reporter_git).args(["ls-remote", "--refs", &restored_git])),
        refs
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn snippet_http_push_publishes_files_and_keeps_read_only_clients_out() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let (owner, owner_git) = credential(&postgres, root.path(), "owner");
    let (viewer, viewer_git) = credential(&postgres, root.path(), "viewer");
    let (_app, base) = serve(postgres.forge(), root.path());
    let (status, body) = request(
        &base,
        "/api/v4/snippets",
        &[
            "--header",
            &owner,
            "--json",
            r#"{"title":"Git workspace","visibility":"internal","files":[{"file_path":"old.txt","content":"before"}]}"#,
        ],
    );
    assert_eq!(status, 201, "{body}");
    let created: Value = serde_json::from_str(&body).unwrap();
    let remote = created["http_url_to_repo"].as_str().unwrap();
    let id = created["id"].as_i64().unwrap();
    let cwd = root.path().join("checkout");
    checked(git(&owner_git).args(["clone", "--quiet", remote]).arg(&cwd));
    fs::rename(cwd.join("old.txt"), cwd.join("new.txt")).unwrap();
    fs::write(cwd.join("new.txt"), "after\n").unwrap();
    checked(git(&owner_git).current_dir(&cwd).args(["add", "--all"]));
    checked(git(&owner_git).current_dir(&cwd).args([
        "-c",
        "user.name=Test Owner",
        "-c",
        "user.email=owner@example.invalid",
        "commit",
        "-m",
        "Edit snippet over HTTP",
    ]));
    assert!(
        !git(&viewer_git)
            .current_dir(&cwd)
            .args(["push", "origin", "HEAD:main"])
            .output()
            .unwrap()
            .status
            .success()
    );
    checked(
        git(&owner_git)
            .current_dir(&cwd)
            .args(["push", "origin", "HEAD:main"]),
    );
    let (_, body) = request(
        &base,
        &format!("/api/v4/snippets/{id}"),
        &["--header", &viewer],
    );
    let saved: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(saved["files"].as_array().unwrap().len(), 1);
    assert_eq!(saved["files"][0]["path"], "new.txt");
    let result = request(
        &base,
        &format!("/-/snippets/{id}/raw/main/new.txt"),
        &["--header", &viewer],
    );
    assert_eq!(result, (200, "after\n".into()));
    let gid = format!("gid://gitlab/PersonalSnippet/{id}");
    let metadata = snippet_query(
        &base,
        Some(&owner),
        &gid,
        None,
        include_str!(
            "../../tools/frontend/vendor/gitlab/app/graphql/queries/snippet/snippet.query.graphql"
        ),
        json!({}),
    );
    let node = &metadata["nodes"][0];
    assert_eq!(node["author"]["__typename"], "UserCore");
    assert_eq!(node["userPermissions"]["updateSnippet"], true);
    assert_eq!(node["blobs"]["nodes"][0]["path"], "new.txt");
    let expected = checked(
        git(&owner_git)
            .current_dir(&cwd)
            .args(["rev-parse", "HEAD"]),
    );
    let advertised = checked(git(&viewer_git).args(["ls-remote", remote, "refs/heads/main"]));
    assert!(advertised.starts_with(expected.trim_ascii_end()));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn snippet_connection_lists_only_visible_nodes_with_a_first_bound() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "listowner");
    let peer = auth_for(&db, "listpeer");
    let (_app, base) = serve(db.forge(), root.path());
    let list = |actor: &tempfile::NamedTempFile, query: &str| {
        let response = api(
            &base,
            "/api/graphql",
            actor,
            "POST",
            Some(json!({"query":query})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        response["data"]["snippets"].clone()
    };
    let all = "{snippets{__typename nodes{id}}}";
    let empty = json!({"__typename":"SnippetConnection","nodes":[]});
    assert_eq!(list(&owner, all), empty);
    for title in ["first", "second"] {
        api(
            &base,
            "/api/v4/snippets",
            &owner,
            "POST",
            Some(
                json!({"title":title,"visibility":"private","files":[{"file_path":"a.txt","content":"a"}]}),
            ),
            201,
        );
    }
    assert_eq!(list(&peer, all), empty);
    assert_eq!(
        list(&owner, "{snippets(first:1){nodes{title}}}"),
        json!({"nodes":[{"title":"second"}]})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn snippet_blob_cursors_and_raw_metadata_survive_a_restart() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().expect("tempdir");
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "blobowner");
    let (app, base) = serve(db.forge(), root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"blobproject","visibility":"private"})),
        201,
    );
    let list = format!("/api/v4/projects/{}/snippets", project["id"]);
    let mut cases = Vec::new();
    let page = |base: &str, gid: &str, after: Value| {
        let query = r#"query($id:SnippetID!,$after:String){snippets(ids:[$id]){nodes{id fileName rawUrl importedFrom blobs(first:1,after:$after){nodes{path} pageInfo{endCursor hasNextPage} hasUnretrievableBlobs}}}}"#;
        let data = api(
            base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({"query":query,"variables":{"id":gid,"after":after}})),
            200,
        );
        assert!(data.get("errors").is_none(), "{data}");
        data["data"]["snippets"]["nodes"][0].clone()
    };
    for (route, kind) in [("/api/v4/snippets", "Personal"), (list.as_str(), "Project")] {
        let snippet = api(
            &base,
            route,
            &owner,
            "POST",
            Some(
                json!({"title":"two files","visibility":"private","files":[{"file_path":"a.txt","content":"a"},{"file_path":"b.txt","content":"b"}]}),
            ),
            201,
        );
        let gid = format!("gid://gitlab/{kind}Snippet/{}", snippet["id"]);
        let first = page(&base, &gid, Value::Null);
        assert_eq!(first["fileName"], "a.txt", "{first}");
        assert_eq!(first["rawUrl"], snippet["raw_url"]);
        assert_eq!(first["importedFrom"], "NONE");
        assert_eq!(first["blobs"]["nodes"], json!([{"path":"a.txt"}]));
        assert_eq!(first["blobs"]["pageInfo"]["hasNextPage"], true);
        assert_eq!(first["blobs"]["hasUnretrievableBlobs"], false);
        cases.push((gid, first["blobs"]["pageInfo"]["endCursor"].clone()));
    }
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    for (gid, cursor) in cases {
        let last = page(&base, &gid, cursor);
        assert_eq!(last["blobs"]["nodes"], json!([{"path":"b.txt"}]));
        assert_eq!(last["blobs"]["pageInfo"]["hasNextPage"], false);
        assert_eq!(last["fileName"], "a.txt");
    }
}

fn private_snippet(api: super::Api) -> (String, String) {
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"samples","visibility":"private","snippets_enabled":true}),
    );
    let collection = format!("/api/v4/projects/{}/snippets", project["id"]);
    let snippet = api.post(&collection,json!({"title":"demo","visibility":"private","files":[{"file_path":"a.txt","content":"changes"}]}));
    let item = format!("{collection}/{}", snippet["id"]);
    (collection, item)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_snippet_invalid_actions_leave_content_unchanged() {
    let root = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(root.path());
    let (app, base) = serve(db.forge(), root.path());
    let owner = super::GitAccount::create(&db, root.path(), &base, "owner");
    let api = super::Api::new(&base, &owner);
    let (_, path) = private_snippet(api);
    let raw = format!("{path}/raw");
    let before = api.get(&path);
    for invalid in [
        json!({"action":"update","file_path":"a.txt"}),
        json!({"action":"move","file_path":"b.txt"}),
        json!({"action":"move","previous_path":"a.txt","file_path":"a.txt"}),
    ] {
        let data = json!({"title":"Invalid","files":[invalid]});
        let body = api.expect("PUT", &path, Some(data), 422);
        assert_eq!(
            serde_json::from_str::<Value>(&body).expect("error body"),
            json!({"message":{"error":"Snippet actions have invalid data"}})
        );
        assert_eq!(api.expect("GET", &raw, None, 200), "changes");
        assert_eq!(api.get(&path), before);
    }
    api.put(
        &path,
        json!({"files":[{"action":"update","file_path":"a.txt","content":"edited"}]}),
    );
    drop(app);
    let (_app, base) = serve(db.forge(), root.path());
    assert_eq!(
        super::Api::new(&base, &owner).expect("GET", &raw, None, 200),
        "edited"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_snippet_raw_distinguishes_missing_ref_file_and_snippet() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let (collection, path) = private_snippet(super::Api::new(&base, &owner));
    let check = |base: &str| {
        let api = super::Api::new(base, &owner);
        let files = format!("{path}/files");
        assert_eq!(
            api.expect("GET", &format!("{files}/main/a.txt/raw"), None, 200),
            "changes"
        );
        for (target, message) in [
            (
                format!("{files}/absent/a.txt/raw"),
                "404 Reference Not Found",
            ),
            (format!("{files}/main/absent.txt/raw"), "404 File Not Found"),
            (format!("{collection}/100000/raw"), "404 Snippet Not Found"),
        ] {
            let error = api.expect("GET", &target, None, 404);
            assert_eq!(
                serde_json::from_str::<Value>(&error).expect("error body"),
                json!({"message":message})
            );
        }
    };
    check(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_snippet_user_agent_detail_requires_instance_admin() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let (collection, path) = private_snippet(super::Api::new(&base, &owner));
    let detail = format!("{path}/user_agent_detail");
    let missing = format!("{collection}/100000/user_agent_detail");
    let check = |base: &str| {
        let api = super::Api::new(base, &owner);
        assert_eq!(api.get(&path)["title"], "demo");
        assert_eq!(request(base, &detail, &[]).0, 401);
        for route in [&detail, &missing] {
            api.expect("GET", route, None, 403);
        }
    };
    check(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base);
    checked(db.forge().args(["grant-instance-admin", "owner"]));
    let api = super::Api::new(&base, &owner);
    for (route, message) in [
        (&detail, "404 UserAgentDetail Not Found"),
        (&missing, "404 Snippet Not Found"),
    ] {
        let body = api.expect("GET", route, None, 404);
        assert_eq!(
            serde_json::from_str::<Value>(&body).expect("error body"),
            json!({"message":message})
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_snippet_list_caps_oversized_positive_pages() {
    let dir = tempfile::tempdir().expect("test directory");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = super::GitAccount::create(&db, dir.path(), &base, "owner");
    let api = super::Api::new(&base, &owner);
    let (collection, path) = private_snippet(api);
    let first = api.get(&path);
    let second = api.post(&collection,json!({"title":"second","visibility":"private","files":[{"file_path":"a.txt","content":"more"}]}));
    let check = |base: &str| {
        let api = super::Api::new(base, &owner);
        let page = |size: i32, effective: u32| {
            let url = format!("{collection}?per_page={size}");
            let (status, headers, body) = super::request_with_headers(
                base,
                &url,
                &["--header", &owner.private],
                &dir.path().join("headers"),
            );
            assert_eq!(status, 200);
            let rows = serde_json::from_str::<Value>(&body).expect("snippet list");
            assert_eq!(rows.as_array().map(Vec::len), Some(2));
            assert_eq!(rows[0]["id"], second["id"]);
            assert_eq!(rows[1]["id"], first["id"]);
            let paging = headers
                .lines()
                .map(str::to_ascii_lowercase)
                .filter(|field| {
                    [
                        "x-page:",
                        "x-per-page:",
                        "x-next-page:",
                        "x-prev-page:",
                        "x-total:",
                        "x-total-pages:",
                        "link:",
                    ]
                    .iter()
                    .any(|key| field.starts_with(key))
                })
                .collect::<Vec<_>>();
            assert!(paging.contains(&format!("x-per-page: {effective}")));
            let first_link = format!("link: <{base}{collection}?per_page={effective}&page=1>");
            assert!(paging.iter().any(|field| field.starts_with(&first_link)));
            assert!(paging.iter().any(|field| field == "x-total: 2"));
            (rows, paging)
        };
        assert_eq!(page(101, 100), page(100, 100));
        let default_page = page(20, 20);
        for size in [-1, -2, -10] {
            assert_eq!(page(size, 20), default_page);
        }
        assert_eq!(
            api.get(&format!("{collection}?page=2&per_page=1"))[0]["id"],
            first["id"]
        );
        for size in ["0", "-0", "bad", "-1.5"] {
            api.expect("GET", &format!("{collection}?per_page={size}"), None, 400);
        }
    };
    check(&base);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    check(&base);
}
