use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, io::Write, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn web_comparison_exports_use_git_refs_and_repository_permissions() {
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
    let (_owner, owner) = account("owner");
    let (_reporter, reporter) = account("reporter");
    let (_outsider, outsider) = account("outsider");
    checked(postgres.forge().args(["grant-instance-admin", "owner"]));
    let (_app, base) = serve(postgres.forge(), root);
    let json_request = |method, route: &str, actor, data: Option<Value>, expected| {
        let mut options = vec!["--request", method, "--header", actor];
        let payload = data.map(|value| value.to_string());
        if let Some(payload) = &payload {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, route, &options);
        assert_eq!(status, expected, "unexpected {method} status");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let project = json_request(
        "POST",
        "/api/v4/projects",
        &owner,
        Some(json!({"name":"compare-export","visibility":"public","default_branch":"main"})),
        201,
    );
    let id = project["id"].as_i64().unwrap();
    let api = format!("/api/v4/projects/{id}");
    let account = json_request("GET", "/api/v4/user", &reporter, None, 200);
    json_request(
        "POST",
        &format!("{api}/members"),
        &owner,
        Some(json!({"user_id":account["id"],"access_level":20})),
        201,
    );
    let uuid = checked(Command::new("psql").args([
        "-d",
        postgres.dsn.as_str(),
        "-At",
        "-c",
        &format!("SELECT id FROM public.forge_projects WHERE api_id={id}"),
    ]));
    let bare = root.join("repos").join(format!(
        "{}.git",
        std::str::from_utf8(&uuid).unwrap().trim()
    ));
    let checkout = root.join("checkout");
    fs::create_dir(&checkout).unwrap();
    let git = |args: &[&str]| {
        checked(
            Command::new("git")
                .current_dir(&checkout)
                .args(args)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_AUTHOR_DATE", "2020-01-02T03:04:05+00:00")
                .env("GIT_COMMITTER_DATE", "2020-01-02T03:04:05+00:00"),
        )
    };
    let commit = |message: &str| {
        git(&["add", "-A"]);
        git(&[
            "-c",
            "user.name=Compare Fixture",
            "-c",
            "user.email=compare@example.invalid",
            "commit",
            "-m",
            message,
        ]);
        String::from_utf8(git(&["rev-parse", "HEAD"]))
            .unwrap()
            .trim()
            .to_owned()
    };
    git(&["init", "-b", "main"]);
    fs::write(checkout.join("story.txt"), "base marker\n").unwrap();
    commit("Demo base");
    git(&["branch", "feature/slash"]);
    fs::write(checkout.join("main-only.txt"), "only on main\n").unwrap();
    let from = commit("Diverge main");
    git(&["switch", "feature/slash"]);
    fs::write(
        checkout.join("story.txt"),
        "base marker\nfeature export marker\n",
    )
    .unwrap();
    let to = commit("Add feature marker");
    let bare = bare.to_str().unwrap();
    git(&["push", bare, "main:main", "feature/slash:feature/slash"]);
    let before = git(&["--git-dir", bare, "for-each-ref"]);
    let prefix = "/owner/compare-export/-/compare";
    let headers = root.join("response-headers");
    let export = |tail: &str, actor: Option<&str>, expected| {
        let mut args = vec!["--dump-header", headers.to_str().unwrap()];
        if let Some(actor) = actor {
            args.extend(["--header", actor]);
        }
        let (status, body) = request(&base, &format!("{prefix}/{tail}"), &args);
        assert_eq!(status, expected, "{tail}");
        let headers = fs::read_to_string(&headers).unwrap().to_ascii_lowercase();
        if status == 200 {
            for line in [
                "content-type: text/plain; charset=utf-8",
                "content-disposition: inline",
                "x-content-type-options: nosniff",
            ] {
                assert!(headers.contains(line), "{headers}");
            }
        } else {
            assert!(!body.contains("feature export marker"));
            if status == 302 {
                assert!(headers.contains("location: /users/sign_in"));
            }
        }
        body
    };
    for (separator, format, digest) in [
        (
            "...",
            "diff",
            "f3e9b0b6b353022387181c601fbb83646107c09ebd4fcc34756e7df0b4ecf4d1",
        ),
        (
            "..",
            "diff",
            "7ce972b2a3a69c2a423806f6982307e317c4544070441a7a3e2e8db90bd60185",
        ),
        (
            "...",
            "patch",
            "5a792987c55d181d80fed71c29c1b7f4427591f1616418c554e25ac7c3430e66",
        ),
        (
            "..",
            "patch",
            "5a792987c55d181d80fed71c29c1b7f4427591f1616418c554e25ac7c3430e66",
        ),
    ] {
        for range in [
            format!("{from}{separator}{to}"),
            format!("main{separator}feature/slash"),
            format!("main{separator}feature%2Fslash"),
        ] {
            let tail = format!("{range}?format={format}");
            for actor in [
                Some(owner.as_str()),
                Some(reporter.as_str()),
                Some(outsider.as_str()),
                None,
            ] {
                assert_eq!(
                    format!("{:x}", Sha256::digest(export(&tail, actor, 200))),
                    digest,
                    "{tail}"
                );
            }
        }
    }
    assert!(export("main...main?format=patch", None, 200).is_empty());
    export("main...unknown-ref?format=diff", None, 404);
    export(
        "main...feature/slash?format=diff&from_project_id=999999",
        Some(&owner),
        404,
    );
    json_request(
        "PUT",
        &api,
        &owner,
        Some(json!({"visibility":"private"})),
        200,
    );
    for format in ["diff", "patch"] {
        let tail = format!("main...feature%2Fslash?format={format}");
        export(&tail, Some(&owner), 200);
        export(&tail, Some(&reporter), 200);
        export(&tail, Some(&outsider), 404);
        export(&tail, None, 302);
    }
    let member = format!("{api}/members/{}", account["id"]);
    json_request(
        "PUT",
        &member,
        &owner,
        Some(json!({"access_level":10})),
        200,
    );
    for format in ["diff", "patch"] {
        export(
            &format!("main...feature%2Fslash?format={format}"),
            Some(&reporter),
            404,
        );
    }
    json_request(
        "PUT",
        &api,
        &owner,
        Some(json!({"visibility":"internal"})),
        200,
    );
    for format in ["diff", "patch"] {
        let tail = format!("main...feature%2Fslash?format={format}");
        assert!(export(&tail, Some(&reporter), 200).contains("feature export marker"));
        assert!(export(&tail, Some(&outsider), 200).contains("feature export marker"));
        export(&tail, None, 302);
    }
    let external = json_request(
        "PUT",
        &format!("/api/v4/users/{}", account["id"]),
        &owner,
        Some(json!({"external":true})),
        200,
    );
    assert_eq!(external["external"], true);
    for format in ["diff", "patch"] {
        export(
            &format!("main...feature%2Fslash?format={format}"),
            Some(&reporter),
            404,
        );
    }
    json_request(
        "PUT",
        &member,
        &owner,
        Some(json!({"access_level":20})),
        200,
    );
    for format in ["diff", "patch"] {
        let tail = format!("main...feature%2Fslash?format={format}");
        assert!(export(&tail, Some(&reporter), 200).contains("feature export marker"));
    }
    assert_eq!(git(&["--git-dir", bare, "for-each-ref"]), before);
}
