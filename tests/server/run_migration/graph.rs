//! Exercise the coordinator itself with LFS, wiki and snippet checkpoints.
use super::*;

const ASSET: &[u8] = b"Historical LFS payload";

fn git(root: &Path, args: &[&str]) -> String {
    let output = checked(
        Command::new("git")
            .current_dir(root)
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .args([
                "-c",
                "user.name=Migration Fixture",
                "-c",
                "user.email=fixture@example.invalid",
            ])
            .args(args),
    );
    String::from_utf8(output).unwrap().trim().to_owned()
}

fn bundle(destination: &Path, branch: &str, file: &str, first: &str) {
    let work = tempfile::tempdir().unwrap();
    let run = |args: &[&str]| git(work.path(), args);
    run(&["init", "-q", "-b", branch]);
    for body in [first, "Current revision\n"] {
        fs::write(work.path().join(file), body).unwrap();
        run(&["add", "--", file]);
        run(&["commit", "-qm", "Snapshot"]);
    }
    run(&[
        "bundle",
        "create",
        "-q",
        destination.to_str().unwrap(),
        "HEAD",
        branch,
    ]);
}

fn fixture(root: &Path, oid: &str) -> Source {
    Source::create_with(
        root,
        |snapshot| {
            let project = snapshot.join("projects/43");
            let asset = project.join(format!("lfs/{}/{}/{oid}", &oid[..2], &oid[2..4]));
            fs::create_dir_all(asset.parent().unwrap()).unwrap();
            fs::write(asset, ASSET).unwrap();
            let pointer = format!(
                "version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {}\n",
                ASSET.len()
            );
            bundle(&project.join("project.bundle"), "trunk", "asset", &pointer);
            bundle(
                &project.join("project.wiki.bundle"),
                "main",
                "Home.md",
                "Original page",
            );
            Source::rows(
                project.join("tree/project_feature.ndjson"),
                &[json!({"project_id":43,"wiki_access_level":10})],
            );
            fs::create_dir(project.join("snippets")).unwrap();
            bundle(
                &project.join("snippets/7.bundle"),
                "legacy",
                "private.txt",
                "Original note",
            );
            Source::rows(
                project.join("snippets.ndjson"),
                &[json!({
                    "id":7,"project_id":43,"author_id":1,"title":"Imported snippet",
                    "visibility":"private","created_at":TIME,"updated_at":TIME
                })],
            );
        },
        |inventory| {
            inventory[5]["records"] = json!({"wiki":1,"snippets":1,"lfs_objects":1});
            inventory[5]["stores"] = json!({"lfs":{"objects":1,"bytes":ASSET.len()}});
        },
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn restored_graph_rejects_changed_heads_extra_refs_and_corrupt_historical_lfs() {
    let root = tempfile::tempdir().unwrap();
    let oid = sha256(ASSET);
    let source = fixture(root.path(), &oid);
    let backup = root.path().join("backup");
    // Checkpoints bind the absolute storage path. Recreate it from scratch after
    // dropping the first cluster and removing the entire first installation.
    let location = {
        let live = tempfile::tempdir_in(root.path()).unwrap();
        let target = Target::with_bob(&source, live.path(), "instance");
        // A linked worktree may be mounted without the host's Git metadata.
        let launch = tempfile::tempdir_in(root.path()).unwrap();
        fs::write(
            launch.path().join(".git"),
            "gitdir: ../unmounted/checkout\n",
        )
        .unwrap();
        checked(target.command("run.json").current_dir(launch.path()));
        checked(target.command("verify.json").arg("--verify-only"));
        checked(
            target
                .db
                .forge()
                .args(["backup", "--repos"])
                .arg(target.root.join("repos"))
                .arg("--destination")
                .arg(&backup),
        );
        drop(target);
        let location = live.path().to_owned();
        live.close().unwrap();
        location
    };
    fs::create_dir(&location).unwrap();
    let target = Target::create(&source, &location, "instance");
    let repos = target.root.join("repos");
    checked(
        target
            .db
            .forge()
            .args(["restore", "--source"])
            .arg(&backup)
            .arg("--repos")
            .arg(&repos),
    );
    let verify = |file: &str| {
        checked(target.command(file).arg("--verify-only"));
        assert_eq!(target.report(file)["ready_for_rehearsal"], true);
    };
    let refused = |file: &str, reason: &str| {
        target.refuses(target.command(file).arg("--verify-only"), reason);
        assert_eq!(target.report(file)["ready_for_rehearsal"], false);
    };
    verify("restored.json");
    let repo = |query: &str| repos.join(format!("{}.git", sql(&target.db, query)));
    let project = repo("SELECT id FROM public.forge_projects WHERE api_id=43");
    let fork = repo("SELECT id FROM public.forge_projects WHERE api_id=44");
    let wiki = project.join("forge-wiki.git");
    let snippet = repo("SELECT repo_id FROM snippets WHERE id=7");
    let asset = project.join("forge-lfs").join(&oid[..2]).join(&oid[2..]);
    assert_eq!(fs::read(&asset).unwrap(), ASSET);
    let bytes = vec![b'x'; ASSET.len()];
    fs::write(&asset, &bytes).unwrap();
    refused("asset.json", "LFS checksum mismatch");
    assert_eq!(fs::read(&asset).unwrap(), bytes);
    fs::write(&asset, ASSET).unwrap();

    // Changing the selected branch in both places keeps the ref and object sets intact.
    let select = |name: &str| {
        git(
            &fork,
            &["symbolic-ref", "HEAD", &format!("refs/heads/{name}")],
        );
        sql(
            &target.db,
            &format!("UPDATE public.forge_projects SET default_branch='{name}' WHERE api_id=44"),
        );
    };
    select("topic");
    refused("fork.json", "the repository of project 44 changed");
    select("main");

    // Neither change below alters the tip of main or breaks strict fsck.
    git(&wiki, &["update-ref", "refs/tags/unexpected", "HEAD"]);
    git(&wiki, &["fsck", "--strict"]);
    refused("wiki.json", "imported repository refs changed");
    git(&wiki, &["update-ref", "-d", "refs/tags/unexpected"]);
    git(
        &snippet,
        &["update-ref", "--no-deref", "HEAD", "refs/heads/main"],
    );
    git(&snippet, &["fsck", "--strict"]);
    refused("snippet.json", "imported repository HEAD changed");
    git(&snippet, &["symbolic-ref", "HEAD", "refs/heads/main"]);
    verify("repaired.json");
}
