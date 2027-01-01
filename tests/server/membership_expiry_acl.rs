// Ported from tests/membership_expiry_acl.py: date-based authorization
// boundaries, inherited and direct role fallback through overlapping group
// and project grants, Git HTTP/SSH read and push, live Git LFS credentials,
// private project visibility and renewed access.
use crate::transport::git_ssh::{SshKey, listen_info};
use crate::{Api, GitAccount, Postgres, checked, request_bytes, serve_with_args};
use serde_json::{Value, json};
use std::fs;
use std::process::Command;

fn psql(postgres: &Postgres, statement: &str) -> String {
    let mut command = Command::new("psql");
    command.args(["-XAtq", "-d", postgres.dsn.as_str(), "-c", statement]);
    String::from_utf8(checked(&mut command)).unwrap()
}

// The LFS batch endpoint with a ticket credential, mirroring the driver's
// lfs.request() call against info/lfs/objects/batch.
fn batch(base: &str, path: &str, auth: &str, operation: &str) -> u16 {
    let (status, _) = request_bytes(
        base,
        path,
        &[
            "--request",
            "POST",
            "--header",
            auth,
            "--header",
            "Accept: application/vnd.git-lfs+json",
            "--header",
            "Content-Type: application/vnd.git-lfs+json",
            "--data",
            &json!({"operation": operation, "objects": [{"oid": "f".repeat(64), "size": 32}]})
                .to_string(),
        ],
    );
    status
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, curl, flock and OpenSSH"]
fn dates_gate_inherited_and_direct_roles_across_git_and_lfs() {
    let temp = tempfile::Builder::new()
        .prefix("forge-expiry-acl-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let postgres = Postgres::start(root);
    let (app, base) = serve_with_args(postgres.forge(), root, &["--ssh-listen", "127.0.0.1:0"]);
    let [owner, member] =
        ["owner", "member"].map(|name| GitAccount::create(&postgres, root, &base, name));
    let owner_api = Api::new(&base, &owner);
    let member_api = Api::new(&base, &member);
    let member_id = member_api.get("/api/v4/user")["id"].as_i64().unwrap();
    let owner_id = owner_api.get("/api/v4/user")["id"].as_i64().unwrap();

    // A grant is active only strictly after its expiry date; NULL never expires.
    let today = "(statement_timestamp() AT TIME ZONE 'UTC')::date";
    assert_eq!(
        psql(&postgres, &format!(
            "SELECT forge_membership_active(NULL),forge_membership_active({today}-1),forge_membership_active({today}),forge_membership_active({today}+1)"
        ))
        .trim(),
        "t|f|f|t"
    );

    let top = owner_api.post(
        "/api/v4/groups",
        json!({"name": "engineering", "path": "engineering"}),
    );
    let top_id = top["id"].as_i64().unwrap();
    let sub = owner_api.post(
        "/api/v4/groups",
        json!({"name": "platform", "path": "platform", "parent_id": top_id}),
    );
    let sub_id = sub["id"].as_i64().unwrap();
    let project = owner_api.post(
        "/api/v4/projects",
        json!({"name": "git", "namespace_id": sub_id, "initialize_with_readme": true}),
    );
    let project_id = project["id"].as_i64().unwrap();
    let project_path = format!("/api/v4/projects/{project_id}");
    let repo_path = project["path_with_namespace"].as_str().unwrap().to_owned();
    let http_url = project["http_url_to_repo"].as_str().unwrap().to_owned();
    let lfs_path = format!("/{repo_path}.git/info/lfs/objects/batch");

    // The member starts as a Reporter of the top group.
    owner_api.expect(
        "POST",
        &format!("/api/v4/groups/{top_id}/members"),
        Some(json!({"user_id": member_id, "access_level": 20})),
        201,
    );

    let dates = psql(
        &postgres,
        &format!("SELECT {today}-1,{today},{today}+1,{today}+3"),
    )
    .trim()
    .to_owned();
    let (past, present, tomorrow, future) = {
        let mut parts = dates.split('|');
        (
            parts.next().unwrap().to_owned(),
            parts.next().unwrap().to_owned(),
            parts.next().unwrap().to_owned(),
            parts.next().unwrap().to_owned(),
        )
    };

    // A lower direct role predates the higher inherited role, as required by
    // CE: both the direct project grant and the inherited group grant accept
    // and reject the same expiry transitions.
    let direct_path = format!("{project_path}/members/{member_id}");
    let group_path = format!("/api/v4/groups/{sub_id}/members/{member_id}");
    for (path, level) in [(direct_path.as_str(), 30), (group_path.as_str(), 40)] {
        let collection = path.rsplit_once('/').unwrap().0;
        let created = owner_api.expect(
            "POST",
            collection,
            Some(json!({"user_id": member_id, "access_level": level, "expires_at": future})),
            201,
        );
        assert_eq!(
            serde_json::from_str::<Value>(&created).unwrap()["expires_at"],
            json!(future)
        );
        owner_api.expect(
            "PUT",
            path,
            Some(json!({"access_level": level, "expires_at": past})),
            400,
        );
        let edited = owner_api.expect("PUT", path, Some(json!({"access_level": level})), 200);
        assert_eq!(
            serde_json::from_str::<Value>(&edited).unwrap()["expires_at"],
            json!(future)
        );
        let cleared = owner_api.expect(
            "PUT",
            path,
            Some(json!({"access_level": level, "expires_at": null})),
            200,
        );
        assert!(serde_json::from_str::<Value>(&cleared).unwrap()["expires_at"].is_null());
        let dated = owner_api.expect(
            "PUT",
            path,
            Some(json!({"access_level": level, "expires_at": present})),
            200,
        );
        assert_eq!(
            serde_json::from_str::<Value>(&dated).unwrap()["expires_at"],
            json!(present)
        );
        // A grant expiring today is already inactive.
        owner_api.expect("GET", path, None, 404);
        let plain = owner_api.expect(
            "POST",
            collection,
            Some(json!({"user_id": member_id, "access_level": level})),
            201,
        );
        assert!(serde_json::from_str::<Value>(&plain).unwrap()["expires_at"].is_null());
    }
    // The owner cannot be given an expiry.
    owner_api.expect(
        "PUT",
        &format!("/api/v4/groups/{top_id}/members/{owner_id}"),
        Some(json!({"access_level": 50, "expires_at": future})),
        400,
    );

    let project_uuid = psql(
        &postgres,
        &format!("SELECT id FROM public.forge_projects WHERE api_id={project_id}"),
    )
    .trim()
    .to_owned();
    let role = || {
        psql(
            &postgres,
            &format!(
                "SELECT role FROM project_access WHERE id='{project_uuid}' AND actor='member'"
            ),
        )
        .trim()
        .to_owned()
    };
    let group_expiry = |namespace: i64, date: &str| {
        let value = if date == "NULL" {
            "NULL".to_string()
        } else {
            format!("'{date}'")
        };
        psql(
            &postgres,
            &format!(
                "UPDATE group_members SET expires_at={value} WHERE namespace_id={namespace} AND username='member'"
            ),
        )
    };
    let direct_expiry = |date: &str| {
        psql(
            &postgres,
            &format!(
                "UPDATE members SET expires_at='{date}' WHERE project_id='{project_uuid}' AND username='member'"
            ),
        )
    };
    let projected = || owner_api.get(&format!("{project_path}/members/all/{member_id}"));

    // SSH identity and LFS tickets.
    let key = SshKey::register(root, "member", member_api);
    let (port, known_hosts) = listen_info(root);
    let ssh_url = format!("ssh://git@127.0.0.1:{port}/{repo_path}.git");
    let authenticate_path = format!("{repo_path}.git");
    let ticket = |operation: &str| -> String {
        let mut probe = key.ssh(&known_hosts);
        probe.args([
            "-p",
            port.as_str(),
            "git@127.0.0.1",
            "git-lfs-authenticate",
            authenticate_path.as_str(),
            operation,
        ]);
        let grant: Value = serde_json::from_slice(&checked(&mut probe)).unwrap();
        format!(
            "Authorization: {}",
            grant["header"]["Authorization"].as_str().unwrap()
        )
    };
    let upload = ticket("upload");
    let download = ticket("download");
    assert_eq!(batch(&base, &lfs_path, &upload, "upload"), 200);
    assert_eq!(batch(&base, &lfs_path, &download, "download"), 200);
    let mut ls = key.git(&member, root, &known_hosts);
    ls.args(["ls-remote", &ssh_url, "main"]);
    assert!(!checked(&mut ls).is_empty());
    assert_eq!(role(), "maintainer");

    // The inherited grant outlives the direct one; the projected expiry follows
    // the longest grant, and a permanent direct role wins an equal-level tie.
    group_expiry(sub_id, &future);
    assert_eq!(projected()["expires_at"], json!(future));
    assert_eq!(
        owner_api.get(&format!("/api/v4/groups/{sub_id}/members/{member_id}"))["expires_at"],
        json!(future)
    );
    psql(
        &postgres,
        &format!(
            "UPDATE group_members SET access_level=30 WHERE namespace_id={sub_id} AND username='member'"
        ),
    );
    assert_eq!(projected()["access_level"], json!(30));
    assert!(projected()["expires_at"].is_null());
    direct_expiry(&tomorrow);
    assert_eq!(projected()["expires_at"], json!(future));
    assert_eq!(owner_api.get(&direct_path)["expires_at"], json!(tomorrow));
    psql(
        &postgres,
        &format!(
            "UPDATE group_members SET access_level=40 WHERE namespace_id={sub_id} AND username='member'"
        ),
    );
    group_expiry(sub_id, &present);
    assert_eq!(role(), "writer");
    assert_eq!(projected()["expires_at"], json!(tomorrow));
    let listed = owner_api.get(&format!("/api/v4/groups/{sub_id}/members"));
    assert!(
        listed
            .as_array()
            .unwrap()
            .iter()
            .all(|row| row["id"].as_i64().unwrap() != member_id)
    );

    // The direct developer still pushes while the grant is active.
    let work = root.join("checkout");
    let mut command = member.git(root);
    command.args(["clone", &http_url]).arg(&work);
    checked(&mut command);
    fs::write(work.join("member-change"), "member's change\n").unwrap();
    let mut command = member.git(&work);
    command.args(["add", "."]);
    checked(&mut command);
    let mut command = member.git(&work);
    command.args(["commit", "-m", "Still a direct developer"]);
    checked(&mut command);
    let mut command = member.git(&work);
    command.args(["push", "origin", "HEAD:refs/heads/topic"]);
    checked(&mut command);

    // The direct grant expires: the inherited Reporter keeps read access but
    // loses write access everywhere.
    direct_expiry(&past);
    assert_eq!(role(), "reader");
    assert!(batch(&base, &lfs_path, &upload, "upload") >= 400);
    assert_eq!(batch(&base, &lfs_path, &download, "download"), 200);
    let mut command = key.git(&member, &work, &known_hosts);
    command.args(["push", &ssh_url, "HEAD:refs/heads/denied"]);
    assert!(!command.output().unwrap().status.success());
    let mut command = member.git(&work);
    command.args(["ls-remote", &http_url, "refs/heads/topic"]);
    assert!(!checked(&mut command).is_empty());
    let mut command = member.git(&work);
    command.args(["push", "origin", "HEAD:refs/heads/another"]);
    assert!(!command.output().unwrap().status.success());

    // The top group expires too: read access is gone everywhere.
    group_expiry(top_id, &present);
    assert_eq!(role(), "");
    assert!(batch(&base, &lfs_path, &download, "download") >= 400);
    let mut command = key.git(&member, &work, &known_hosts);
    command.args(["ls-remote", &ssh_url, "main"]);
    assert!(!command.output().unwrap().status.success());
    assert_eq!(member_api.send("GET", &project_path, None).0, 404);
    let mut command = member.git(&work);
    command.args(["ls-remote", &http_url, "refs/heads/main"]);
    assert!(!command.output().unwrap().status.success());

    // Renewing the inherited grant restores the Maintainer role and visibility.
    group_expiry(sub_id, &tomorrow);
    assert_eq!(role(), "maintainer");
    assert_eq!(member_api.send("GET", &project_path, None).0, 200);
    group_expiry(sub_id, "NULL");
    assert_eq!(role(), "maintainer");
    drop(app);
}
