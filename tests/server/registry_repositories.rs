use super::{Postgres, checked, request, serve};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, curl and openssl"]
fn registry_repositories_follow_push_grants_and_project_visibility() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let write_header = |kind: &str, value: &str| {
            let file = root.path().join(format!("{user}-{kind}"));
            fs::write(&file, format!("Authorization: {value}\n")).unwrap();
            format!("@{}", file.display())
        };
        (
            write_header("api", &format!("Bearer {}", token.trim())),
            write_header(
                "registry",
                &format!(
                    "Basic {}",
                    STANDARD.encode(format!("{user}:{}", token.trim()))
                ),
            ),
        )
    };
    let (owner, owner_registry) = credential("owner");
    let (reporter, reporter_registry) = credential("reporter");
    let (outsider, outsider_registry) = credential("outsider");
    let key = root.path().join("registry.key");
    let cert = root.path().join("registry.crt");
    checked(
        Command::new("openssl")
            .args([
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-noenc",
                "-subj",
                "/CN=forge-test-registry",
                "-days",
                "1",
                "-keyout",
            ])
            .arg(&key)
            .arg("-out")
            .arg(&cert),
    );

    let server = |root: &Path| {
        let mut command = postgres.forge();
        command
            .env("FORGE_REGISTRY_KEY_FILE", &key)
            .env("FORGE_REGISTRY_CERT_FILE", &cert)
            .env("FORGE_REGISTRY_ISSUER", "forge-test-registry")
            .env(
                "FORGE_REGISTRY_PUBLIC_URL",
                "https://registry.example.test:5050",
            );
        serve(command, root)
    };
    let (app, base) = server(root.path());
    let call = |path: &str, options: &[&str], expected: u16| {
        let (status, body) = request(&base, &format!("/api/v4{path}"), options);
        assert_eq!(status, expected, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let post = |path: &str, payload: Value| {
        call(
            path,
            &["--header", &owner, "--json", &payload.to_string()],
            201,
        )
    };
    let registry_actions = |path: &str, header: &str| {
        let query = url::form_urlencoded::Serializer::new(String::new())
            .append_pair("service", "container_registry")
            .append_pair("scope", &format!("repository:{path}:pull,push"))
            .finish();
        let options: &[&str] = if header.is_empty() {
            &[]
        } else {
            &["--header", header]
        };
        let (status, response) = request(&base, &format!("/jwt/auth?{query}"), options);
        assert_eq!(status, 200);
        let response: Value = serde_json::from_str(&response).unwrap();
        let encoded = response["token"]
            .as_str()
            .unwrap()
            .split('.')
            .nth(1)
            .unwrap();
        let token: Value =
            serde_json::from_slice(&URL_SAFE_NO_PAD.decode(encoded).unwrap()).unwrap();
        assert_eq!(token["iss"], "forge-test-registry");
        assert_eq!(token["aud"], "container_registry");
        let grants = token["access"].as_array().unwrap();
        assert!(grants.len() <= 1);
        for grant in grants {
            assert_eq!(grant["type"], "repository");
            assert_eq!(grant["name"], path);
        }
        token["access"][0]["actions"].clone()
    };

    let group = post(
        "/groups",
        json!({"name":"target","path":"target","visibility":"private"}),
    );
    let project = post("/projects", json!({"name":"demo","visibility":"private"}));
    let public = post("/projects", json!({"name":"another","visibility":"public"}));
    let path = format!("/projects/{}", project["id"]);
    let list = format!("{path}/registry/repositories");
    let public_list = format!("/projects/{}/registry/repositories", public["id"]);
    post(
        &format!("{path}/members"),
        json!({"username":"reporter","access_level":20}),
    );

    assert_eq!(call(&list, &["--header", &reporter], 200), json!([]));
    call(&list, &[], 404);
    call(&list, &["--header", &outsider], 404);
    assert_eq!(call(&public_list, &[], 200), json!([]));
    let detail = call(
        &format!("/projects/{}", public["id"]),
        &["--header", &outsider],
        200,
    );
    assert_eq!(detail["container_registry_access_level"], "enabled");
    assert_eq!(detail["container_registry_enabled"], true);

    let imported = post(
        "/projects",
        json!({"name":"imported-oci","visibility":"public"}),
    );
    let imported_path = format!("/projects/{}", imported["id"]);
    let imported_list = format!("{imported_path}/registry/repositories");
    post(
        &format!("{imported_path}/members"),
        json!({"username":"reporter","access_level":20}),
    );
    let source = root.path().join("registry-policy-export");
    fs::create_dir(&source).unwrap();
    let project_api = source.join("project.json");
    let feature = source.join("project_feature.ndjson");
    let import_visibility = |name, source_id, dry| {
        let mut command = postgres.forge();
        command
            .args([
                "import-project-policies",
                "--owner",
                "owner",
                "--name",
                name,
            ])
            .arg("--source-project")
            .arg(source_id)
            .arg("--source")
            .arg(&source)
            .arg("--project-api")
            .arg(&project_api);
        if dry {
            command.arg("--dry-run");
        }
        command.output().unwrap()
    };
    let visibility_report = |name, source_id, dry| {
        let output = import_visibility(name, source_id, dry);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        serde_json::from_slice::<Value>(&output.stdout).unwrap()["fields"]["container_registry_access_level"].clone()
    };
    fs::write(
        &project_api,
        r#"{"id":42,"ci_pipeline_variables_minimum_override_role":"maintainer"}"#,
    )
    .unwrap();
    assert_eq!(
        visibility_report("imported-oci", "42", false)["status"],
        "source_value_absent"
    );
    assert_eq!(registry_actions("owner/imported-oci", ""), json!(["pull"]));
    fs::write(
        &project_api,
        r#"{"id":42,"container_registry_access_level":"private"}"#,
    )
    .unwrap();
    fs::write(
        &feature,
        r#"{"project_id":42,"container_registry_access_level":10}"#,
    )
    .unwrap();
    let private_report = json!({"source":"private","target":"private","status":"matched"});
    assert_eq!(
        visibility_report("imported-oci", "42", true),
        private_report
    );
    assert_eq!(registry_actions("owner/imported-oci", ""), json!(["pull"]));
    assert_eq!(
        visibility_report("imported-oci", "42", false),
        private_report
    );
    assert_eq!(
        visibility_report("imported-oci", "42", false),
        private_report
    );
    assert_eq!(registry_actions("owner/imported-oci", ""), Value::Null);
    assert_eq!(
        registry_actions("owner/imported-oci", &outsider_registry),
        Value::Null
    );
    assert_eq!(
        registry_actions("owner/imported-oci", &reporter_registry),
        json!(["pull"])
    );
    call(&imported_list, &[], 403);
    call(&imported_list, &["--header", &reporter], 200);
    call(
        &imported_path,
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--json",
            r#"{"container_registry_access_level":"disabled"}"#,
        ],
        200,
    );
    assert_eq!(
        visibility_report("imported-oci", "42", false)["status"],
        "local_value_changed"
    );
    assert_eq!(
        registry_actions("owner/imported-oci", &reporter_registry),
        Value::Null
    );
    call(&imported_list, &["--header", &owner], 403);
    fs::write(
        &project_api,
        r#"{"id":42,"container_registry_access_level":"enabled"}"#,
    )
    .unwrap();
    assert!(
        !import_visibility("imported-oci", "42", false)
            .status
            .success()
    );

    post(
        "/projects",
        json!({"name":"disabled-oci","visibility":"public"}),
    );
    fs::write(&project_api, r#"{"id":43}"#).unwrap();
    fs::write(
        &feature,
        r#"{"project_id":43,"container_registry_access_level":0}"#,
    )
    .unwrap();
    assert_eq!(
        visibility_report("disabled-oci", "43", false),
        json!({"source":"disabled","target":"disabled","status":"matched"})
    );
    assert_eq!(
        registry_actions("owner/disabled-oci", &owner_registry),
        Value::Null
    );

    assert_eq!(
        registry_actions("owner/demo/unwritten", &reporter_registry),
        json!(["pull"])
    );
    assert_eq!(call(&list, &["--header", &owner], 200), json!([]));
    for name in [
        "owner/demo",
        "owner/demo/tools",
        "owner/demo/tools/cache",
        "owner/demo/tools",
    ] {
        assert_eq!(
            registry_actions(name, &owner_registry),
            json!(["pull", "push"])
        );
    }
    let entries = call(&list, &["--header", &reporter], 200);
    assert_eq!(entries.as_array().unwrap().len(), 3);
    assert_eq!(entries[0]["name"], "");
    assert_eq!(entries[1]["name"], "tools");
    assert_eq!(
        entries[1]["location"],
        "registry.example.test:5050/owner/demo/tools"
    );
    assert_eq!(entries[2]["name"], "tools/cache");
    assert_eq!(entries[2]["project_id"], project["id"]);
    let second = call(
        "/projects/owner%2Fdemo/registry/repositories?page=2&per_page=1",
        &["--header", &owner],
        200,
    );
    assert_eq!(second, json!([entries[1]]));

    let nested = "owner/demo/tools/cache";
    assert_eq!(
        registry_actions(nested, &reporter_registry),
        json!(["pull"])
    );
    assert_eq!(registry_actions(nested, &outsider_registry), Value::Null);
    assert_eq!(registry_actions(nested, ""), Value::Null);
    let id = call("/user", &["--header", &reporter], 200)["id"].clone();
    assert_eq!(
        request(
            &base,
            &format!("/api/v4{path}/members/{id}"),
            &["--header", &owner, "-X", "DELETE"]
        )
        .0,
        204
    );
    assert_eq!(registry_actions(nested, &reporter_registry), Value::Null);
    call(&list, &["--header", &reporter], 404);
    assert_eq!(call(&list, &["--header", &owner], 200), entries);

    call(
        &format!("{path}/archive"),
        &["--header", &owner, "-X", "POST"],
        201,
    );
    assert_eq!(
        registry_actions("owner/demo/archived", &owner_registry),
        json!(["pull"])
    );
    assert_eq!(call(&list, &["--header", &owner], 200), entries);
    call(
        &format!("{path}/unarchive"),
        &["--header", &owner, "-X", "POST"],
        201,
    );
    call(
        &format!("{path}/transfer"),
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--json",
            &json!({"namespace":group["id"]}).to_string(),
        ],
        409,
    );
    assert_eq!(call(&list, &["--header", &owner], 200), entries);
    let public_move = format!("/projects/{}/transfer", public["id"]);
    let moved = call(
        &public_move,
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--json",
            &json!({"namespace":group["id"]}).to_string(),
        ],
        200,
    );
    assert_eq!(moved["path_with_namespace"], "target/another");
    call(&path, &["--header", &owner, "-X", "DELETE"], 202);
    call(&list, &["--header", &owner], 404);
    drop(app);

    let mut disabled = postgres.forge();
    for variable in [
        "FORGE_REGISTRY_KEY_FILE",
        "FORGE_REGISTRY_CERT_FILE",
        "FORGE_REGISTRY_ISSUER",
        "FORGE_REGISTRY_PUBLIC_URL",
    ] {
        disabled.env_remove(variable);
    }
    let (_app, disabled) = serve(disabled, root.path());
    assert_eq!(
        request(&disabled, &format!("/api/v4{public_list}"), &[]).0,
        404
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, psql and curl"]
fn registry_repository_sidecar_preserves_ids_and_sequence() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let token =
        String::from_utf8(checked(postgres.forge().args(["create-user", "owner"]))).unwrap();
    let header = root.path().join("owner");
    fs::write(&header, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
    let authorization = format!("@{}", header.display());
    let (_app, base) = serve(postgres.forge(), root.path());
    for name in ["demo", "other"] {
        let (status, body) = request(
            &base,
            "/api/v4/projects",
            &[
                "--header",
                &authorization,
                "--json",
                &json!({"name":name}).to_string(),
            ],
        );
        assert_eq!(status, 201, "{body}");
    }

    let inventory = root.path().join("registry.ndjson");
    let source = root.path().join("source");
    fs::create_dir(&source).unwrap();
    let write = |rows: &[(i64, i64, &str, &str)]| {
        let rows: Vec<_> = rows
            .iter()
            .map(|(id, project, name, created_at)| {
                json!({"id":id,"project_id":project,"name":name,"created_at":created_at})
                    .to_string()
            })
            .collect();
        fs::write(&inventory, rows.join("\n") + "\n").unwrap();
    };
    let import = |project: &str, dry_run: bool| {
        let mut command = postgres.forge();
        command
            .args([
                "import-project-policies",
                "--owner",
                "owner",
                "--name",
                project,
                "--source-project",
                "42",
                "--source",
            ])
            .arg(&source)
            .arg("--registry-repositories")
            .arg(&inventory);
        if dry_run {
            command.arg("--dry-run");
        }
        command.output().unwrap()
    };
    let sql = |statement: &str| {
        let mut command = Command::new("psql");
        command.args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            postgres.dsn.as_str(),
            "-c",
            statement,
        ]);
        String::from_utf8(checked(&mut command))
            .unwrap()
            .trim()
            .to_owned()
    };
    let assert_report = |output: std::process::Output, inserted: usize, matched: usize| {
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(result["registry_repositories"]["inserted"], inserted);
        assert_eq!(result["registry_repositories"]["matched"], matched);
    };
    let created = "2024-01-02T03:04:05.123456Z";
    let repos = "container_registry_repositories";
    let sequence = "container_registry_repositories_id_seq";
    write(&[(91, 42, "", created), (114, 42, "tools/cache", created)]);
    assert_report(import("demo", true), 2, 0);
    assert_eq!(sql(&format!("SELECT count(*) FROM {repos}")), "0");
    assert_eq!(
        sql(&format!("SELECT last_value,is_called FROM {sequence}")),
        "1|f"
    );
    assert_report(import("demo", false), 2, 0);
    assert_report(import("demo", false), 0, 2);
    assert_eq!(
        sql(&format!(
            "SELECT id || ':' || name FROM {repos} ORDER BY id"
        )),
        "91:\n114:tools/cache"
    );

    let new_repository = |name| {
        sql(&format!(
            "INSERT INTO {repos}(project_id,name) SELECT id,'{name}' FROM public.forge_projects WHERE name='demo' RETURNING id"
        ))
    };
    assert_eq!(new_repository("local"), "115");
    assert!(!import("other", false).status.success());
    write(&[(113, 42, "tools/cache", created)]);
    assert!(!import("demo", false).status.success());
    write(&[(200, 21, "foreign-source", created)]);
    assert!(!import("demo", false).status.success());
    write(&[(200, 42, "a", created), (200, 42, "b", created)]);
    assert!(!import("demo", false).status.success());
    write(&[(200, 42, "a/../b", created)]);
    assert!(!import("demo", false).status.success());
    write(&[(91, 42, "", "2024-01-02T03:04:05.123457Z")]);
    assert!(!import("demo", false).status.success());
    write(&[(200, 42, "submicrosecond", "2024-01-02T03:04:05.123456789Z")]);
    assert!(!import("demo", false).status.success());
    write(&[(80, 42, "earlier", created)]);
    assert_report(import("demo", false), 1, 0);
    assert_eq!(new_repository("after-earlier"), "116");
    write(&[(301, 42, "case-when-not-called", created)]);
    sql(&format!("ALTER SEQUENCE {sequence} RESTART WITH 500"));
    assert_report(import("demo", true), 1, 0);
    assert_report(import("demo", false), 1, 0);
    assert_eq!(new_repository("after-reservation"), "500");
}

fn expected_expiration_policy(project: &Value) -> serde_json::Result<Value> {
    let created: chrono::DateTime<chrono::Utc> =
        serde_json::from_value(project["created_at"].clone())?;
    Ok(json!({
        "enabled": false, "cadence": "1d", "keep_n": 10, "older_than": "90d",
        "name_regex": ".*", "name_regex_keep": null,
        "next_run_at": created + chrono::TimeDelta::days(1),
    }))
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn project_registry_fields_follow_viewer_access_without_a_signer() -> std::io::Result<()> {
    use super::deploy_keys::{api, auth_for};

    let root = tempfile::tempdir()?;
    let postgres = Postgres::start(root.path());
    let owner = auth_for(&postgres, "owner");
    let reporter = auth_for(&postgres, "reporter");
    let guest = auth_for(&postgres, "guest");
    let outsider = auth_for(&postgres, "outsider");
    let mut command = postgres.forge();
    command
        .env_remove("FORGE_REGISTRY_KEY_FILE")
        .env_remove("FORGE_REGISTRY_CERT_FILE")
        .env_remove("FORGE_REGISTRY_ISSUER")
        .env_remove("FORGE_REGISTRY_PUBLIC_URL")
        .env_remove("FORGE_REGISTRY_API_URL");
    let (_app, base) = serve(command, root.path());
    for (level, visibility, enabled) in [
        ("enabled", "private", true),
        ("disabled", "public", false),
        ("private", "public", true),
    ] {
        let project = api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({
                "name": format!("registry-{level}"),
                "visibility": visibility,
                "container_registry_access_level": level,
            })),
            201,
        );
        let default_policy = expected_expiration_policy(&project)?;
        let check = |row: &Value, available: bool| {
            assert_eq!(row["container_registry_access_level"], level);
            assert_eq!(row["container_registry_enabled"], available);
            assert_eq!(row["container_expiration_policy"], default_policy);
        };
        check(&project, enabled);
        let check_brief = |row: &Value| {
            assert_eq!(row["id"], project["id"]);
            assert!(row.get("container_registry_access_level").is_none());
            assert!(row.get("container_registry_enabled").is_none());
            assert!(row.get("container_expiration_policy").is_none());
        };
        let path = format!("/api/v4/projects/{}", project["id"]);
        for (username, access) in [("reporter", 20), ("guest", 10)] {
            api(
                &base,
                &format!("{path}/members"),
                &owner,
                "POST",
                Some(json!({"username": username, "access_level": access})),
                201,
            );
        }
        let get = |user| api(&base, &path, user, "GET", None, 200);
        for _ in 0..2 {
            check(&get(&owner), enabled);
        }
        check(&get(&reporter), enabled);
        if visibility == "private" {
            api(&base, &path, &outsider, "GET", None, 404);
        } else {
            check(&get(&outsider), false);
            check(&get(&guest), false);
            let (status, body) = request(&base, &path, &[]);
            assert_eq!(status, 200);
            check_brief(&serde_json::from_str(&body)?);
        }
        let simple = api(
            &base,
            &format!("/api/v4/projects?search=registry-{level}&simple=true"),
            &owner,
            "GET",
            None,
            200,
        );
        check_brief(&simple[0]);
    }
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn disabled_container_expiration_policy_import_is_read_only() -> std::io::Result<()> {
    let root = tempfile::tempdir()?;
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let reporter = credential("reporter");
    let outsider = credential("outsider");
    let (_app, base) = serve(postgres.forge(), root.path());
    let api = |path: &str, headers: &[&str], expected: u16| {
        let (status, body) = request(&base, &format!("/api/v4{path}"), headers);
        assert_eq!(status, expected, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let public = api(
        "/projects",
        &[
            "--header",
            &owner,
            "--json",
            r#"{"name":"public-demo","visibility":"public"}"#,
        ],
        201,
    );
    let private = api(
        "/projects",
        &[
            "--header",
            &owner,
            "--json",
            r#"{"name":"private-demo","visibility":"private"}"#,
        ],
        201,
    );
    let public_path = format!("/projects/{}", public["id"]);
    let private_path = format!("/projects/{}", private["id"]);
    api(
        &format!("{private_path}/members"),
        &[
            "--header",
            &owner,
            "--json",
            r#"{"username":"reporter","access_level":20}"#,
        ],
        201,
    );

    let source = root.path().join("source");
    fs::create_dir(&source).unwrap();
    let policy = json!({
        "enabled":false,"cadence":"14d","keep_n":null,"older_than":null,
        "name_regex":"drop-.*","name_regex_keep":"[","next_run_at":"2030-01-02T03:04:05.001Z"
    });
    let fixture = source.join("container_expiration_policy.ndjson");
    let snapshot = root.path().join("project.json");
    let export = |source_project, desired: &Value| {
        let mut row = desired.clone();
        row["project_id"] = json!(source_project);
        row["created_at"] = json!("2024-01-01T04:05:06Z");
        fs::write(&fixture, row.to_string()).unwrap();
    };
    let details = |source_project, desired: &Value| {
        fs::write(
            &snapshot,
            json!({"id":source_project,"container_expiration_policy":desired}).to_string(),
        )
        .unwrap();
    };
    let import = |name: &str, args: &[&str]| {
        postgres
            .forge()
            .args([
                "import-project-policies",
                "--owner",
                "owner",
                "--name",
                name,
                "--source-project",
                "42",
                "--source",
            ])
            .arg(&source)
            .arg("--project-api")
            .arg(&snapshot)
            .arg("--retain-disabled-container-expiration-policy")
            .args(args)
            .output()
            .unwrap()
    };
    let check_import = |name, args: &[&str], expected| {
        let output = import(name, args);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["container_expiration_policy"]["status"], expected);
    };

    export(42, &policy);
    details(42, &policy);
    let default_policy = expected_expiration_policy(&private)?;
    let current = || api(&private_path, &["--header", &owner], 200);
    assert_eq!(private["container_expiration_policy"], default_policy);
    assert_eq!(current()["container_expiration_policy"], default_policy);
    check_import("private-demo", &["--dry-run"], "retained_disabled");
    assert_eq!(current()["container_expiration_policy"], default_policy);
    check_import("private-demo", &[], "retained_disabled");
    assert_eq!(current()["container_expiration_policy"], policy);
    check_import("private-demo", &[], "matched");
    check_import("public-demo", &[], "retained_disabled");
    assert_eq!(
        api(&private_path, &["--header", &reporter], 200)["container_expiration_policy"],
        policy
    );
    api(&private_path, &["--header", &outsider], 404);
    api(&private_path, &[], 404);
    assert_eq!(
        api(&public_path, &["--header", &outsider], 200)["container_expiration_policy"],
        policy
    );
    assert!(
        api(&public_path, &[], 200)
            .get("container_expiration_policy")
            .is_none()
    );
    assert_eq!(
        api(
            "/projects?search=public-demo",
            &["--header", &outsider],
            200
        )[0]["container_expiration_policy"],
        policy
    );
    assert!(
        api(
            "/projects?search=public-demo&simple=true",
            &["--header", &owner],
            200
        )[0]
        .get("container_expiration_policy")
        .is_none()
    );
    assert!(
        api("/projects?search=public-demo", &[], 200)[0]
            .get("container_expiration_policy")
            .is_none()
    );
    api(
        &private_path,
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--json",
            r#"{"container_expiration_policy_attributes":{"enabled":true}}"#,
        ],
        422,
    );

    let mut changed = policy.clone();
    changed["keep_n"] = json!(5);
    details(42, &changed);
    assert!(!import("private-demo", &[]).status.success());
    export(42, &changed);
    assert!(!import("private-demo", &[]).status.success());
    changed["enabled"] = json!(true);
    export(42, &changed);
    details(42, &changed);
    assert!(!import("private-demo", &[]).status.success());
    export(43, &policy);
    details(42, &policy);
    assert!(!import("private-demo", &[]).status.success());
    assert_eq!(current()["container_expiration_policy"], policy);
    Ok(())
}
