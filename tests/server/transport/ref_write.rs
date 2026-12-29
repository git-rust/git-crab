use super::{
    POLICIES, create_project, denied,
    git_ssh::{SshKey, listen_info},
    revision,
};
use crate::{
    Api, GitAccount, Postgres, checked, header_value, request_with_headers, serve_with_args,
    wait_for,
};
use serde_json::{Value, json};
use std::{
    env, fs,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    thread,
};

struct PausedReceive {
    root: PathBuf,
}

impl PausedReceive {
    fn install(root: &Path) -> Self {
        let root = root.join("bin");
        fs::create_dir(&root).unwrap();
        let shim = root.join("flock");
        // Pause only the next API mutation reaching receive-pack, before it takes its lock.
        fs::write(
            &shim,
            r#"#!/bin/sh
root=$(dirname -- "$0")
case " $* " in
  *" receive-pack --stateless-rpc . "*)
    if mv "$root/armed" "$root/waiting" 2>/dev/null; then
      while test ! -e "$root/release"; do sleep 0.02; done
    fi ;;
esac
PATH=${PATH#*:} exec flock "$@"
"#,
        )
        .unwrap();
        fs::set_permissions(shim, fs::Permissions::from_mode(0o700)).unwrap();
        Self { root }
    }

    fn path(&self) -> std::ffi::OsString {
        let current = env::var_os("PATH").unwrap();
        env::join_paths(std::iter::once(self.root.clone()).chain(env::split_paths(&current)))
            .unwrap()
    }

    fn run<T: Send>(&self, action: impl FnOnce() -> T + Send, meanwhile: impl FnOnce()) -> T {
        struct Release(PathBuf);
        impl Drop for Release {
            fn drop(&mut self) {
                let _ = fs::write(&self.0, []);
            }
        }

        let waiting = self.root.join("waiting");
        let release = self.root.join("release");
        fs::write(self.root.join("armed"), []).unwrap();
        let result = thread::scope(|scope| {
            let job = scope.spawn(action);
            let resume = Release(release.clone());
            wait_for(4, "the API mutation to reach receive-pack", || {
                waiting.exists().then_some(())
            });
            meanwhile();
            drop(resume);
            job.join().unwrap()
        });
        fs::remove_file(release).unwrap();
        fs::remove_file(waiting).unwrap();
        result
    }
}

fn encode(name: &str) -> String {
    url::form_urlencoded::byte_serialize(name.as_bytes())
        .collect::<String>()
        .replace('+', "%20")
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl, flock and OpenSSH"]
fn mutates_v4_refs_with_git_and_enforces_current_ref_policies() {
    let root = tempfile::Builder::new()
        .prefix("forge-ref-write-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let paused = PausedReceive::install(root);
    let mut command = postgres.forge();
    command.env("PATH", paused.path());
    let (_app, base) = serve_with_args(command, root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, writer, reader, outsider] = ["alice", "writer", "reader", "other"]
        .map(|name| GitAccount::create(&postgres, root, &base, name));
    let [owner_api, writer_api, reader_api, outsider_api] =
        [&owner, &writer, &reader, &outsider].map(|account| Api::new(&base, account));
    create_project(owner_api);
    for role in ["writer", "reader"] {
        let path = format!("/api/projects/alice/demo/members/{role}");
        owner_api.expect("PUT", &path, Some(json!({"role": role})), 204);
    }

    let remote = format!("{base}/alice/demo.git");
    let work = root.join("source");
    checked(owner.git(root).args(["init", "-b", "main"]).arg(&work));
    for title in ["base", "tip"] {
        checked(
            owner
                .git(&work)
                .args(["commit", "--allow-empty", "-m", title]),
        );
    }
    let old = revision(&owner, &work, "HEAD^");
    let tip = revision(&owner, &work, "HEAD");
    checked(owner.git(&work).args(["push", &remote, "main"]));
    let id = &writer_api.get("/api/v4/projects/alice%2Fdemo")["id"];
    let project = format!("/api/v4/projects/{id}");
    let repository = format!("{project}/repository");
    let create = |kind: &str, actor: Api<'_>, name: &str, reference: &str| {
        let name_key = if kind == "branches" {
            "branch"
        } else {
            "tag_name"
        };
        let payload = json!({name_key: name, "ref":reference});
        actor
            .send("POST", &format!("{repository}/{kind}"), Some(payload))
            .0
    };
    let delete = |kind: &str, actor: Api<'_>, name: &str| {
        let path = format!("{repository}/{kind}/{}", encode(name));
        actor.send("DELETE", &path, None).0
    };
    let remote_refs =
        |pattern: &str| checked(owner.git(&work).args(["ls-remote", &remote, pattern]));

    let remote_tip = |reference: &str, sha: &str| {
        assert_eq!(
            remote_refs(reference),
            format!("{sha}\t{reference}\n").as_bytes()
        );
    };

    for kind in ["branches", "tags"] {
        for invalid in [
            "HEAD",
            "-leading",
            "refs/heads/expanded",
            "bad..ref",
            "multi\nline",
            "feature.lock",
        ] {
            assert_eq!(
                create(kind, writer_api, invalid, "main"),
                400,
                "{kind} {invalid}"
            );
        }
        for reference in ["refs/forge/internal", "missing"] {
            assert_eq!(
                create(kind, writer_api, "absent-source", reference),
                400,
                "{kind} {reference}"
            );
        }
        for (actor, status) in [(reader_api, 403), (outsider_api, 404)] {
            assert_eq!(create(kind, actor, "denied", "main"), status);
            assert_eq!(delete(kind, actor, "main"), status);
        }
        assert_eq!(delete(kind, writer_api, "missing"), 404);
        let mut results = thread::scope(|scope| {
            let old = scope.spawn(|| create(kind, writer_api, "contended", &old));
            let tip = scope.spawn(|| create(kind, writer_api, "contended", &tip));
            [old.join().unwrap(), tip.join().unwrap()]
        });
        results.sort_unstable();
        assert_eq!(results, [201, 400]);
        let lookup = format!("{repository}/{kind}/contended");
        let current = writer_api.get(&lookup);
        let current_tip = current["commit"]["id"].as_str().unwrap();
        assert_eq!(create(kind, writer_api, "contended", current_tip), 400);
        assert_eq!(delete(kind, writer_api, "contended"), 204);
    }
    assert_eq!(delete("branches", owner_api, "main"), 400);
    remote_tip("refs/heads/main", &tip);

    let branch = "api/ветка";
    let tag = "релиз/v1";
    assert_eq!(create("branches", writer_api, branch, &old), 201);
    let saved = writer_api.get(&format!("{repository}/branches/{}", encode(branch)));
    assert_eq!(saved["commit"]["id"], old);
    assert_eq!(saved["merged"], true);
    let annotated = writer_api.post(
        &format!("{repository}/tags"),
        json!({"tag_name": tag, "ref": branch, "message":"  build one\nline two  "}),
    );
    assert_eq!(annotated["commit"]["id"], old);
    assert_eq!(annotated["message"], "build one\nline two");
    let target = annotated["target"].as_str().unwrap();
    remote_tip(&format!("refs/tags/{tag}"), target);
    let created = writer_api.post(
        &format!("{repository}/tags"),
        json!({"tag_name": "plain", "ref": tag}),
    );
    assert_eq!(created["message"], "");
    assert_eq!(created.get("created_at"), Some(&Value::Null));
    let plain = writer_api.get(&format!("{repository}/tags/plain"));
    assert_eq!(plain["target"], old);
    assert_eq!(plain["message"], "");
    checked(owner.git(&work).args(["fetch", &remote, "tag", tag]));
    assert_eq!(
        checked(owner.git(&work).args(["cat-file", "-t", target])),
        b"tag\n"
    );
    let object = checked(owner.git(&work).args(["cat-file", "tag", target]));
    assert!(
        String::from_utf8_lossy(&object)
            .trim_end()
            .ends_with("build one\nline two")
    );
    for (kind, name) in [("branches", branch), ("tags", tag), ("tags", "plain")] {
        assert_eq!(delete(kind, writer_api, name), 204);
    }
    assert!(remote_refs("refs/heads/api/*").is_empty());
    assert!(remote_refs("refs/tags/*").is_empty());

    assert_eq!(create("branches", writer_api, "moved", &old), 201);
    let delete_moved = || delete("branches", writer_api, "moved");
    let update_tip = || {
        checked(
            owner
                .git(&work)
                .args(["push", &remote, &format!("{tip}:refs/heads/moved")]),
        );
    };
    assert_eq!(paused.run(delete_moved, update_tip), 400);
    remote_tip("refs/heads/moved", &tip);
    let create_protected = || create("branches", writer_api, "locked/later", "main");
    let add_rule = || {
        owner_api.expect("PUT", POLICIES, Some(json!({"pattern": "locked/*"})), 204);
    };
    assert_eq!(paused.run(create_protected, add_rule), 400);
    assert!(remote_refs("refs/heads/locked/*").is_empty());
    assert_eq!(create("tags", writer_api, "locked/later", "main"), 201);
    assert_eq!(delete("tags", writer_api, "locked/later"), 204);

    let protected = format!("{project}/protected_tags");
    let rule = |name, level| {
        let mut payload = json!({"name": name});
        if let Some(level) = level {
            payload["create_access_level"] = json!(level);
        }
        payload
    };
    let add = |actor: Api<'_>, name, level, status| {
        actor.expect("POST", &protected, Some(rule(name, level)), status)
    };
    assert_eq!(owner_api.get(&protected), json!([]));
    let default = owner_api.post(&protected, rule("distribution/*", None::<u8>));
    assert_eq!(default["create_access_levels"][0]["access_level"], 40);
    add(owner_api, "distribution/dev-*", Some(30), 201);
    add(owner_api, "forbidden/*", Some(0), 201);
    let mut names = Vec::new();
    for page in 1..=3 {
        let path = format!("{protected}?per_page=1&page={page}");
        let (status, headers, body) = request_with_headers(
            &base,
            &path,
            &["--header", &owner.private],
            &root.join("headers"),
        );
        assert_eq!(status, 200, "{body}");
        assert_eq!(header_value(&headers, "X-Total"), Some("3"));
        let rules: Vec<Value> = serde_json::from_str(&body).unwrap();
        assert_eq!(rules.len(), 1);
        names.push(rules[0]["name"].as_str().unwrap().to_owned());
    }
    names.sort_unstable();
    assert_eq!(
        names,
        ["distribution/*", "distribution/dev-*", "forbidden/*"]
    );
    let path = format!("{protected}/{}", encode("distribution/*"));
    assert_eq!(owner_api.get(&path)["name"], "distribution/*");
    add(reader_api, "rule", None, 403);
    add(writer_api, "rule", None, 403);
    outsider_api.expect("GET", &protected, None, 404);
    add(owner_api, "distribution/*", None, 422);
    add(owner_api, "bad", Some(55), 400);
    assert_eq!(
        create("tags", writer_api, "distribution/stable", "main"),
        400
    );
    assert_eq!(
        create("tags", owner_api, "distribution/stable", "main"),
        201
    );
    let lookup = |tag| writer_api.get(&format!("{repository}/tags/{}", encode(tag)));
    assert_eq!(lookup("distribution/stable")["protected"], true);
    assert_eq!(
        create("tags", writer_api, "distribution/dev-one", "main"),
        201
    );
    assert_eq!(create("tags", owner_api, "forbidden/stable", "main"), 400);
    assert_eq!(delete("tags", writer_api, "distribution/stable"), 400);
    assert_eq!(delete("tags", owner_api, "distribution/stable"), 204);
    for invalid in ["main", "refs/tags/nested", &format!("{tip}-release")] {
        assert_eq!(create("tags", owner_api, invalid, "main"), 400, "{invalid}");
    }
    assert_eq!(
        create("branches", writer_api, "distribution/untouched", "main"),
        201
    );

    let (port, known_hosts) = listen_info(root);
    let key = SshKey::register(root, "alice", owner_api);
    let ssh = format!("ssh://git@127.0.0.1:{port}/alice/demo.git");
    let push = |refs: &[&str]| {
        let mut command = key.git(&owner, &work, &known_hosts);
        command.args(["push", &ssh]).args(refs);
        command
    };
    checked(&mut push(&[&format!(
        "{tip}:refs/tags/distribution/pinned"
    )]));
    denied(
        &mut push(&[&format!("+{old}:refs/tags/distribution/pinned")]),
        "",
    );
    denied(
        &mut push(&["--delete", "refs/tags/distribution/pinned"]),
        "",
    );
    denied(
        &mut push(&[
            &format!("{tip}:refs/heads/must-not-land"),
            &format!("{tip}:refs/tags/forbidden/atomic"),
        ]),
        "",
    );
    assert!(remote_refs("refs/heads/must-not-land").is_empty());
    denied(
        owner
            .git(&work)
            .args(["push", &remote, "--delete", "refs/tags/distribution/pinned"]),
        "protected tag",
    );
    remote_tip("refs/tags/distribution/pinned", &tip);
    let remove_rule = |name| {
        let path = format!("{protected}/{}", encode(name));
        owner_api.expect("DELETE", &path, None, 204);
    };
    remove_rule("distribution/dev-*");
    assert_eq!(
        create("tags", writer_api, "distribution/dev-two", "main"),
        400
    );
    remove_rule("distribution/*");
    assert_eq!(lookup("distribution/pinned")["protected"], false);
    checked(&mut push(&["--delete", "refs/tags/distribution/pinned"]));

    owner_api.expect(
        "DELETE",
        "/api/projects/alice/demo/members/writer",
        None,
        204,
    );
    assert_eq!(create("branches", writer_api, "after-revoke", "main"), 404);
    let clone = root.join("clone");
    checked(owner.git(root).args(["clone", &remote]).arg(&clone));
    checked(owner.git(&clone).args(["fsck", "--full"]));
}
