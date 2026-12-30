use super::{
    Api, GitAccount, Postgres, checked, header_value, request, request_bytes, request_response,
    request_with_headers, serve, serve_with_args, wait_for,
};
use anyhow::Context;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path};
use url::form_urlencoded;

fn next_page<'a>(base: &str, headers: &'a str) -> &'a str {
    header_value(headers, "Link")
        .unwrap()
        .split(", ")
        .find_map(|link| link.strip_suffix(">; rel=\"next\""))
        .unwrap()
        .strip_prefix('<')
        .unwrap()
        .strip_prefix(base)
        .unwrap()
}

pub(super) fn get(base: &str, path: &str, account: &GitAccount) -> Value {
    let (status, body) = request(base, path, &["--header", &account.private]);
    assert_eq!(status, 200, "{path}: {body}");
    serde_json::from_str(&body).unwrap()
}

const TREE: &str = "/api/projects/alice/demo/repository/tree";
const HISTORY: &str = "/api/projects/alice/demo/repository/commits";

fn with_repository(
    readme: bool,
    check: impl FnOnce(Api<'_>, &Path) -> anyhow::Result<()>,
) -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "alice");
    let api = Api::new(&base, &owner);
    api.post(
        "/api/v4/projects",
        json!({"name":"demo","default_branch":"main","initialize_with_readme":readme}),
    );
    let repo = fs::read_dir(root.path().join("repos"))?
        .map(|entry| entry.map(|entry| entry.path()))
        .collect::<std::io::Result<Vec<_>>>()?
        .into_iter()
        .find(|path| path.extension().is_some_and(|ext| ext == "git"))
        .context("missing bare project repository")?;
    check(api, &repo)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_head_is_unborn() -> anyhow::Result<()> {
    with_repository(false, |api, repo| {
        let check_empty = || {
            for suffix in ["", "?ref=HEAD"] {
                assert_eq!(
                    api.get(&format!("{TREE}{suffix}")),
                    json!({"commit":null,"entries":[]})
                );
                assert_eq!(api.get(&format!("{HISTORY}{suffix}")), json!([]));
            }
        };
        check_empty();
        fs::write(
            repo.join("HEAD"),
            format!("ref: refs/heads/{}\n", "a".repeat(200)),
        )?;
        check_empty();
        Ok(())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_head_resolves_existing_commit() -> anyhow::Result<()> {
    with_repository(true, |api, repo| {
        let head = super::transport::revision(api.user, repo, "HEAD");
        for suffix in ["", "?ref=HEAD", "?ref=refs/heads/main"] {
            let tree = api.get(&format!("{TREE}{suffix}"));
            assert_eq!(tree["commit"], head);
            assert_eq!(tree["entries"][0]["name"], "README.md");
            assert_eq!(api.get(&format!("{HISTORY}{suffix}"))[0]["id"], head);
        }
        Ok(())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_head_does_not_replace_an_absent_ref() -> anyhow::Result<()> {
    with_repository(true, |api, _| {
        for path in [TREE, HISTORY] {
            api.expect("GET", &format!("{path}?ref=refs/heads/absent"), None, 404);
        }
        Ok(())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_head_read_failure_and_retry() -> anyhow::Result<()> {
    with_repository(true, |api, repo| {
        let head = super::transport::revision(api.user, repo, "HEAD");
        let object = repo.join("objects").join(&head[..2]).join(&head[2..]);
        let saved = repo.join("saved-commit");
        fs::rename(&object, &saved)?;
        let failures = ["", "?ref=HEAD"].map(|suffix| {
            [TREE, HISTORY].map(|path| api.send("GET", &format!("{path}{suffix}"), None))
        });
        fs::rename(saved, object)?;
        for pair in failures {
            assert_eq!(pair.each_ref().map(|(status, _)| *status), [500, 500]);
            for (_, body) in pair {
                assert!(body == "Internal error");
            }
        }
        assert_eq!(api.get(TREE)["commit"], head);
        assert_eq!(api.get(HISTORY)[0]["id"], head);
        Ok(())
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn serves_gitlab_repository_reads_from_real_git_refs() {
    let root = tempfile::Builder::new()
        .prefix("forge-repository-api-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, reader, outsider] =
        ["alice", "reader", "other"].map(|name| GitAccount::create(&postgres, root, &base, name));
    for name in ["demo", "recovery"] {
        let data = json!({"name": name}).to_string();
        let reply = request(
            &base,
            "/api/projects",
            &["--header", &owner.basic, "--json", &data],
        );
        assert_eq!(reply.0, 201, "{}", reply.1);
    }
    assert_eq!(
        request(
            &base,
            "/api/projects/alice/demo/members/reader",
            &[
                "--header",
                &owner.basic,
                "-X",
                "PUT",
                "--json",
                r#"{"role":"reader"}"#
            ],
        )
        .0,
        204,
    );

    let work = root.join("source");
    checked(owner.git(root).args(["init", "-b", "main"]).arg(&work));
    fs::create_dir(work.join("docs")).unwrap();
    fs::write(work.join("README.md"), "hello from Rust\n").unwrap();
    fs::write(work.join("docs/тест #1.txt"), "test & <file>\n").unwrap();
    fs::write(work.join("sample.bin"), (0_u8..=255).collect::<Vec<_>>()).unwrap();
    checked(owner.git(&work).args(["add", "."]));
    checked(owner.git(&work).args(["commit", "-m", "First commit"]));
    checked(owner.git(&work).args(["branch", "topic"]));
    checked(owner.git(&work).args(["tag", "-a", "v1", "-m", "Release"]));
    let remote = format!("{base}/alice/demo.git");
    checked(owner.git(&work).args(["remote", "add", "origin", &remote]));
    checked(
        owner
            .git(&work)
            .args(["push", "--atomic", "origin", "main", "topic", "v1"]),
    );
    let revision = |reference: &str| {
        String::from_utf8(checked(owner.git(&work).args(["rev-parse", reference])))
            .unwrap()
            .trim()
            .to_owned()
    };
    let head = revision("HEAD");
    let annotated = revision("v1");

    const PROJECTS: &str = "/api/v4/projects";
    let project_path = format!("{PROJECTS}/alice%2Fdemo");
    let outsider_auth = ["--header", outsider.private.as_str()];
    let owner_auth = ["--header", owner.private.as_str()];
    let reader_auth = ["--header", reader.private.as_str()];
    assert_eq!(request(&base, &project_path, &outsider_auth).0, 404);
    wait_for(15, "seed branch and tag push events", || {
        let events = get(
            &base,
            &format!("{project_path}/events?action=pushed"),
            &reader,
        );
        [
            ("branch", "main", &head),
            ("branch", "topic", &head),
            ("tag", "v1", &annotated),
        ]
        .iter()
        .all(|(kind, name, sha)| {
            events.as_array().unwrap().iter().any(|event| {
                let event = &event["push_data"];
                event["ref_type"] == *kind
                    && event["ref"] == *name
                    && event["commit_to"] == sha.as_str()
            })
        })
        .then_some(())
    });
    let (status, project) = request(&base, &project_path, &["--header", &reader.bearer]);
    assert_eq!(status, 200, "{project}");
    let project: Value = serde_json::from_str(&project).unwrap();
    let id = project["id"].as_i64().unwrap();
    assert!(id > 0);
    assert_eq!(get(&base, &format!("{PROJECTS}/{id}"), &reader), project);
    assert_eq!(project["http_url_to_repo"], remote);
    assert!(
        project["ssh_url_to_repo"]
            .as_str()
            .unwrap()
            .starts_with("ssh://git@127.0.0.1:")
    );
    checked(owner.git(&work).args(["ls-remote", &remote]));
    assert_eq!(get(&base, PROJECTS, &outsider), json!([]));
    let members = get(&base, &format!("{PROJECTS}?membership=true"), &reader);
    assert_eq!(members.as_array().unwrap().len(), 1);
    assert_eq!(
        get(&base, &format!("{PROJECTS}?owned=true"), &reader),
        json!([])
    );
    assert_eq!(
        request(&base, &format!("{PROJECTS}?per_page=0"), &reader_auth).0,
        400
    );

    let headers_file = root.join("headers");
    let (status, headers, body) = request_with_headers(
        &base,
        &format!("{PROJECTS}?per_page=1&sort=asc"),
        &owner_auth,
        &headers_file,
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(header_value(&headers, "X-Total"), Some("2"));
    assert_eq!(header_value(&headers, "X-Next-Page"), Some("2"));
    let first: Value = serde_json::from_str(&body).unwrap();
    let next = get(&base, next_page(&base, &headers), &owner);
    assert_eq!(next.as_array().unwrap().len(), 1);
    assert_ne!(next[0]["id"], first[0]["id"]);
    let searched = get(&base, &format!("{PROJECTS}?search=COVER"), &owner);
    assert_eq!(searched[0]["path"], "recovery");
    let empty = format!("{PROJECTS}/alice%2Frecovery/repository");
    assert_eq!(request(&base, &format!("{empty}/tree"), &owner_auth).0, 404);
    assert_eq!(get(&base, &format!("{empty}/branches"), &owner), json!([]));

    checked(owner.git(&work).args([
        "push",
        "origin",
        "HEAD:refs/heads/qa/topic",
        "HEAD:refs/tags/light",
    ]));
    let repo = format!("{project_path}/repository");
    let nested = format!("{repo}/branches/qa%2Ftopic");
    let head_options = [
        "--header",
        owner.private.as_str(),
        "--head",
        "--output",
        "/dev/null",
    ];
    assert_eq!(request(&base, &nested, &head_options).0, 204);
    assert_eq!(
        request(&base, &format!("{nested}-absent"), &head_options).0,
        404
    );
    let info = get(&base, &nested, &reader);
    assert_eq!(info["name"], "qa/topic");
    assert_eq!(info["commit"]["id"], head);
    assert_eq!(info["can_push"], false);
    assert_eq!(info["default"], false);
    assert_eq!(get(&base, &nested, &owner)["can_push"], true);
    let (status, headers, body) = request_with_headers(
        &base,
        &format!("{repo}/branches?per_page=1&search=%5Eq"),
        &reader_auth,
        &headers_file,
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(header_value(&headers, "X-Total"), Some("1"));
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), json!([info]));
    let (status, headers, body) = request_with_headers(
        &base,
        &format!("{repo}/branches?per_page=1&page=1"),
        &reader_auth,
        &headers_file,
    );
    assert_eq!(status, 200, "{body}");
    let first: Value = serde_json::from_str(&body).unwrap();
    assert_ne!(
        get(&base, next_page(&base, &headers), &reader)[0]["name"],
        first[0]["name"]
    );
    for page in ["1", "2"] {
        let path = format!("{repo}/commits?ref_name=topic&path=README.md&per_page=1&page={page}");
        let (status, headers, body) =
            request_with_headers(&base, &path, &reader_auth, &headers_file);
        assert_eq!(status, 200);
        let commits: Value = serde_json::from_str(&body).unwrap();
        if page == "1" {
            assert_eq!(commits[0]["id"], head);
        } else {
            assert_eq!(commits, json!([]));
        }
        assert_eq!(header_value(&headers, "X-Page"), Some(page));
        assert_eq!(header_value(&headers, "X-Per-Page"), Some("1"));
        assert_eq!(header_value(&headers, "X-Total"), None);
        assert_eq!(header_value(&headers, "X-Total-Pages"), None);
        assert!(
            !header_value(&headers, "Link")
                .unwrap_or_default()
                .contains("rel=\"last\"")
        );
    }
    let main = get(&base, &format!("{repo}/branches/main"), &reader);
    assert_eq!(main["default"], true);
    assert_eq!(main["merged"], false);
    let merge_base = format!("{repo}/merge_base?refs%5B%5D=main");
    assert_eq!(
        get(&base, &format!("{merge_base}&refs%5B%5D=topic"), &reader)["id"],
        head
    );
    assert_eq!(request(&base, &merge_base, &outsider_auth).0, 404);
    let (status, body) = request(&base, &merge_base, &reader_auth);
    assert_eq!(status, 400);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["message"],
        "Provide at least 2 refs"
    );
    for (name, target, message) in [
        ("v1", &annotated, json!("Release")),
        ("light", &head, json!("")),
    ] {
        let path = format!("{repo}/tags/{name}");
        assert_eq!(request(&base, &path, &outsider_auth).0, 404);
        let tag = get(&base, &path, &reader);
        assert_eq!(tag["target"], target.as_str());
        assert_eq!(tag["commit"]["id"], head);
        assert_eq!(tag["created_at"].is_string(), name == "v1");
        assert_eq!(tag.get("message"), Some(&message));
    }
    let ordered = get(
        &base,
        &format!("{repo}/tags?order_by=name&sort=asc"),
        &reader,
    );
    assert_eq!(
        ordered
            .as_array()
            .unwrap()
            .iter()
            .map(|tag| tag["name"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["light", "v1"],
    );
    assert_eq!(ordered[0]["message"], "");
    assert_eq!(ordered[1]["message"], "Release");

    for (query, expected) in [
        (
            "refs%5B%5D=main&refs%5B%5D=missing",
            "Could not find ref: missing",
        ),
        (
            "refs%5B%5D=first-missing&refs%5B%5D=main&refs%5B%5D=second-missing",
            "Could not find refs: first-missing, second-missing",
        ),
    ] {
        let path = format!("{repo}/merge_base?{query}");
        let (status, body) = request(&base, &path, &reader_auth);
        assert_eq!(status, 400);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap()["message"],
            expected
        );
    }
    for reference in ["main", "v1", "qa/topic", &head] {
        let query = form_urlencoded::Serializer::new(String::new())
            .append_pair("ref", reference)
            .append_pair("path", "docs")
            .finish();
        let result = get(&base, &format!("{repo}/tree?{query}"), &reader);
        let item = &result[0];
        assert_eq!(item["name"], "тест #1.txt");
        assert_eq!(item["mode"], "100644");
        assert_eq!(item["path"], "docs/тест #1.txt");
        assert_eq!(item["type"], "blob");
        assert_eq!(item["id"], revision(&format!("{head}:docs/тест #1.txt")));
    }
    let files = get(&base, &format!("{repo}/tree?recursive=true"), &reader);
    let mut paths = files
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item["path"].as_str().unwrap())
        .collect::<Vec<_>>();
    paths.sort_unstable();
    assert_eq!(
        paths,
        ["README.md", "docs", "docs/тест #1.txt", "sample.bin"]
    );
    for query in ["path=missing", "ref=absent", "path=README.md"] {
        assert_eq!(
            request(&base, &format!("{repo}/tree?{query}"), &reader_auth).0,
            404
        );
    }
    check_commits(
        &base,
        &repo,
        &head,
        &project,
        &info,
        [&owner, &reader, &outsider],
    );
    let blame = format!("{repo}/files/README.md/blame?ref=main");
    let range = |start| format!("{blame}&range%5Bstart%5D={start}&range%5Bend%5D=1");
    assert_eq!(
        get(&base, &range(1), &reader)[0]["lines"],
        json!(["hello from Rust"])
    );
    assert_eq!(request(&base, &range(2), &outsider_auth).0, 404);
    let (status, body) = request(&base, &range(2), &reader_auth);
    assert_eq!(status, 400);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["message"],
        "range[start] must be less than or equal to range[end]"
    );
    for path in ["README.md", "docs/тест #1.txt", "sample.bin"] {
        let encoded = form_urlencoded::byte_serialize(path.as_bytes())
            .collect::<String>()
            .replace('+', "%20");
        let file_path = format!("{repo}/files/{encoded}");
        let raw = fs::read(work.join(path)).unwrap();
        let file = get(&base, &format!("{file_path}?ref=HEAD"), &reader);
        assert_eq!(
            STANDARD.decode(file["content"].as_str().unwrap()).unwrap(),
            raw
        );
        assert_eq!(
            file["content_sha256"],
            format!("{:x}", Sha256::digest(&raw))
        );
        assert_eq!(file["commit_id"], head);
        assert_eq!(file["last_commit_id"], head);
        assert_eq!(file["size"], raw.len());
        let (status, headers, body) = request_with_headers(
            &base,
            &format!("{file_path}?ref=v1"),
            &[
                "--header",
                &reader.private,
                "--head",
                "--output",
                "/dev/null",
            ],
            &headers_file,
        );
        assert_eq!((status, body.as_str()), (200, ""));
        assert_eq!(
            header_value(&headers, "X-Gitlab-Blob-Id"),
            file["blob_id"].as_str()
        );
        assert_eq!(
            header_value(&headers, "X-Gitlab-Execute-Filemode"),
            Some("false")
        );
        assert_eq!(
            request_bytes(&base, &format!("{file_path}/raw?ref={head}"), &reader_auth),
            (200, raw),
        );
    }
    assert_eq!(
        request(&base, &format!("{repo}/files/docs?ref=main"), &reader_auth).0,
        404
    );
    assert_eq!(
        request(
            &base,
            &format!("{repo}/files/README.md?ref=main"),
            &outsider_auth
        )
        .0,
        404
    );
    checked(
        owner
            .git(&work)
            .args(["push", "origin", "--delete", "qa/topic", "light"]),
    );
    check_canonical_repository_reads(
        &base,
        &repo,
        &work,
        &headers_file,
        &head,
        [&owner, &reader, &outsider],
    );
}

fn check_canonical_repository_reads(
    base: &str,
    repo: &str,
    work: &Path,
    headers_file: &Path,
    initial: &str,
    accounts: [&GitAccount; 3],
) {
    let [owner, reader, outsider] = accounts;
    const REF: &str = "unUsually/topic#1";
    const ENCODED_REF: &str = "unUsually/topic%231";
    const FILE: &str = "line #1 <note>.txt";
    const ENCODED_FILE: &str = "line%20%231%20%3Cnote%3E.txt";
    const OLD: &[u8] = b"old\n";
    const NEW: &[u8] = b"<example> & value\nsecond line\n";

    let git = |args: &[&str]| checked(owner.git(work).args(args));
    let revision = || {
        String::from_utf8(git(&["rev-parse", "HEAD"]))
            .unwrap()
            .trim()
            .to_owned()
    };
    let file = work.join("docs").join(FILE);
    fs::write(&file, OLD).unwrap();
    git(&["add", "docs"]);
    git(&["commit", "-m", "Add an unusual file name"]);
    let old = revision();
    git(&["tag", REF]);
    git(&["checkout", "-b", REF]);
    fs::write(&file, NEW).unwrap();
    git(&["commit", "-am", "Change the unusual file"]);
    let tip = revision();

    git(&["checkout", "-b", "binary-side", &old]);
    fs::write(work.join("binary.dat"), b"before\0after\xff\n").unwrap();
    git(&["add", "binary.dat"]);
    git(&["commit", "-m", "Add binary fixture"]);
    let side = revision();
    git(&["checkout", "-b", "merge-check", &tip]);
    git(&["merge", "--no-ff", "-m", "Merge binary fixture", &side]);
    let merged = revision();

    let branch = format!("refs/heads/{REF}");
    git(&["push", "origin", "main", &branch]);
    let history =
        format!("{repo}/commits?ref_name={ENCODED_REF}&path=docs%2F{ENCODED_FILE}&per_page=1");
    for viewer in [owner, reader] {
        for (page, expected) in [("1", &tip), ("2", &old)] {
            let path = format!("{history}&page={page}");
            let (status, headers, body) =
                request_with_headers(base, &path, &["--header", &viewer.private], headers_file);
            assert_eq!(status, 200, "{path}");
            let commits: Vec<Value> =
                serde_json::from_str(&body).expect("commit history should return a JSON array");
            assert_eq!(commits.len(), 1, "{path}");
            assert_eq!(commits[0]["id"], expected.as_str(), "{path}");
            assert_eq!(header_value(&headers, "X-Page"), Some(page));
            assert_eq!(header_value(&headers, "X-Per-Page"), Some("1"));
            assert_eq!(header_value(&headers, "X-Total"), None);
            assert_eq!(header_value(&headers, "X-Total-Pages"), None);
            let links = header_value(&headers, "Link")
                .expect("a commit page should include the Link header");
            assert!(!links.contains("rel=\"last\""));
        }
    }
    let file_tail = format!("{ENCODED_REF}/docs/{ENCODED_FILE}?ref_type=heads");
    let private = "/alice/demo/-";
    let owner_auth = ["--header", owner.basic.as_str()];
    let outsider_auth = ["--header", outsider.basic.as_str()];
    assert_eq!(request(base, "/alice/demo", &outsider_auth).0, 404);
    let repository_link = |path: &str| {
        let (status, html) = request(base, path, &owner_auth);
        assert_eq!(status, 200);
        let data = super::integration_commands::field(&html, r#"data-sidebar=""#);
        let menu: Value = serde_json::from_str(&data.replace("&quot;", "\"")).unwrap();
        menu["current_menu_items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|group| group["id"] == "code_menu")
            .unwrap()["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|link| link["id"] == "files")
            .unwrap()["link"]
            .clone()
    };
    assert_eq!(repository_link("/alice/demo"), "/alice/demo/-/tree/main");
    let explicit = format!("{private}/tree/{ENCODED_REF}?ref_type=heads");
    assert_eq!(repository_link(&explicit), explicit);
    assert_eq!(
        request(base, &format!("{private}/raw/{file_tail}"), &[]).0,
        404
    );
    assert_eq!(
        request(base, &format!("{private}/blob/{file_tail}"), &owner_auth).0,
        200
    );
    for suffix in ["", ".diff", ".patch"] {
        let path = format!("{private}/commit/{old}{suffix}");
        assert_eq!(request(base, &path, &[]).0, 404, "{path}");
        assert_eq!(request(base, &path, &outsider_auth).0, 404, "{path}");
        assert_eq!(request(base, &path, &owner_auth).0, 200, "{path}");
    }

    let (status, project) = request(
        base,
        "/api/v4/projects",
        &[
            "--header",
            &owner.private,
            "--json",
            r#"{"name":"browser-exports","visibility":"public"}"#,
        ],
    );
    assert_eq!(status, 201, "{project}");
    let remote = format!("{base}/alice/browser-exports.git");
    let tag = format!("refs/tags/{REF}");
    git(&[
        "push",
        &remote,
        "main",
        &branch,
        &tag,
        "binary-side",
        "merge-check",
    ]);
    let public = "/alice/browser-exports/-";

    for sha in [initial, &old, &tip, &side, &merged] {
        let parents = String::from_utf8(git(&["show", "-s", "--format=%P", sha])).unwrap();
        let parent = parents.split_whitespace().next();
        let mut diff = match parent {
            Some(parent) => vec!["diff", parent, sha],
            None => vec!["diff-tree", "--root", "-r", "--no-commit-id", sha],
        };
        diff.extend(["--full-index", "--find-renames", "--patch", "--"]);
        let mut patch = vec!["format-patch", "--stdout", "--signature=GitLab"];
        let range;
        if let Some(parent) = parent {
            range = format!("{parent}..{sha}");
            patch.push(&range);
        } else {
            patch.extend(["--root", "-1", sha]);
        }
        patch.push("--");
        for (format, expected) in [("diff", git(&diff)), ("patch", git(&patch))] {
            for path in [
                format!("{public}/commit/{sha}.{format}"),
                format!("{public}/commit/{sha}?format={format}"),
                format!("{public}/commit/{}.{format}", &sha[..7]),
            ] {
                let (status, actual) = request_response(base, &path, &[], Some(headers_file));
                assert_eq!(status, 200, "{path}");
                let headers = fs::read_to_string(headers_file).unwrap();
                for (name, value) in [
                    ("Content-Type", "text/plain; charset=utf-8"),
                    ("Content-Disposition", "inline"),
                    ("X-Content-Type-Options", "nosniff"),
                ] {
                    assert_eq!(header_value(&headers, name), Some(value), "{path}");
                }
                assert!(
                    actual == expected,
                    "Git {format} bytes differ for {path}: expected {}, got {}",
                    expected.len(),
                    actual.len()
                );
            }
        }
    }
    for invalid in [
        &tip[..6],
        "main",
        "HEAD",
        "ffffffffffffffffffffffffffffffffffffffff",
    ] {
        assert_eq!(
            request(base, &format!("{public}/commit/{invalid}.diff"), &[]).0,
            404
        );
    }
    for (reference, query, expected) in [
        (ENCODED_REF, "?ref_type=heads", NEW),
        (ENCODED_REF, "?ref_type=tags", OLD),
        (old.as_str(), "", OLD),
        (tip.as_str(), "", NEW),
    ] {
        let path = format!("{public}/raw/{reference}/docs/{ENCODED_FILE}{query}");
        let (status, body) = request_bytes(base, &path, &[]);
        assert_eq!(status, 200, "{path}");
        assert_eq!(body.as_slice(), expected, "{path}");
    }
    let directory = format!("{public}/blob/{ENCODED_REF}/docs?ref_type=heads");
    let (status, headers, _) = request_with_headers(base, &directory, &[], headers_file);
    assert_eq!(status, 302);
    let tree = format!("{public}/tree/{ENCODED_REF}/docs?ref_type=heads");
    assert_eq!(header_value(&headers, "Location"), Some(tree.as_str()));
    assert_eq!(
        request(base, &format!("{public}/tree/{file_tail}"), &[]).0,
        404
    );
}

fn check_commits(
    base: &str,
    repo: &str,
    head: &str,
    project: &Value,
    info: &Value,
    accounts: [&GitAccount; 3],
) {
    let [owner, reader, outsider] = accounts;
    let commits = format!("{repo}/commits");
    let detail = get(base, &format!("{commits}/main"), reader);
    assert_eq!(detail["id"], head);
    assert_eq!(detail["parent_ids"], json!([]));
    assert_eq!(detail["message"].as_str().unwrap().trim(), "First commit");
    let list = get(
        base,
        &format!("{commits}?ref_name=v1&first_parent=True"),
        owner,
    );
    let basic = &list[0];
    assert_eq!(list.as_array().unwrap().len(), 1);
    assert_eq!(basic, &info["commit"]);
    for (key, value) in basic.as_object().unwrap() {
        assert_eq!(&detail[key], value, "{key}");
    }
    assert_eq!(
        detail["web_url"],
        format!("{base}/alice/demo/-/commit/{head}")
    );
    assert_eq!(
        info["web_url"],
        format!("{base}/alice/demo/-/tree/qa/topic")
    );
    assert_eq!(info["developers_can_push"], false);
    assert_eq!(info["developers_can_merge"], false);
    assert_eq!(detail["project_id"], project["id"]);
    assert_eq!(detail.get("status"), Some(&Value::Null));
    assert_eq!(detail.get("last_pipeline"), Some(&Value::Null));
    assert!(detail["stats"]["additions"].as_i64().unwrap() > 0);
    assert_eq!(detail["stats"]["deletions"], 0);
    let mut with_stats = basic.clone();
    with_stats["stats"] = detail["stats"].clone();
    assert_eq!(
        get(base, &format!("{commits}?with_stats=true"), reader),
        json!([with_stats])
    );
    assert_eq!(
        get(base, &format!("{commits}?with_stats=true&page=9"), reader),
        json!([])
    );
    let without_stats = get(base, &format!("{commits}/main?stats=false"), reader);
    assert!(without_stats.get("stats").is_none());
    assert_eq!(without_stats["id"], head);
    assert_eq!(
        get(base, &format!("{commits}?path=absent"), reader),
        json!([])
    );
    assert_eq!(
        request(base, &commits, &["--header", &outsider.private]).0,
        404
    );
    assert_eq!(
        request(
            base,
            &format!("{commits}/absent"),
            &["--header", &reader.private]
        )
        .0,
        404
    );
}
