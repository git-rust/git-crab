//! A public parent and private fork have overlapping Git and LFS histories,
//! but neither the pool nor a fork link is a grant to read the other project.
use super::{Api, GitAccount, Postgres, checked, expect_failure, objects, serve};
use crate::request_bytes;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path, process::Command};

const PROJECTS: [&str; 2] = ["parent", "fork"];

fn import(db: &Postgres, repos: &Path, snapshot: &Path, graph: &Value) {
    for name in PROJECTS {
        checked(
            db.forge()
                .args([
                    "import-repository",
                    "--owner",
                    "alice",
                    "--name",
                    name,
                    "--default-branch",
                    graph[name]["default_branch"].as_str().unwrap(),
                    "--repos",
                ])
                .arg(repos)
                .arg("--source")
                .arg(snapshot.join(format!("{name}.bundle"))),
        );
        let copy = |manifest: &str| {
            let mut command = db.forge();
            command
                .args(["import-lfs", "--owner", "alice", "--name", name, "--repos"])
                .arg(repos)
                .arg("--layout")
                .arg("gitlab")
                .arg("--source")
                .arg(snapshot.join("store"))
                .arg("--manifest")
                .arg(snapshot.join(format!("{manifest}.tsv")));
            command
        };
        if name == "fork" {
            // A grant for the shared object is insufficient for the fork's older versions.
            expect_failure(&mut copy("parent"), "project manifest does not authorize");
            let oid = graph[name]["assets"]["private-old"]["oid"]
                .as_str()
                .unwrap();
            let original = snapshot
                .join("store")
                .join(&oid[..2])
                .join(&oid[2..4])
                .join(&oid[4..]);
            let hidden = snapshot.join("withheld");
            fs::rename(&original, &hidden).unwrap();
            expect_failure(&mut copy(name), &format!("find source LFS object {oid}"));
            fs::rename(&hidden, &original).unwrap();
        }
        checked(&mut copy(name));
        checked(&mut copy(name)); // Verify all already-copied bytes on resumption.
    }
    let mapping = snapshot.join("mapping.tsv");
    let records = snapshot.join("projects.ndjson");
    fs::write(&mapping, "42\talice/parent\n44\talice/fork\n").unwrap();
    fs::write(
        &records,
        format!(
            "{}\n{}\n",
            json!({"id":42}),
            json!({"id":44,"forked_from_project":{"id":42}})
        ),
    )
    .unwrap();
    checked(
        db.forge()
            .args(["import-forks", "--actor", "alice", "--projects"])
            .arg(mapping)
            .arg("--source")
            .arg(records),
    );
}

fn check_asset(base: &str, actor: &GitAccount, name: &str, asset: &Value, status: u16) {
    let oid = asset["oid"].as_str().unwrap();
    let path = format!("/alice/{name}.git/info/lfs/objects/{oid}");
    let (observed, bytes) = request_bytes(base, &path, &["--header", &actor.basic]);
    assert_eq!(observed, status, "{path}");
    if status == 200 {
        assert_eq!(asset["size"], bytes.len());
        assert_eq!(format!("{:x}", Sha256::digest(bytes)), oid);
    }
}

fn verify(base: &str, graph: &Value, reader: &GitAccount, outsider: &GitAccount) -> Value {
    reader.bind_git(base);
    let api = Api::new(base, reader);
    let mut ids = json!({});
    for name in PROJECTS {
        let project = api.get(&format!("/api/v4/projects/alice%2F{name}"));
        let expected = &graph[name];
        assert_eq!(project["default_branch"], expected["default_branch"]);
        if name == "fork" {
            assert_eq!(project["visibility"], "private");
            assert_eq!(project["forked_from_project"]["id"], ids["parent"]);
        } else {
            assert_eq!(project["visibility"], "public");
        }
        ids[name] = project["id"].clone();
        let url = format!("{base}/alice/{name}.git");
        let checkout = tempfile::tempdir().unwrap();
        let bare = checkout.path();
        checked(
            reader
                .git(bare)
                .args(["clone", "--bare", "--quiet", &url, "."]),
        );
        assert!(!bare.join("objects/info/alternates").exists());
        assert_eq!(json!(objects(bare)), expected["objects"]);
        for (key, args) in [
            ("head", &["ls-remote", "--symref", ".", "HEAD"][..]),
            ("refs", &["ls-remote", "--refs", "."][..]),
        ] {
            let actual = checked(reader.git(bare).args(args));
            assert_eq!(expected[key], str::from_utf8(&actual).unwrap().trim());
        }
        for (key, asset) in expected["assets"].as_object().unwrap() {
            check_asset(base, reader, name, asset, 200);
            if name == "fork" {
                check_asset(base, outsider, name, asset, 404);
            }
            if key != "shared" {
                let other = if name == "fork" { "parent" } else { "fork" };
                check_asset(base, reader, other, asset, 404);
            }
        }
    }
    ids
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, git-lfs, Python 3 and curl"]
fn shared_history_and_private_lfs_survive_restore_and_revoke_separately() {
    let root = tempfile::tempdir().unwrap();
    let backup = root.path().join("backup");
    let (graph, ids, alice, reader, outsider, reader_id) = {
        let live = tempfile::tempdir_in(root.path()).unwrap();
        let repos = live.path().join("repos");
        let snapshot = live.path().join("snapshot");
        let fixture = checked(
            Command::new("python3")
                .args(["-I", "-c", include_str!("pooled_fork.py")])
                .arg(&snapshot),
        );
        let graph: Value = serde_json::from_slice(&fixture).unwrap();
        assert_eq!(
            graph["parent"]["assets"]["shared"],
            graph["fork"]["assets"]["shared"]
        );
        let db = Postgres::start(live.path());
        let (app, base) = serve(db.forge(), live.path());
        let [alice, reader, outsider] = ["alice", "reader", "outsider"]
            .map(|user| GitAccount::create(&db, root.path(), &base, user));
        import(&db, &repos, &snapshot, &graph);
        let owner = Api::new(&base, &alice);
        owner.put(
            "/api/v4/projects/alice%2Fparent",
            json!({"visibility":"public"}),
        );
        let reader_id = Api::new(&base, &reader).get("/api/v4/user")["id"].clone();
        for name in PROJECTS {
            owner.post(
                &format!("/api/v4/projects/alice%2F{name}/members"),
                json!({"user_id":reader_id,"access_level":20}),
            );
        }
        let ids = verify(&base, &graph, &reader, &outsider);
        drop(app);
        let (app, base) = serve(db.forge(), live.path());
        assert_eq!(verify(&base, &graph, &reader, &outsider), ids);
        drop(app);
        checked(
            db.forge()
                .args(["backup", "--repos"])
                .arg(&repos)
                .arg("--destination")
                .arg(&backup),
        );
        checked(
            db.forge()
                .env_remove("DATABASE_URL")
                .args(["verify-backup", "--git-fsck", "--source"])
                .arg(&backup),
        );
        (graph, ids, alice, reader, outsider, reader_id)
    };
    // Both the importing cluster and all materialized source data have been removed.
    let restored = tempfile::tempdir_in(root.path()).unwrap();
    let db = Postgres::start(restored.path());
    checked(
        db.forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(restored.path().join("repos")),
    );
    // A public clone cannot reveal inaccessible extra objects stored on disk.
    // Compare the entire restored store, including any unreachable pool objects.
    for name in PROJECTS {
        let project_id = super::sql(
            &db,
            &format!(
                "SELECT id FROM public.forge_projects WHERE api_id={}",
                ids[name]
            ),
        );
        let repo = restored.path().join(format!("repos/{project_id}.git"));
        assert!(!repo.join("objects/info/alternates").exists());
        let all = checked(
            Command::new("git")
                .current_dir(&repo)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .args([
                    "cat-file",
                    "--batch-all-objects",
                    "--batch-check=%(objectname)",
                ]),
        );
        let mut stored: Vec<_> = str::from_utf8(&all).unwrap().lines().collect();
        stored.sort_unstable();
        assert_eq!(json!(stored), graph[name]["objects"]);
    }
    let (_app, base) = serve(db.forge(), restored.path());
    assert_eq!(verify(&base, &graph, &reader, &outsider), ids);
    Api::new(&base, &alice).expect(
        "DELETE",
        &format!("/api/v4/projects/{}/members/{reader_id}", ids["fork"]),
        None,
        204,
    );
    for asset in graph["fork"]["assets"].as_object().unwrap().values() {
        check_asset(&base, &reader, "fork", asset, 404);
        check_asset(&base, &alice, "fork", asset, 200);
    }
    check_asset(
        &base,
        &reader,
        "parent",
        &graph["parent"]["assets"]["shared"],
        200,
    );
    let denied = reader
        .git(restored.path())
        .args(["ls-remote", &format!("{base}/alice/fork.git")])
        .output()
        .unwrap();
    assert!(!denied.status.success());
    let public = checked(reader.git(restored.path()).args([
        "ls-remote",
        "--refs",
        &format!("{base}/alice/parent.git"),
    ]));
    assert_eq!(
        graph["parent"]["refs"],
        str::from_utf8(&public).unwrap().trim()
    );
}
