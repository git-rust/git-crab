use super::{GitAccount, Postgres, checked, repository_api::get, request, serve};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    process::Command,
    thread,
};

fn files_at(root: &Path) -> BTreeMap<PathBuf, Vec<u8>> {
    fn visit(root: &Path, directory: &Path, files: &mut BTreeMap<PathBuf, Vec<u8>>) {
        for entry in fs::read_dir(directory).unwrap() {
            let entry = entry.unwrap();
            let path = entry.path();
            if entry.file_type().unwrap().is_dir() {
                visit(root, &path, files);
            } else if entry.file_type().unwrap().is_file() {
                files.insert(
                    path.strip_prefix(root).unwrap().to_path_buf(),
                    fs::read(path).unwrap(),
                );
            }
        }
    }
    let mut files = BTreeMap::new();
    visit(root, root, &mut files);
    files
}

fn sql(dsn: &url::Url, query: &str) -> String {
    String::from_utf8(checked(Command::new("psql").args([
        "-XAtq",
        dsn.as_str(),
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        query,
    ])))
    .unwrap()
    .trim()
    .to_owned()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_bare_git_repositories_with_read_only_previews_and_safe_retries() {
    let root = tempfile::Builder::new()
        .prefix("forge-import-bare-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve(postgres.forge(), root);
    let owner = GitAccount::create(&postgres, root, &base, "alice");
    let outsider = GitAccount::create(&postgres, root, &base, "other");
    assert_eq!(
        request(
            &base,
            "/api/projects",
            &["--header", &owner.basic, "--json", r#"{"name":"demo"}"#]
        )
        .0,
        201,
    );
    let owner_auth = ["--header", owner.private.as_str()];
    let dsn = &postgres.dsn;
    let storage = root.join("repos");
    let source = root.join("source archive #1.git");
    let work = root.join("source-import");
    let local = |args: &[&str]| checked(owner.git(&work).args(args));
    let bare = |directory: &Path, args: &[&str]| {
        checked(owner.git(root).arg("--git-dir").arg(directory).args(args))
    };
    let refs = |directory: &Path| {
        bare(
            directory,
            &[
                "for-each-ref",
                "--format=%(refname) %(objectname)",
                "refs/heads",
                "refs/tags",
            ],
        )
    };

    checked(owner.git(root).args(["init", "-b", "trunk"]).arg(&work));
    fs::write(work.join("notes"), "old project\n").unwrap();
    local(&["add", "notes"]);
    local(&["commit", "-m", "Initial imported revision"]);
    local(&["branch", "release/stable"]);
    local(&["tag", "-a", "v2", "-m", "Annotated release"]);
    local(&["tag", "light"]);
    checked(
        owner
            .git(root)
            .args(["clone", "--bare"])
            .arg(&work)
            .arg(&source),
    );
    bare(
        &source,
        &["update-ref", "refs/forge/private-local-copy", "HEAD"],
    );
    bare(&source, &["config", "forge.sourceOnly", "yes"]);
    fs::write(source.join("hooks/local-example"), "local marker\n").unwrap();
    let original_refs = refs(&source);
    let original_files = files_at(&source);

    let import = |source: &Path, storage: &Path, name: &str, connection: &url::Url| {
        let mut command = postgres.forge();
        command
            .env("DATABASE_URL", connection.as_str())
            .args(["import-repository", "--owner", "alice", "--source"])
            .arg(source)
            .arg("--repos")
            .arg(storage)
            .args(["--name", name]);
        command
    };
    let load = |name| import(&source, &storage, name, dsn).output().unwrap();
    let path = "/api/v4/projects/alice%2Farchived";
    let project_exists = || request(&base, path, &owner_auth).0;
    let project_count = || {
        sql(
            dsn,
            "SELECT count(*) FROM public.forge_projects WHERE name='archived'",
        )
    };

    sql(
        dsn,
        "CREATE ROLE import_preview LOGIN;\
              ALTER ROLE import_preview SET default_transaction_read_only TO on;\
              GRANT USAGE ON SCHEMA public TO import_preview;\
              GRANT SELECT ON namespaces,public.forge_projects,_sqlx_migrations TO import_preview",
    );
    let mut reader_dsn = dsn.clone();
    reader_dsn.set_username("import_preview").unwrap();
    assert!(
        Command::new("psql")
            .args([
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                "VERBOSITY=verbose",
                reader_dsn.as_str(),
                "-c",
                "SELECT id FROM public.forge_projects LIMIT 1",
            ])
            .output()
            .is_ok_and(|out| !out.status.success()
                && String::from_utf8_lossy(&out.stderr).contains("42501"))
    );
    sql(dsn, "GRANT SELECT ON public.projects TO import_preview");
    let fresh_storage = root.join("missing-storage-parent/repos");
    let plan = |storage: &Path| -> Value {
        let response = checked(import(&source, storage, "archived", &reader_dsn).arg("--dry-run"));
        serde_json::from_slice(&response).unwrap()
    };
    let preview = plan(&fresh_storage);
    assert_eq!(preview["action"], "create");
    assert_eq!(preview["project"], "alice/archived");
    assert_eq!(preview["default_branch"], "trunk");
    assert_eq!(
        preview["refs"],
        std::str::from_utf8(&original_refs).unwrap().lines().count(),
    );
    let pin = preview["snapshot_sha256"].as_str().unwrap();
    assert_eq!(pin.len(), 64);
    assert!(pin.bytes().all(|byte| byte.is_ascii_hexdigit()));
    assert_eq!(plan(&fresh_storage)["snapshot_sha256"], pin);
    sql(
        dsn,
        "GRANT SELECT ON gitlab_repository_import_projects TO import_preview",
    );
    let preserved: Value = serde_json::from_slice(&checked(
        import(&source, &fresh_storage, "archived", &reader_dsn).args([
            "--dry-run",
            "--preserve-source-instance",
            "ce-lab",
            "--preserve-source-project-id",
            "42",
        ]),
    ))
    .unwrap();
    assert_eq!(preserved["project_id"], 42);
    assert_eq!(preserved["source_instance"], "ce-lab");
    assert_eq!(preserved["default_branch"], preview["default_branch"]);
    assert_eq!(preserved["refs"], preview["refs"]);
    assert_ne!(preserved["snapshot_sha256"], pin);
    sql(
        dsn,
        "REVOKE SELECT ON gitlab_repository_import_projects FROM import_preview",
    );
    assert!(!fresh_storage.parent().unwrap().exists());
    assert_eq!(project_exists(), 404);
    assert_eq!(project_count(), "0");

    let bad_temp = import(&source, &fresh_storage, "archived", &reader_dsn)
        .arg("--dry-run")
        .env("TMPDIR", &source)
        .output()
        .unwrap();
    assert!(!bad_temp.status.success());
    assert!(bad_temp.stderr.windows(6).any(|chunk| chunk == b"TMPDIR"));
    assert_eq!(files_at(&source), original_files);

    sql(dsn, "CREATE DATABASE import_preview_empty");
    let mut empty_dsn = dsn.clone();
    empty_dsn.set_path("/import_preview_empty");
    let empty = import(&source, &fresh_storage, "archived", &empty_dsn)
        .arg("--dry-run")
        .output()
        .unwrap();
    assert!(!empty.status.success());
    assert!(String::from_utf8_lossy(&empty.stderr).contains("no GitCrab schema"));
    assert_eq!(
        sql(
            &empty_dsn,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ),
        "0"
    );
    assert!(!fresh_storage.parent().unwrap().exists());
    let nested = source.join("invalid-storage");
    assert!(
        !import(&source, &nested, "archived", dsn)
            .arg("--dry-run")
            .output()
            .unwrap()
            .status
            .success()
    );
    assert!(
        !import(&source, &nested, "archived", dsn)
            .output()
            .unwrap()
            .status
            .success()
    );
    assert!(!nested.exists());

    bare(&source, &["update-ref", "refs/tags/new", "HEAD"]);
    let rejected = import(&source, &fresh_storage, "archived", dsn)
        .args(["--expect-snapshot", pin])
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    assert!(
        String::from_utf8_lossy(&rejected.stderr).contains("differ from the expected snapshot")
    );
    assert!(!fresh_storage.parent().unwrap().exists());
    assert_eq!(project_count(), "0");
    bare(&source, &["update-ref", "-d", "refs/tags/new"]);

    thread::scope(|scope| {
        let publish = || {
            import(&source, &storage, "archived", dsn)
                .args(["--expect-snapshot", pin])
                .output()
                .unwrap()
        };
        let first = scope.spawn(publish);
        let second = publish();
        for result in [first.join().unwrap(), second] {
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
        }
    });
    let bad_name = load("demo");
    assert!(!bad_name.status.success());
    let project = get(&base, path, &owner);
    assert_eq!(project["default_branch"], "trunk");
    assert_eq!(project["import_status"], "finished");
    assert_eq!(
        request(&base, path, &["--header", &outsider.private]).0,
        404
    );
    let id = project["id"].as_i64().unwrap();
    let remote = project["http_url_to_repo"].as_str().unwrap();
    let clone = root.join("copied");
    checked(owner.git(root).args(["clone", remote]).arg(&clone));
    assert_eq!(
        checked(owner.git(&clone).args(["branch", "--show-current"])),
        b"trunk\n"
    );
    let source_refs = checked(
        owner
            .git(root)
            .args(["ls-remote", "--refs"])
            .arg(&source)
            .args(["refs/heads/*", "refs/tags/*"]),
    );
    assert_eq!(
        checked(owner.git(root).args(["ls-remote", "--refs", remote])),
        source_refs
    );
    checked(owner.git(&clone).args(["fsck", "--full"]));
    let uuid = sql(
        dsn,
        "SELECT storage_id FROM public.projects WHERE path='archived'",
    );
    let repository = storage.join(format!("{uuid}.git"));
    assert_eq!(refs(&repository), original_refs);
    assert!(!repository.join("hooks/local-example").exists());
    assert!(
        !owner
            .git(root)
            .arg("--git-dir")
            .arg(&repository)
            .args(["config", "--get", "forge.sourceOnly"])
            .output()
            .unwrap()
            .status
            .success()
    );
    assert!(
        !String::from_utf8_lossy(&bare(&repository, &["show-ref"]))
            .contains("refs/forge/private-local-copy")
    );

    sql(
        dsn,
        "UPDATE public.forge_projects SET ready=false WHERE name='archived'",
    );
    let ready = || {
        sql(
            dsn,
            "SELECT ready FROM public.forge_projects WHERE name='archived'",
        )
    };
    assert_eq!(project_exists(), 404);
    let preview = plan(&storage);
    assert_eq!(preview["action"], "resume");
    assert_eq!(preview["snapshot_sha256"], pin);
    assert_eq!(ready(), "f");
    assert_eq!(refs(&repository), original_refs);
    let tag = String::from_utf8(bare(&repository, &["rev-parse", "refs/tags/light"])).unwrap();
    bare(&repository, &["update-ref", "-d", "refs/tags/light"]);
    let stale = import(&source, &storage, "archived", &reader_dsn)
        .arg("--dry-run")
        .output()
        .unwrap();
    assert!(!stale.status.success());
    assert!(String::from_utf8_lossy(&stale.stderr).contains("does not match the reserved import"));
    assert!(!String::from_utf8_lossy(&refs(&repository)).contains("refs/tags/light "));
    assert_eq!(ready(), "f");
    bare(&repository, &["update-ref", "refs/tags/light", tag.trim()]);
    assert_eq!(
        request(
            &base,
            "/api/projects",
            &["--header", &owner.basic, "--json", r#"{"name":"archived"}"#]
        )
        .0,
        409,
    );
    assert!(load("archived").status.success());
    assert_eq!(get(&base, path, &owner)["id"], id);

    fs::write(clone.join("notes"), "changed on server\n").unwrap();
    checked(
        owner
            .git(&clone)
            .args(["commit", "-am", "Work after migration"]),
    );
    checked(owner.git(&clone).args(["push", "origin", "trunk"]));
    let updated =
        String::from_utf8(checked(owner.git(&clone).args(["rev-parse", "HEAD"]))).unwrap();
    assert_eq!(plan(&storage)["action"], "already_imported");
    assert!(load("archived").status.success());
    let wrong = root.join("other-storage");
    fs::create_dir(&wrong).unwrap();
    let missing = import(&source, &wrong, "archived", dsn).output().unwrap();
    assert!(!missing.status.success());
    assert!(String::from_utf8_lossy(&missing.stderr).contains("verify the published import"));
    assert!(fs::read_dir(&wrong).unwrap().next().is_none());
    assert_eq!(
        get(&base, &format!("{path}/repository/branches/trunk"), &owner)["commit"]["id"],
        updated.trim()
    );
    bare(&source, &["update-ref", "refs/tags/new", "HEAD"]);
    assert!(!load("archived").status.success());
    bare(&source, &["update-ref", "-d", "refs/tags/new"]);
    assert_eq!(refs(&source), original_refs);
    assert!(source.join("hooks/local-example").is_file());

    let empty = root.join("empty bare.git");
    checked(
        owner
            .git(root)
            .args(["init", "--bare", "-b", "unborn"])
            .arg(&empty),
    );
    checked(&mut import(&empty, &storage, "empty-import", dsn));
    let empty = get(&base, "/api/v4/projects/alice%2Fempty-import", &owner);
    assert_eq!(empty["default_branch"], "unborn");
    assert_eq!(empty["import_status"], "finished");
    assert!(
        checked(
            owner
                .git(root)
                .args(["ls-remote", empty["http_url_to_repo"].as_str().unwrap()])
        )
        .is_empty()
    );
}
