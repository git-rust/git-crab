use super::{MEMBER, POLICIES, PROJECT, create_project, denied, revision, set_role};
use crate::{Api, GitAccount, Postgres, checked, request_bytes, serve};
use rand::{Rng, SeedableRng, rngs::StdRng};
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command, thread};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn applies_repository_access_and_ref_guards_over_git_smart_http() {
    let root = tempfile::Builder::new()
        .prefix("forge-git-http-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let [owner, reader, outsider] =
        ["alice", "reader", "other"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let [owner_api, reader_api, outsider_api] =
        [&owner, &reader, &outsider].map(|account| Api::new(&base, account));
    let remote = format!("{base}/alice/demo.git");
    let upload = "/alice/demo.git/info/refs?service=git-upload-pack";
    let receive = "/alice/demo.git/info/refs?service=git-receive-pack";
    create_project(owner_api);
    set_role(owner_api, "reader");
    for (account, path, status) in [(&outsider, upload, 404), (&reader, receive, 403)] {
        assert_eq!(
            request_bytes(&base, path, &["--header", &account.basic]).0,
            status
        );
    }
    reader_api.expect("POST", "/alice/demo.git/git-receive-pack", None, 403);
    assert_eq!(
        request_bytes(&base, upload, &["--header", &owner.basic, "--head"]).0,
        403
    );
    reader_api.expect("PUT", MEMBER, Some(json!({"role": "writer"})), 403);

    let work = root.join("source");
    checked(owner.git(root).args(["init", "-b", "main"]).arg(&work));
    checked(owner.git(&work).args(["remote", "add", "origin", &remote]));
    fs::create_dir(work.join("docs")).unwrap();
    fs::write(work.join("README.md"), "hello from Rust\n").unwrap();
    fs::write(work.join("docs/тест #1.txt"), "test & <file>\n").unwrap();
    let mut sample = vec![0; 2 * 1024 * 1024];
    StdRng::seed_from_u64(42).fill_bytes(&mut sample);
    fs::write(work.join("sample.bin"), sample).unwrap();
    checked(owner.git(&work).args(["add", "."]));
    checked(owner.git(&work).args(["commit", "-m", "First commit"]));
    checked(owner.git(&work).args(["branch", "topic"]));
    checked(owner.git(&work).args(["tag", "-a", "v1", "-m", "Release"]));
    checked(owner.git(&work).args([
        "-c",
        "http.postBuffer=4096",
        "push",
        "--atomic",
        "origin",
        "main",
        "topic",
        "v1",
    ]));
    let first = revision(&owner, &work, "HEAD");
    denied(outsider.git(root).args(["ls-remote", &remote]), "");

    for version in [0, 1, 2] {
        let trace = root.join(format!("packets-{version}"));
        let clone = root.join(format!("clone-{version}"));
        checked(
            reader
                .git(root)
                .env("GIT_TRACE_PACKET", &trace)
                .args([
                    "-c",
                    &format!("protocol.version={version}"),
                    "clone",
                    "--depth=1",
                    remote.strip_suffix(".git").unwrap(),
                ])
                .arg(&clone),
        );
        assert_eq!(revision(&reader, &clone, "HEAD"), first);
        assert_eq!(
            checked(
                reader
                    .git(&clone)
                    .args(["rev-parse", "--is-shallow-repository"])
            ),
            b"true\n"
        );
        if version != 0 {
            assert!(
                fs::read_to_string(trace)
                    .unwrap()
                    .contains(&format!("version {version}"))
            );
        }
    }

    denied(
        reader
            .git(&work)
            .args(["push", "origin", "HEAD:refs/heads/no-write"]),
        "",
    );
    set_role(owner_api, "writer");
    checked(
        reader
            .git(&work)
            .args(["push", "origin", "HEAD:refs/heads/reader-work"]),
    );
    fs::write(work.join("README.md"), "second revision\n").unwrap();
    checked(owner.git(&work).args(["commit", "-am", "Second commit"]));
    let tip = revision(&owner, &work, "HEAD");
    checked(owner.git(&work).args(["push", "origin", "main"]));
    let clone = root.join("clone-2");
    checked(reader.git(&clone).args(["fetch", "origin"]));
    assert_eq!(revision(&reader, &clone, "origin/main"), tip);

    check_legacy_read(reader_api, outsider_api, &tip);
    check_ref_guards(&base, &work, &owner, &reader, outsider_api, &first);

    owner_api.expect("DELETE", MEMBER, None, 204);
    assert_eq!(
        request_bytes(&base, upload, &["--header", &reader.basic]).0,
        404
    );

    owner_api.post(
        "/api/v4/projects",
        json!({"name": "public", "visibility": "public"}),
    );
    let public = format!("{base}/alice/public.git");
    checked(owner.git(&work).args(["push", &public, "main"]));
    assert_eq!(
        checked(
            Command::new("git")
                .current_dir(root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_TERMINAL_PROMPT", "0")
                .env_remove("GIT_CONFIG_COUNT")
                .env_remove("GIT_CONFIG_PARAMETERS")
                .args(["ls-remote", &public, "refs/heads/main"])
        ),
        format!("{tip}\trefs/heads/main\n").as_bytes()
    );
    check_public_push_denial(&base, root, &outsider);
    denied(
        outsider
            .git(&work)
            .args(["push", &public, "HEAD:refs/heads/nonmember"]),
        "",
    );
    assert!(
        checked(
            owner
                .git(&work)
                .args(["ls-remote", &public, "refs/heads/nonmember"])
        )
        .is_empty()
    );
}

fn check_public_push_denial(base: &str, root: &Path, outsider: &GitAccount) {
    let discovery = "/alice/public.git/info/refs?service=git-receive-pack";
    let header = ["--header", &outsider.basic];
    assert_eq!(request_bytes(base, discovery, &[]).0, 401);
    assert_eq!(
        request_bytes(
            base,
            "/alice/public.git/info/refs?service=git-upload-pack",
            &header
        )
        .0,
        200
    );
    for project in ["demo", "missing"] {
        let path = format!("/alice/{project}.git/info/refs?service=git-receive-pack");
        assert_eq!(request_bytes(base, &path, &header).0, 404);
    }
    for (method, path) in [
        ("GET", discovery),
        ("POST", "/alice/public.git/git-receive-pack"),
    ] {
        let (status, headers, body) = crate::request_with_headers(
            base,
            path,
            &["--header", &outsider.basic, "-X", method],
            &root.join("receive-headers"),
        );
        assert_eq!(status, 403, "{method}");
        assert!(
            headers
                .to_ascii_lowercase()
                .contains("content-type: text/plain")
        );
        assert_eq!(body, "You are not allowed to push code to this project.");
    }
}

fn check_legacy_read(reader: Api<'_>, outsider: Api<'_>, tip: &str) {
    let prefix = format!("{PROJECT}/repository");
    let read = |path| reader.get(&format!("{prefix}/{path}"));
    outsider.expect("GET", &format!("{prefix}/tree"), None, 404);
    let refs = read("refs");
    let refs = refs.as_array().unwrap();
    for reference in ["refs/tags/v1", "refs/heads/topic"] {
        assert!(refs.contains(&json!(reference)));
    }
    let tree = read("tree");
    assert_eq!(tree["entries"][0]["name"], "docs");
    assert_eq!(tree["commit"], tip);
    let file = read("file?ref=refs%2Ftags%2Fv1&path=docs%2F%D1%82%D0%B5%D1%81%D1%82%20%231.txt");
    assert_eq!(file["text"], "test & <file>\n");
    assert_eq!(read("file?path=sample.bin").get("text"), Some(&Value::Null));
    for path in ["tree?path=missing", "tree?ref=refs/heads/absent"] {
        reader.expect("GET", &format!("{prefix}/{path}"), None, 404);
    }
    let commits = read("commits");
    let titles: Vec<_> = commits
        .as_array()
        .unwrap()
        .iter()
        .map(|commit| commit["title"].as_str().unwrap())
        .collect();
    assert_eq!(titles, ["Second commit", "First commit"]);
}

fn check_ref_guards(
    base: &str,
    work: &Path,
    owner: &GitAccount,
    reader: &GitAccount,
    outsider: Api<'_>,
    first: &str,
) {
    let tree = revision(owner, work, &format!("{first}^{{tree}}"));
    let candidates = ["left", "right"].map(|label| {
        String::from_utf8(checked(owner.git(work).args([
            "commit-tree",
            &tree,
            "-p",
            first,
            "-m",
            label,
        ])))
        .unwrap()
        .trim()
        .to_owned()
    });
    checked(owner.git(work).args([
        "push",
        "origin",
        &format!("{first}:refs/heads/race"),
        &format!("{first}:refs/heads/review-base"),
    ]));
    let results = thread::scope(|scope| {
        let pushes = candidates.each_ref().map(|commit| {
            scope.spawn(move || {
                owner
                    .git(work)
                    .args(["push", "origin", &format!("{commit}:refs/heads/race")])
                    .output()
                    .unwrap()
            })
        });
        pushes.map(|job| job.join().unwrap())
    });
    let accepted: Vec<_> = results
        .iter()
        .enumerate()
        .filter(|(_, output)| output.status.success())
        .collect();
    assert_eq!(accepted.len(), 1, "{results:?}");
    let winner = accepted[0].0;
    let refs = checked(
        reader
            .git(work)
            .args(["ls-remote", "origin", "refs/heads/race"]),
    );
    assert_eq!(
        refs,
        format!("{}\trefs/heads/race\n", candidates[winner]).as_bytes()
    );

    let owner_api = Api::new(base, owner);
    let reader_api = Api::new(base, reader);
    let protect = |api: Api<'_>, pattern, status| {
        api.expect("PUT", POLICIES, Some(json!({"pattern": pattern})), status);
    };
    assert_eq!(
        reader_api.get(POLICIES),
        json!({"patterns": [], "can_manage": false})
    );
    reader_api.expect("GET", &format!("{PROJECT}/members"), None, 403);
    outsider.expect("GET", POLICIES, None, 404);
    protect(reader_api, "main", 403);
    protect(owner_api, "bad name", 400);
    thread::scope(|scope| {
        let writes = ["review-base", "release/*", "review-base"]
            .map(|pattern| scope.spawn(move || protect(owner_api, pattern, 204)));
        for write in writes {
            write.join().unwrap();
        }
    });
    let rules = owner_api.get(POLICIES);
    assert_eq!(rules["patterns"], json!(["release/*", "review-base"]));
    for operation in [
        vec!["HEAD:refs/heads/review-base"],
        vec!["--delete", "review-base"],
        vec![
            "--force",
            &format!("{}:refs/heads/review-base", candidates[1 - winner]),
        ],
        vec![
            "HEAD:refs/heads/release/2026/stable",
            "HEAD:refs/heads/free-ref",
        ],
    ] {
        denied(
            owner.git(work).args(["push", "origin"]).args(&operation),
            "protected branch",
        );
    }
    let refs = checked(
        reader
            .git(work)
            .args(["ls-remote", "origin", "refs/heads/free-ref"]),
    );
    assert!(refs.is_empty());
    denied(
        owner.git(work).args(["push", "origin", "--delete", "main"]),
        "",
    );
    checked(
        reader
            .git(work)
            .args(["push", "origin", "HEAD:refs/tags/release/test"]),
    );
}
