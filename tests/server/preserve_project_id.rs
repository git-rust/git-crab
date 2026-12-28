use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command};

fn refused(command: &mut Command, reason: &str) {
    let result = command.output().unwrap();
    assert!(!result.status.success());
    let error = String::from_utf8_lossy(&result.stderr);
    assert!(error.contains(reason), "{error}");
}

fn plan(command: &mut Command) -> String {
    let result: Value = serde_json::from_slice(&checked(command)).unwrap();
    assert_eq!(result["action"], "create");
    result["snapshot_sha256"].as_str().unwrap().to_owned()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn offline_ce_project_import_preserves_id_and_advances_allocator() {
    let root = tempfile::tempdir().unwrap();
    let source = root.path().join("source");
    let repos = root.path().join("repos");
    fs::create_dir(&source).unwrap();
    let git = |path: &Path| {
        let mut git = Command::new("git");
        git.current_dir(path)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null");
        git
    };
    checked(git(&source).args(["init", "-b", "main"]));
    fs::write(source.join("README.md"), "project identity fixture\n").unwrap();
    checked(git(&source).args(["add", "--", "README.md"]));
    checked(git(&source).args([
        "-c",
        "user.name=Migration Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Project source",
    ]));
    let bundle = root.path().join("project.bundle");
    checked(
        git(&source)
            .args(["bundle", "create"])
            .arg(&bundle)
            .arg("--all"),
    );
    let db = Postgres::start(root.path());
    let token = checked(db.forge().args(["create-user", "owner"]));
    let credential = root.path().join("credential");
    fs::write(
        &credential,
        format!(
            "PRIVATE-TOKEN: {}\n",
            str::from_utf8(&token).unwrap().trim()
        ),
    )
    .unwrap();
    let auth = format!("@{}", credential.display());
    let project = |name: &str| {
        let mut command = db.forge();
        command.args(["import-repository", "--owner", "owner", "--name", name]);
        command.arg("--repos").arg(&repos);
        command
    };
    let identity = |name: &str, instance: &str, id: &str| {
        let mut command = project(name);
        command.args([
            "--preserve-source-instance",
            instance,
            "--preserve-source-project-id",
            id,
        ]);
        command
    };
    let import = |name: &str, instance: &str, id: &str| {
        let mut command = identity(name, instance, id);
        command.arg("--source").arg(&bundle);
        command
    };
    let colliding = plan(import("preserved", "ce", "1").arg("--dry-run"));
    assert!(!repos.exists());
    checked(project("ordinary").arg("--source").arg(&bundle));
    refused(
        import("preserved", "ce", "1").args(["--expect-snapshot", &colliding]),
        "source project ID is already in use",
    );
    refused(
        import("ordinary", "ce", "42").arg("--dry-run"),
        "target path is occupied",
    );
    assert_eq!(fs::read_dir(&repos).unwrap().count(), 1);
    let pin = plan(import("preserved", "ce", "42").arg("--dry-run"));
    refused(
        import("preserved", "other-ce", "42").args(["--expect-snapshot", &pin]),
        "source identity differ from the expected snapshot",
    );
    refused(
        &mut import("preserved", "ce", "42"),
        "requires --expect-snapshot",
    );
    for action in ["Imported", "Already imported"] {
        let output = checked(import("preserved", "ce", "42").args(["--expect-snapshot", &pin]));
        assert!(str::from_utf8(&output).unwrap().starts_with(action));
    }
    let verified: Value =
        serde_json::from_slice(&checked(identity("preserved", "ce", "42").args([
            "--verify-target",
            "--expect-snapshot",
            &pin,
        ])))
        .unwrap();
    assert_eq!(verified["action"], "verified");
    assert_eq!(verified["project_id"], 42);
    assert_eq!(verified["source_instance"], "ce");
    refused(
        import("another-project", "other-ce", "42").arg("--dry-run"),
        "source project ID is already reserved",
    );

    let earlier_pin = plan(import("earlier", "ce", "40").arg("--dry-run"));
    checked(import("earlier", "ce", "40").args(["--expect-snapshot", &earlier_pin]));
    let (app, base) = serve(db.forge(), root.path());
    let (status, data) = request(&base, "/api/v4/projects/42", &["--header", &auth]);
    assert_eq!(status, 200, "{data}");
    assert_eq!(
        serde_json::from_str::<Value>(&data).unwrap()["path"],
        "preserved"
    );
    let next_pin = plan(import("offline", "ce", "50").arg("--dry-run"));
    refused(
        import("offline", "ce", "50").args(["--expect-snapshot", &next_pin]),
        "database is busy",
    );
    let (status, data) = request(
        &base,
        "/api/v4/projects",
        &[
            "--header",
            &auth,
            "--json",
            &json!({"name":"next"}).to_string(),
        ],
    );
    assert_eq!(status, 201, "{data}");
    assert_eq!(serde_json::from_str::<Value>(&data).unwrap()["id"], 43);

    let (status, _) = request(
        &base,
        "/api/v4/groups",
        &[
            "--header",
            &auth,
            "--json",
            r#"{"name":"Locked","path":"locked"}"#,
        ],
    );
    assert_eq!(status, 201);
    let (status, _) = request(
        &base,
        "/api/v4/groups/locked",
        &[
            "--header",
            &auth,
            "-X",
            "PUT",
            "--json",
            r#"{"shared_runners_setting":"disabled_and_unoverridable"}"#,
        ],
    );
    assert_eq!(status, 200);
    drop(app);
    for name in ["ordinary", "preserved"] {
        let group_import = || {
            let mut command = db.forge();
            command
                .args(["import-repository", "--owner", "locked", "--name", name])
                .arg("--repos")
                .arg(&repos)
                .arg("--source")
                .arg(&bundle);
            if name == "preserved" {
                command.args([
                    "--preserve-source-instance",
                    "ce",
                    "--preserve-source-project-id",
                    "62",
                ]);
            }
            command
        };
        let snapshot = plan(group_import().arg("--dry-run"));
        checked(group_import().args(["--expect-snapshot", &snapshot]));
    }
    let (_app, base) = serve(db.forge(), root.path());
    for name in ["ordinary", "preserved"] {
        let (status, body) = request(
            &base,
            &format!("/api/v4/projects/locked%2F{name}"),
            &["--header", &auth],
        );
        assert_eq!(status, 200);
        let row: Value = serde_json::from_str(&body).expect("imported project");
        assert_eq!(row["shared_runners_enabled"], false);
    }
}
