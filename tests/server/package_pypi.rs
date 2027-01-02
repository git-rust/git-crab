use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::io::Write;
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_python_distributions_negotiate_simple_api_and_verify_hashes() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "python-owner");
    let outsider = auth_for(&db, "python-outsider");
    let mut command = db.forge();
    command.env("FORGE_PYPI_PACKAGE_REQUESTS_FORWARDING", "false");
    let (_app, base) = serve(command, root.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"Python releases","path":"releases","visibility":"private"})),
        201,
    );
    let packages = format!("/api/v4/projects/{}/packages", project["id"]);
    let path = format!("{packages}/pypi");
    let auth = format!("@{}", owner.path().display());
    let simple = format!("{path}/simple/");
    let versions = format!("{simple}sample-check/");
    let get = |url: &str| request(&base, url, &["-H", &auth]);
    assert_eq!(request(&base, &simple, &[]).0, 401);
    let (status, html) = get(&simple);
    assert_eq!(status, 200);
    assert!(html.contains("<h1>Links for Python releases</h1>"));
    // Imported projects can have only the path and no separate display name.
    checked(Command::new("psql").args([
        "-d",
        db.dsn.as_str(),
        "-Atq",
        "-c",
        &format!(
            "UPDATE public.forge_projects SET display_name=NULL WHERE api_id={}",
            project["id"]
        ),
    ]));
    let (status, html) = get(&simple);
    assert_eq!(status, 200);
    assert!(html.contains("<h1>Links for releases</h1>"));
    api(&base, &simple, &outsider, "GET", None, 404);
    assert_eq!(get(&versions).0, 404);
    let mut file = tempfile::NamedTempFile::new().unwrap();
    let content = "wheel bytes";
    file.write_all(content.as_bytes()).unwrap();
    let digest = format!("{:x}", Sha256::digest(content.as_bytes()));
    let upload = |filename: &str, sha: &str| {
        request(
            &base,
            &path,
            &[
                "-H",
                &auth,
                "-F",
                "name=Sample.__Check",
                "-F",
                "version=1.2.3",
                "--form-string",
                "requires_python=>=3.10,<4",
                "-F",
                &format!("sha256_digest={sha}"),
                "-F",
                &format!("content=@{};filename={filename}", file.path().display()),
            ],
        )
        .0
    };
    let filename = "sample_check-1.2.3-py3-none-any.whl";
    assert_eq!(upload(filename, &"0".repeat(64)), 400);
    assert_eq!(get(&versions).0, 404);
    assert_eq!(upload(filename, &digest), 201);
    assert_eq!(upload(filename, &digest), 400);
    assert_eq!(upload("sample_check-1.2.3.tar.gz", &digest), 201);
    let read_json = |url: &str| {
        let (status, body) = request(
            &base,
            url,
            &[
                "-H",
                &auth,
                "-H",
                "Accept: application/vnd.pypi.simple.v1+json, text/html;q=0.1",
            ],
        );
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    assert_eq!(
        read_json(&simple),
        json!({"meta":{"api-version":"1.0"},"projects":[{"name":"sample-check"}]})
    );
    let entries = read_json(&versions);
    assert_eq!(entries["name"], "sample-check");
    assert_eq!(entries["files"].as_array().unwrap().len(), 2);
    let download = format!("{path}/files/{digest}/{filename}");
    assert_eq!(
        entries["files"][0],
        json!({
            "filename":filename,"url":format!("{base}{download}#sha256={digest}"),
            "hashes":{"sha256":digest},"requires-python":">=3.10,<4"
        })
    );
    let (status, html) = get(&versions);
    assert_eq!(status, 200);
    assert!(html.contains(&format!(r#"<a href="{base}{download}#sha256={digest}" data-requires-python="&gt;=3.10,&lt;4">{filename}</a>"#)));
    assert_eq!(get(&download), (200, content.to_owned()));
    assert_eq!(get(&download.replace(&digest, &"0".repeat(64))).0, 404);
    assert_eq!(request(&base, &download, &[]).0, 401);
    let list = api(
        &base,
        &format!("{packages}?package_type=pypi"),
        &owner,
        "GET",
        None,
        200,
    );
    assert_eq!(list.as_array().unwrap().len(), 1);
    assert_eq!(list[0]["version"], "1.2.3");
    api(
        &base,
        &format!("{packages}/{}", list[0]["id"]),
        &owner,
        "DELETE",
        None,
        204,
    );
    assert_eq!(get(&download).0, 404);
    assert_eq!(get(&versions).0, 404);
    assert_eq!(upload(filename, &digest), 201);
    checked(db.forge().args(["rotate-token", "python-owner"]));
    assert_eq!(get(&versions).0, 401);
    assert_eq!(get(&download).0, 401);
    assert_eq!(upload("sample_check-1.2.3.zip", &digest), 401);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn pypi_forwarding_uses_parent_policy_and_never_redirects_custom_tokens() {
    use base64::{Engine as _, engine::general_purpose::STANDARD};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "py-owner");
    let mut command = db.forge();
    command
        .env("FORGE_PYPI_PACKAGE_REQUESTS_FORWARDING", "true")
        .env("FORGE_LOCK_PYPI_PACKAGE_REQUESTS_FORWARDING", "false");
    let (_app, base) = serve(command, root.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"tools","path":"tools","visibility":"private"})),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"dist","namespace_id":group["id"],"visibility":"private"})),
        201,
    );
    let simple = format!("/api/v4/projects/{}/packages/pypi/simple", project["id"]);
    let header = format!("@{}", owner.path().display());
    let missed = |name: &str| {
        request(
            &base,
            &format!("{simple}/{name}/?extra=never-forward"),
            &["-H", &header, "-i"],
        )
    };
    let (status, response) = missed("No.Distribution");
    assert_eq!(status, 302);
    assert!(
        response
            .to_ascii_lowercase()
            .contains("location: https://pypi.org/simple/no.distribution/\r\n")
    );
    assert!(
        response
            .to_ascii_lowercase()
            .contains("referrer-policy: no-referrer")
    );
    assert!(!response.contains("never-forward"));
    assert_eq!(missed("a%2Fb").0, 404);
    assert_eq!(request(&base, &format!("{simple}/missing"), &[]).0, 401);
    let auth = std::fs::read_to_string(owner.path()).unwrap();
    let credentials = STANDARD
        .decode(auth.trim().strip_prefix("Authorization: Basic ").unwrap())
        .unwrap();
    let mut pat = tempfile::NamedTempFile::new().unwrap();
    let credentials = std::str::from_utf8(&credentials).unwrap();
    writeln!(
        pat,
        "Private-Token: {}",
        credentials.split_once(':').unwrap().1
    )
    .unwrap();
    api(&base, &format!("{simple}/missing"), &pat, "GET", None, 404);
    let update = |input: Value| {
        let data = api(
            &base,
            "/api/graphql",
            &owner,
            "POST",
            Some(json!({
                "query":"mutation ($input: UpdateNamespacePackageSettingsInput!) {
                updateNamespacePackageSettings(input: $input) { errors packageSettings {
                    pypiPackageRequestsForwarding pypiPackageRequestsForwardingLocked
                    lockPypiPackageRequestsForwarding npmPackageRequestsForwarding
                } } }",
                "variables":{"input":input}
            })),
            200,
        );
        assert!(data.get("errors").is_none(), "{data}");
        data["data"]["updateNamespacePackageSettings"].clone()
    };
    let parent = update(
        json!({"namespacePath":"tools","pypiPackageRequestsForwarding":false,"lockPypiPackageRequestsForwarding":true}),
    );
    assert_eq!(parent["errors"], json!([]));
    assert_eq!(
        parent["packageSettings"]["pypiPackageRequestsForwarding"],
        false
    );
    assert_eq!(
        parent["packageSettings"]["lockPypiPackageRequestsForwarding"],
        true
    );
    assert_eq!(
        parent["packageSettings"]["npmPackageRequestsForwarding"],
        true
    );
    assert_eq!(missed("sample").0, 404);
    let reject = update(json!({"namespacePath":"tools/dist","pypiPackageRequestsForwarding":true}));
    assert_eq!(
        reject["errors"],
        json!([
            "Pypi package requests forwarding cannot be changed because it is locked by an ancestor"
        ])
    );
    let child = update(json!({"namespacePath":"tools/dist","npmPackageRequestsForwarding":false}));
    assert_eq!(child["errors"], json!([]));
    assert_eq!(
        child["packageSettings"]["pypiPackageRequestsForwardingLocked"],
        true
    );
    assert_eq!(
        child["packageSettings"]["npmPackageRequestsForwarding"],
        false
    );
    let reset = update(
        json!({"namespacePath":"tools","lockPypiPackageRequestsForwarding":false,"pypiPackageRequestsForwarding":null}),
    );
    assert_eq!(reset["errors"], json!([]));
    assert_eq!(
        reset["packageSettings"].get("pypiPackageRequestsForwarding"),
        Some(&Value::Null)
    );
    assert_eq!(missed("sample").0, 302);
}
