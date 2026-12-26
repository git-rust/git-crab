use super::{denied, git_ssh, revision};
use crate::{Api, GitAccount, Postgres, checked, serve_with_args};
use serde_json::{Value, json};
use std::{fs, path::Path, sync::Barrier, thread};

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn serializes_duplicate_wiki_pages_and_competing_http_and_ssh_pushes() {
    let temp = tempfile::Builder::new()
        .prefix("forge-wiki-concurrent-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let owner = GitAccount::create(&postgres, root, &base, "owner");
    let api = Api::new(&base, &owner);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"manual","visibility":"private","initialize_with_readme":true}),
    );
    let wiki = format!("/api/v4/projects/{}/wikis", project["id"]);
    let gate = Barrier::new(6);
    let created: [_; 6] = thread::scope(|scope| {
        let requests: [_; 6] = std::array::from_fn(|edition| {
            let (gate, wiki) = (&gate, &wiki);
            scope.spawn(move || {
                gate.wait();
                api.send(
                    "POST",
                    wiki,
                    Some(json!({"title":"Home","content":format!("edition {edition}\n")})),
                )
            })
        });
        requests.map(|request| request.join().unwrap())
    });
    let mut statuses = created.each_ref().map(|(status, _)| *status);
    statuses.sort_unstable();
    assert_eq!(statuses, [201, 400, 400, 400, 400, 400]);
    let (_, first) = created.iter().find(|(status, _)| *status == 201).unwrap();
    let first: Value = serde_json::from_str(first).unwrap();

    let (port, known_hosts) = git_ssh::listen_info(root);
    let key = git_ssh::SshKey::register(root, "owner", api);
    let http = format!("{base}/owner/manual.wiki.git");
    let ssh = format!("ssh://git@127.0.0.1:{port}/owner/manual.wiki.git");
    let http_work = root.join("http");
    let ssh_work = root.join("ssh");
    checked(owner.git(root).args(["clone", &http]).arg(&http_work));
    checked(
        key.git(&owner, root, &known_hosts)
            .args(["clone", &ssh])
            .arg(&ssh_work),
    );
    for (name, work) in [("http", &http_work), ("ssh", &ssh_work)] {
        fs::write(work.join("Home.md"), format!("from {name}\n")).unwrap();
        checked(
            owner
                .git(work)
                .args(["commit", "-am", &format!("Edit over {name}")]),
        );
    }

    let gate = Barrier::new(2);
    let attempted = thread::scope(|scope| {
        let gate = &gate;
        [
            ("http", &http_work, owner.git(&http_work)),
            ("ssh", &ssh_work, key.git(&owner, &ssh_work, &known_hosts)),
        ]
        .map(|(name, work, mut git)| {
            scope.spawn(move || {
                gate.wait();
                let result = git.args(["push", "origin", "HEAD:main"]).output().unwrap();
                (name, work, result.status.success())
            })
        })
        .map(|push| push.join().unwrap())
    });
    assert_eq!(
        attempted.iter().filter(|(_, _, success)| *success).count(),
        1
    );
    let (winner, work, _) = attempted
        .into_iter()
        .find(|(_, _, success)| *success)
        .unwrap();
    let winner_sha = revision(&owner, work, "HEAD");
    let content = format!("from {winner}\n");
    for suffix in [String::new(), format!("?version={winner_sha}")] {
        let page = api.get(&format!("{wiki}/Home{suffix}"));
        assert_eq!(page["wiki_page_meta_id"], first["wiki_page_meta_id"]);
        assert_eq!(page["content"], content);
    }

    let canonical = fs::read_dir(root.join("repos"))
        .unwrap()
        .map(|entry| entry.unwrap().path().join("forge-wiki.git"))
        .find(|path| path.is_dir())
        .unwrap();
    let git = || {
        let mut git = owner.git(root);
        git.arg("--git-dir").arg(&canonical);
        git
    };
    assert_eq!(checked(git().args(["rev-list", "--count", "main"])), b"2\n");
    assert_eq!(
        checked(git().args(["show", "main:Home.md"])),
        content.as_bytes()
    );
    checked(git().args(["fsck", "--full", "--no-dangling"]));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn syncs_the_first_wiki_push_over_ssh_with_rest_and_key_revocation() {
    let temp = tempfile::Builder::new()
        .prefix("forge-wiki-ssh-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner_account, outsider_account] =
        ["owner", "outsider"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let api = Api::new(&base, &owner_account);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "project", "visibility": "private", "initialize_with_readme": true}),
    );
    let prefix = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    let pushed = format!("{prefix}/wikis/New%20Page");
    let page = format!("{prefix}/wikis/New-Page");
    let (port, known_hosts) = git_ssh::listen_info(root);
    let owner_key = git_ssh::SshKey::register(root, "owner", api);
    let outsider_key =
        git_ssh::SshKey::register(root, "outsider", Api::new(&base, &outsider_account));
    let address = format!("ssh://git@127.0.0.1:{port}/owner/project.wiki.git");
    let http = format!("{base}/owner/project.wiki.git");
    let client = root.join("client");
    let ssh = |work: &Path| owner_key.git(&owner_account, work, &known_hosts);
    let git = |work: &Path| owner_account.git(work);
    denied(
        outsider_key
            .git(&outsider_account, root, &known_hosts)
            .args(["ls-remote", &address]),
        "",
    );
    checked(ssh(root).args(["clone", &address]).arg(&client));
    checked(git(&client).args(["symbolic-ref", "HEAD", "refs/heads/main"]));
    checked(git(&client).args(["config", "user.name", "Wiki Editor"]));
    checked(git(&client).args(["config", "user.email", "editor@example.invalid"]));
    fs::write(client.join("New Page.md"), "from OpenSSH\n").unwrap();
    checked(git(&client).args(["add", "."]));
    checked(git(&client).args(["commit", "-m", "First page over SSH"]));
    checked(ssh(&client).args(["push", "origin", "HEAD:main"]));
    let first = revision(&owner_account, &client, "HEAD");
    assert_eq!(api.get(&pushed)["content"], json!("from OpenSSH\n"));
    api.expect("GET", &page, None, 404);
    let refs = String::from_utf8(checked(git(root).args(["ls-remote", &http, "HEAD"]))).unwrap();
    assert_eq!(refs.split_whitespace().next(), Some(first.as_str()));
    let saved = api.put(&pushed, json!({"content": "updated from REST\n"}));
    assert_eq!(saved["slug"], "New-Page");
    checked(ssh(&client).args(["pull", "--ff-only"]));
    assert!(!client.join("New Page.md").exists());
    assert_eq!(
        fs::read_to_string(client.join("New-Page.md")).unwrap(),
        "updated from REST\n"
    );
    let stable = revision(&owner_account, &client, "HEAD");
    api.put(&prefix, json!({"wiki_access_level": "disabled"}));
    denied(ssh(root).args(["ls-remote", &address]), "");
    api.put(&prefix, json!({"wiki_access_level": "enabled"}));
    api.expect("POST", &format!("{prefix}/archive"), None, 201);
    let refs = String::from_utf8(checked(ssh(root).args(["ls-remote", &address, "HEAD"]))).unwrap();
    assert!(refs.contains(&stable));
    fs::write(client.join("New-Page.md"), "after archive\n").unwrap();
    checked(git(&client).args(["commit", "-am", "Edit archived wiki"]));
    denied(ssh(&client).args(["push", "origin", "HEAD:main"]), "");
    assert_eq!(api.get(&page)["content"], json!("updated from REST\n"));
    api.expect("POST", &format!("{prefix}/unarchive"), None, 201);
    checked(ssh(&client).args(["push", "origin", "HEAD:main"]));
    api.expect(
        "DELETE",
        &format!("/api/ssh-keys/{}", owner_key.id()),
        None,
        204,
    );
    denied(ssh(root).args(["ls-remote", &address]), "");
    assert_eq!(api.get(&page)["content"], json!("after archive\n"));
}
