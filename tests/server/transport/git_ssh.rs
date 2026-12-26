use super::{POLICIES, create_project, denied, revision, set_role};
use crate::{Api, GitAccount, Postgres, TestProcess, checked, serve_with_args, wait_for};
use rand::{Rng, SeedableRng, rngs::StdRng};
use serde_json::json;
use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
};

const SSH_OPTIONS: &[&str] = &[
    "-F",
    "/dev/null",
    "-o",
    "IdentitiesOnly=yes",
    "-o",
    "BatchMode=yes",
    "-o",
    "HostKeyAlias=forge-test",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "GlobalKnownHostsFile=/dev/null",
    "-o",
    "ConnectTimeout=5",
];

pub(crate) struct SshKey {
    id: String,
    path: PathBuf,
}

impl SshKey {
    pub(crate) fn id(&self) -> &str {
        &self.id
    }

    pub(crate) fn register(root: &Path, name: &str, api: Api<'_>) -> Self {
        let path = root.join(format!("client-{name}"));
        checked(
            Command::new("ssh-keygen")
                .args(["-q", "-t", "ed25519", "-N", "", "-f"])
                .arg(&path),
        );
        let public_key = fs::read_to_string(path.with_extension("pub")).unwrap();
        let data = json!({"title": name, "public_key": public_key});
        let key = api.post("/api/ssh-keys", data.clone());
        assert!(key["fingerprint"].as_str().unwrap().starts_with("SHA256:"));
        api.expect("POST", "/api/ssh-keys", Some(data), 409);
        Self {
            id: key["id"].as_str().unwrap().to_owned(),
            path,
        }
    }

    pub(crate) fn git(&self, account: &GitAccount, work: &Path, known_hosts: &Path) -> Command {
        let mut git = account.git(work);
        git.env("FORGE_TEST_SSH_KEY", &self.path)
            .env("FORGE_TEST_KNOWN_HOSTS", known_hosts)
            .env_remove("FORGE_TEST_SSH_CONTROL")
            .env("GIT_SSH_VARIANT", "ssh")
            .env(
                "GIT_SSH_COMMAND",
                format!(
                    r#"ssh {} -i "$FORGE_TEST_SSH_KEY" -o UserKnownHostsFile="$FORGE_TEST_KNOWN_HOSTS" -S "${{FORGE_TEST_SSH_CONTROL:-none}}""#,
                    SSH_OPTIONS.join(" "),
                ),
            );
        git
    }

    // The raw ssh probe git-lfs itself runs over an SSH remote, so a test can
    // call git-lfs-authenticate directly instead of going through git.
    pub(crate) fn ssh(&self, known_hosts: &Path) -> Command {
        let mut command = Command::new("ssh");
        command
            .args(SSH_OPTIONS)
            .arg("-i")
            .arg(&self.path)
            .arg("-o")
            .arg(format!("UserKnownHostsFile={}", known_hosts.display()));
        command
    }
}

pub(crate) fn ssh_port(root: &Path) -> String {
    wait_for(15, "the loopback SSH listener", || {
        let log = fs::read_to_string(root.join("app.log")).unwrap();
        let address = crate::listener_address(&log, "SSH listening on ")?;
        Some(address.port().to_string())
    })
}

pub(crate) fn listen_info(root: &Path) -> (String, PathBuf) {
    let port = ssh_port(root);
    let public_host = checked(
        Command::new("ssh-keygen")
            .args(["-y", "-f"])
            .arg(root.join("repos/.forge-ssh-host-key")),
    );
    let known_hosts = root.join("known-hosts");
    fs::write(
        &known_hosts,
        [b"forge-test ", public_host.as_slice()].concat(),
    )
    .unwrap();
    (port, known_hosts)
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl and OpenSSH"]
fn enforces_ssh_project_roles_and_key_revocation_on_reused_connections() {
    let root = tempfile::Builder::new()
        .prefix("forge-git-ssh-")
        .tempdir()
        .unwrap();
    let root = root.path();
    let postgres = Postgres::start(root);
    let (_app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, reader] =
        ["alice", "reader"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let (port, known_hosts) = listen_info(root);
    let ssh = format!("ssh://git@127.0.0.1:{port}/alice/demo.git");
    let http = format!("{base}/alice/demo.git");

    let [owner_api, reader_api] = [&owner, &reader].map(|account| Api::new(&base, account));
    create_project(owner_api);
    set_role(owner_api, "writer");
    let owner_key = SshKey::register(root, "alice", owner_api);
    let reader_key = SshKey::register(root, "reader", reader_api);

    let work = root.join("source");
    checked(owner.git(root).args(["init", "-b", "main"]).arg(&work));
    checked(
        owner
            .git(&work)
            .args(["commit", "--allow-empty", "-m", "Base"]),
    );
    checked(owner.git(&work).args(["push", &http, "main"]));
    let clone = root.join("ssh-copy");
    let trace = root.join("packets");
    checked(
        owner_key
            .git(&owner, root, &known_hosts)
            .env("GIT_TRACE_PACKET", &trace)
            .args(["-c", "protocol.version=2", "clone", &ssh])
            .arg(&clone),
    );
    assert!(fs::read_to_string(trace).unwrap().contains("version 2"));
    assert_eq!(
        revision(&owner, &clone, "HEAD"),
        revision(&owner, &work, "HEAD")
    );

    let mut sample = vec![0; 1024 * 1024];
    StdRng::seed_from_u64(42).fill_bytes(&mut sample);
    fs::write(clone.join("ssh.bin"), sample).unwrap();
    checked(reader.git(&clone).args(["add", "ssh.bin"]));
    checked(reader.git(&clone).args(["commit", "-m", "Pushed over SSH"]));
    checked(reader_key.git(&reader, &clone, &known_hosts).args([
        "push",
        &ssh,
        "HEAD:refs/heads/from-ssh",
    ]));
    checked(reader.git(&work).args(["fetch", &http, "from-ssh"]));
    assert_eq!(
        revision(&reader, &work, "FETCH_HEAD"),
        revision(&reader, &clone, "HEAD")
    );
    assert_eq!(
        checked(
            owner_key
                .git(&owner, root, &known_hosts)
                .args(["ls-remote", &ssh])
        ),
        checked(owner.git(root).args(["ls-remote", &http])),
    );
    owner_api.expect("PUT", POLICIES, Some(json!({"pattern": "release/*"})), 204);
    denied(
        owner_key.git(&owner, &clone, &known_hosts).args([
            "push",
            &ssh,
            "HEAD:refs/heads/release/ssh",
        ]),
        "protected branch",
    );

    let control = root.join("control");
    let _master = TestProcess::start(
        Command::new("ssh")
            .args(SSH_OPTIONS)
            .arg("-i")
            .arg(&reader_key.path)
            .arg("-o")
            .arg(format!("UserKnownHostsFile={}", known_hosts.display()))
            .args(["-M", "-N", "-S"])
            .arg(&control)
            .args(["-p", &port, "git@127.0.0.1"]),
        &root.join("ssh-master.log"),
    );
    wait_for(10, "the SSH control socket", || {
        control.exists().then_some(())
    });
    let reused = |work| {
        let mut git = reader_key.git(&reader, work, &known_hosts);
        git.env("FORGE_TEST_SSH_CONTROL", &control);
        git
    };
    set_role(owner_api, "reader");
    denied(
        reused(&clone).args(["push", &ssh, "HEAD:refs/heads/no-ssh-write"]),
        "",
    );
    checked(reused(root).args(["ls-remote", &ssh]));
    for (key, status) in [(&owner_key, 404), (&reader_key, 204)] {
        reader_api.expect("DELETE", &format!("/api/ssh-keys/{}", key.id), None, status);
    }
    denied(
        reader_key
            .git(&reader, root, &known_hosts)
            .args(["ls-remote", &ssh]),
        "",
    );
    denied(reused(root).args(["ls-remote", &ssh]), "");
    let refs = checked(
        owner
            .git(root)
            .args(["ls-remote", &http, "refs/heads/no-ssh-write"]),
    );
    assert!(refs.is_empty());
}
