use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
};

const TIME: &str = "2020-01-02T03:04:05Z";

struct Lab {
    root: PathBuf,
    db: Postgres,
}

impl Lab {
    fn start(root: &Path) -> Self {
        Self {
            root: root.to_owned(),
            db: Postgres::start(root),
        }
    }

    fn rows(&self, name: &str, rows: &[Value]) -> PathBuf {
        let path = self.root.join(name);
        let lines: String = rows.iter().map(|row| format!("{row}\n")).collect();
        fs::write(&path, lines).unwrap();
        path
    }

    fn accounts(&self, rows: &[Value], existing: &str) -> Command {
        self.accounts_of("ce-lab", rows, existing)
    }

    fn accounts_of(&self, instance: &str, rows: &[Value], existing: &str) -> Command {
        let source = self.rows("accounts.ndjson", rows);
        let mapping = self.root.join("existing.tsv");
        fs::write(&mapping, existing).unwrap();
        let mut command = self.db.forge();
        command
            .args(["import-accounts", "--source-instance", instance, "--source"])
            .arg(source)
            .arg("--existing")
            .arg(mapping);
        command
    }

    /// Import a relation of source project 8 into `owner/history`.
    fn relation(&self, command: &str, source: &Path) -> Command {
        let mut result = self.db.forge();
        result
            .args([command, "--owner", "owner", "--name", "history"])
            .args(["--source-project", "8", "--source"])
            .arg(source);
        result
    }

    fn ssh_keys(&self, instance: &str, keys: &[Value]) -> Command {
        let mut command = self.db.forge();
        command
            .args(["import-ssh-keys", "--source-instance", instance, "--source"])
            .arg(self.rows("keys.ndjson", keys));
        command
    }

    /// Import a group tree without members for `owner`.
    fn group(&self, source: &Path, owner: &str) -> Command {
        let mut command = self.db.forge();
        command
            .args(["import-groups", "--owner", owner, "--source-root", "2"])
            .arg("--source")
            .arg(source);
        command
    }

    fn sql(&self, query: &str) -> String {
        let mut psql = Command::new("psql");
        psql.args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            self.db.dsn.as_str(),
            "-c",
            query,
        ]);
        text(checked(&mut psql))
    }

    fn blocked(&self) -> String {
        self.sql("SELECT string_agg(username,',' ORDER BY username) FROM accounts WHERE blocked")
    }
}

fn text(output: Vec<u8>) -> String {
    String::from_utf8(output).unwrap().trim().to_owned()
}

fn account(id: i64, username: &str, state: &str, user_type: i64) -> Value {
    json!({
        "id": id, "username": username, "name": "Sam Doe", "state": state, "user_type": user_type,
        "external": false, "verified_primary_email": format!("user{id}@example.test"),
        "profile": {"bio": "Private note"},
    })
}

struct PublicKey {
    text: String,
    fingerprint: String,
}

impl PublicKey {
    fn generate(root: &Path, name: &str) -> Self {
        let key = root.join(name);
        checked(
            Command::new("ssh-keygen")
                .args(["-q", "-t", "ed25519", "-N", "", "-C", "", "-f"])
                .arg(&key),
        );
        let print = text(checked(Command::new("ssh-keygen").args(["-lf"]).arg(&key)));
        let fingerprint = print.split_whitespace().nth(1).unwrap();
        Self {
            text: text(fs::read(key.with_extension("pub")).unwrap()),
            fingerprint: fingerprint.trim_start_matches("SHA256:").to_owned(),
        }
    }

    /// The key as an exported personal key of a source user.
    fn ssh(&self, id: i64, user: i64) -> Value {
        json!({
            "id": id, "user_id": user, "state": "active", "title": "Laptop", "key": self.text,
            "fingerprint_sha256": self.fingerprint, "usage_type": 1, "created_at": TIME,
            "expires_at": "2999-01-01T00:00:00Z", "isolated_organization": false,
        })
    }
}

/// Run a command that must succeed and return its summary.
fn summary(command: &mut Command) -> String {
    let output = command.output().unwrap();
    let message = String::from_utf8(output.stderr).unwrap();
    assert!(output.status.success(), "{message}");
    message
}

/// Run a command that must fail and return its message.
fn refused(command: &mut Command) -> String {
    let output = command.output().unwrap();
    assert!(!output.status.success());
    String::from_utf8(output.stderr).unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, ssh-keygen and curl"]
fn restricted_authors_keep_their_history_without_access() {
    let temp = tempfile::Builder::new().prefix("gc-").tempdir().unwrap();
    let root = temp.path();
    let lab = Lab::start(root);
    let owner_token = text(checked(lab.db.forge().args(["create-user", "owner"])));
    let accounts = [
        account(7, "sam", "active", 0),
        account(8, "sam-old", "blocked", 0),
        account(9, "project_8_bot", "active", 6),
        account(10, "ghost", "active", 5),
        account(11, "GitLab-Security-Bot", "active", 8),
    ];
    let users = checked(&mut lab.accounts(&accounts, ""));
    assert_eq!(
        String::from_utf8_lossy(&users),
        "7\tsam\n8\tsam-old\n9\tproject_8_bot\n10\tghost\n"
    );
    assert_eq!(lab.blocked(), "ghost,project_8_bot,sam-old");
    let private = "SELECT string_agg(username,',') FROM accounts
                   WHERE primary_email IS NOT NULL OR profile_details IS NOT NULL";
    assert_eq!(lab.sql(private), "sam");
    let users_file = root.join("users.tsv");
    fs::write(&users_file, users).unwrap();

    let sam_token = text(checked(lab.db.forge().args(["rotate-token", "sam"])));
    let old_token = text(checked(lab.db.forge().args(["rotate-token", "sam-old"])));
    let (app, base) = serve(lab.db.forge(), root);
    let owner = GitAccount::with_token(root, &base, "owner", &owner_token);
    let sam = GitAccount::with_token(root, &base, "sam", &sam_token);
    let old = GitAccount::with_token(root, &base, "sam-old", &old_token);
    let owner = Api::new(&base, &owner);
    Api::new(&base, &old).expect("GET", "/api/v4/user", None, 403);
    let project = owner.post("/api/v4/projects", json!({"name": "history"}));
    let issues = format!("/api/v4/projects/{}/issues", project["id"]);

    // Every author is preserved, including two people with the same display name.
    let notes = [7, 9, 10].map(|author| {
        json!({
            "id": 100 + author, "project_id": 8, "noteable_type": "Issue", "noteable_id": 70,
            "note": format!("from {author}"), "system": false, "author_id": author,
            "created_at": TIME, "updated_at": TIME,
        })
    });
    let source = lab.rows(
        "issues.ndjson",
        &[json!({
            "id": 70, "iid": 18, "project_id": 8, "author_id": 8, "title": "Old report",
            "description": "text", "confidential": false, "state": "opened",
            "created_at": TIME, "updated_at": TIME,
            "notes": notes,
        })],
    );
    checked(
        lab.relation("import-issues", &source)
            .arg("--users")
            .arg(&users_file),
    );
    let issue = owner.get(&format!("{issues}/18"));
    assert_eq!(issue["author"]["username"], "sam-old");
    let notes = owner.get(&format!("{issues}/18/notes?sort=asc&order_by=created_at"));
    let mut authors: Vec<_> = notes
        .as_array()
        .unwrap()
        .iter()
        .map(|note| note["author"]["username"].as_str().unwrap())
        .collect();
    authors.sort_unstable();
    assert_eq!(authors, ["ghost", "project_8_bot", "sam"]);

    // The exported memberships do not mention that two of the users are restricted.
    let source = lab.rows(
        "members.ndjson",
        &[7, 8, 9].map(|user| {
            json!({"id": 400 + user, "source_type": "Project", "source_id": 8,
                   "user_id": user, "access_level": 40})
        }),
    );
    for _ in 0..2 {
        checked(
            lab.relation("import-project-members", &source)
                .arg("--users")
                .arg(&users_file),
        );
        let members = "SELECT string_agg(username,',') FROM members WHERE username<>'owner'";
        assert_eq!(lab.sql(members), "sam");
    }

    // Keys do not reach a restricted account.
    let key = PublicKey::generate(root, "key");
    let ssh = key.ssh(1, 8);
    let deploy = json!({
        "id": 2, "project_id": 8, "user_id": 8, "title": "Deploy", "key": key.text,
        "fingerprint_sha256": key.fingerprint, "created_at": TIME, "last_used_at": null,
        "expires_at": null, "can_push": true,
    });
    let message = "source account 8 is restricted and cannot own credentials";
    assert!(refused(&mut lab.ssh_keys("ce-lab", &[ssh])).contains(message));
    assert_eq!(lab.sql("SELECT count(*) FROM ssh_keys"), "0");

    // An account blocked before the cutover loses its access and does not get it back.
    let sam = Api::new(&base, &sam);
    sam.get("/api/v4/user");
    checked(&mut lab.accounts(&[account(7, "sam", "blocked", 0)], ""));
    sam.expect("GET", "/api/v4/user", None, 403);
    checked(&mut lab.accounts(&accounts, ""));
    sam.expect("GET", "/api/v4/user", None, 403);
    assert_eq!(lab.blocked(), "ghost,project_8_bot,sam,sam-old");

    // Deploy keys are imported while the server is stopped.
    drop(app);
    let source = lab.rows("deploy.ndjson", &[deploy]);
    let mut command = lab.relation("import-deploy-keys", &source);
    let refusal = refused(command.args(["--source-instance", "ce-lab"]));
    assert!(refusal.contains(message), "{refusal}");
    assert_eq!(lab.sql("SELECT count(*) FROM ssh_keys"), "0");
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn account_replays_respect_local_decisions() {
    let temp = tempfile::Builder::new().prefix("gc-").tempdir().unwrap();
    let lab = Lab::start(temp.path());
    checked(lab.db.forge().args(["create-user", "local"]));
    let active = account(7, "sam", "active", 0);
    let bot = account(11, "GitLab-Security-Bot", "active", 8);

    // A restricted author never takes over an active local account, by name or by mapping.
    let taken = account(8, "local", "blocked", 0);
    let message = refused(&mut lab.accounts(&[active.clone(), taken], ""));
    assert!(message.contains("source account 8"), "{message}");
    let message = refused(&mut lab.accounts(&[active.clone(), bot.clone()], "11\tlocal\n"));
    assert!(
        message.contains("mapped to an active local user"),
        "{message}"
    );
    assert_eq!(lab.sql("SELECT count(*) FROM gitlab_account_imports"), "0");

    // The operator can choose a new name for an author, or reuse a blocked account.
    checked(&mut lab.accounts(&[active.clone(), bot.clone()], "11\tsecurity-bot\n"));
    assert_eq!(lab.blocked(), "security-bot");
    lab.sql("UPDATE accounts SET blocked=true WHERE username='local'");
    checked(&mut lab.accounts(&[account(8, "gone", "deactivated", 0)], "8\tlocal\n"));
    assert_eq!(lab.blocked(), "local,security-bot");

    // A local block and a rename on the source do not change the identity.
    lab.sql("UPDATE accounts SET blocked=true WHERE username='sam'");
    let renamed = account(7, "samuel", "active", 0);
    let output = checked(&mut lab.accounts(&[renamed], ""));
    assert_eq!(output, b"7\tsam\n");
    assert_eq!(lab.blocked(), "local,sam,security-bot");

    // An import does not lock out an administrator.
    lab.sql("UPDATE accounts SET blocked=false,instance_admin=true WHERE username='sam'");
    let message = refused(&mut lab.accounts(&[account(7, "sam", "blocked", 0)], ""));
    assert!(message.contains("is an administrator"), "{message}");
    assert_eq!(lab.blocked(), "local,security-bot");

    // A replay neither reverts a local unblock nor reports the account as blocked.
    lab.sql("UPDATE accounts SET instance_admin=false WHERE username='sam'");
    let message = summary(&mut lab.accounts(&[account(7, "sam", "blocked", 0)], ""));
    assert!(
        message.contains("1 newly blocked, 0 kept restricted."),
        "{message}"
    );
    assert_eq!(lab.blocked(), "local,sam,security-bot");
    lab.sql("UPDATE accounts SET blocked=false WHERE username='sam'");
    let snapshot = [active];
    for _ in 0..2 {
        let message = summary(&mut lab.accounts(&snapshot, ""));
        assert!(
            message.contains("0 newly blocked, 1 kept restricted."),
            "{message}"
        );
        assert_eq!(lab.blocked(), "local,security-bot");
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, ssh-keygen and curl"]
fn a_restriction_applies_to_every_source_of_a_shared_account() {
    let temp = tempfile::Builder::new().prefix("gc-").tempdir().unwrap();
    let root = temp.path();
    let lab = Lab::start(root);
    let token = text(checked(lab.db.forge().args(["create-user", "owner"])));
    let (_app, base) = serve(lab.db.forge(), root);
    let owner = GitAccount::with_token(root, &base, "owner", &token);
    let owner = Api::new(&base, &owner);
    let project = owner.post("/api/v4/projects", json!({"name": "history"}));
    let issue = format!("/api/v4/projects/{}/issues/18", project["id"]);

    // Two source instances share one local account.
    checked(&mut lab.accounts(&[account(7, "sam", "active", 0)], ""));
    let second = || lab.accounts_of("ce-two", &[account(70, "samuel", "active", 0)], "70\tsam\n");
    let users = root.join("users.tsv");
    fs::write(&users, checked(&mut second())).unwrap();
    let keys =
        [(1, "old"), (2, "new")].map(|(id, name)| PublicKey::generate(root, name).ssh(id, 70));
    checked(&mut lab.ssh_keys("ce-two", &keys[..1]));

    // The first one restricts it, and an administrator unblocks it on the target.
    checked(&mut lab.accounts(&[account(7, "sam", "blocked", 0)], ""));
    lab.sql("UPDATE accounts SET blocked=false WHERE username='sam'");
    let imported = lab.sql("SELECT count(*) FROM ssh_keys");

    let member = json!({
        "id": 400, "source_type": "Project", "source_id": 8, "user_id": 70, "access_level": 40,
    });
    let members = lab.rows("members.ndjson", &[member]);
    let issues = lab.rows(
        "issues.ndjson",
        &[json!({
            "id": 70, "iid": 18, "project_id": 8, "author_id": 70, "title": "Old report",
            "description": "text", "confidential": false, "state": "opened",
            "created_at": TIME, "updated_at": TIME, "notes": [],
        })],
    );
    for _ in 0..2 {
        assert_eq!(checked(&mut second()), b"70\tsam\n");
        for (command, source) in [
            ("import-project-members", &members),
            ("import-issues", &issues),
        ] {
            checked(lab.relation(command, source).arg("--users").arg(&users));
        }
        checked(&mut lab.ssh_keys("ce-two", &keys[..1]));
        let refusal = refused(&mut lab.ssh_keys("ce-two", &keys));
        let message = "source account 70 is restricted and cannot own credentials";
        assert!(refusal.contains(message), "{refusal}");

        let grants = "SELECT count(*) FROM members WHERE username='sam'";
        assert_eq!(lab.sql(grants), "0");
        assert_eq!(lab.sql("SELECT count(*) FROM ssh_keys"), imported);
        assert_eq!(owner.get(&issue)["author"]["username"], "sam");
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables"]
fn an_attribution_only_account_cannot_own_a_group() {
    let temp = tempfile::Builder::new().prefix("gc-").tempdir().unwrap();
    let lab = Lab::start(temp.path());
    let accounts = [
        account(7, "sam", "active", 0),
        account(8, "sam-old", "blocked", 0),
    ];
    let users = temp.path().join("users.tsv");
    fs::write(&users, checked(&mut lab.accounts(&accounts, ""))).unwrap();
    let source = temp.path().join("groups");
    fs::create_dir(&source).unwrap();
    fs::write(source.join("_all.ndjson"), "2\n").unwrap();
    let group = json!({"id": 2, "name": "Team", "path": "team", "parent_id": null});
    fs::write(source.join("2.json"), group.to_string()).unwrap();

    let traces = "SELECT (SELECT count(*) FROM namespaces WHERE kind='group'),
                         (SELECT count(*) FROM gitlab_group_imports),
                         (SELECT count(*) FROM group_members)";
    let message = "account sam-old exists only as the author of imported records";
    let refusal = refused(&mut lab.group(&source, "sam-old"));
    assert!(refusal.contains(message), "{refusal}");
    let refusal = refused(lab.group(&source, "sam-old").arg("--users").arg(&users));
    assert!(refusal.contains(message), "{refusal}");
    assert_eq!(lab.sql(traces), "0|0|0");

    // An active owner succeeds, also when the import is repeated with the memberships.
    checked(&mut lab.group(&source, "sam"));
    checked(lab.group(&source, "sam").arg("--users").arg(&users));
    assert_eq!(lab.sql(traces), "1|1|1");
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git, ssh-keygen and curl"]
fn locally_blocked_accounts_keep_review_authorship_without_new_grants() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let lab = Lab::start(root);
    let (_app, base) = serve(lab.db.forge(), root);
    let owner = GitAccount::create(&lab.db, root, &base, "owner");
    let owner = Api::new(&base, &owner);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"history","initialize_with_readme":true}),
    );
    let mut external = account(10, "external", "active", 0);
    external["external"] = json!(true);
    let mut accounts = [
        account(7, "sam", "active", 0),
        account(8, "former", "deactivated", 0),
        account(9, "robot", "active", 6),
        external,
        account(11, "other", "active", 0),
    ];
    let mapping = checked(&mut lab.accounts(&accounts, ""));
    let users = root.join("users.tsv");
    fs::write(&users, &mapping).unwrap();
    // Two active users share a display name. One is blocked on the target
    // and renamed in the source snapshot before any grants are applied.
    lab.sql("UPDATE accounts SET blocked=true WHERE username='sam'");
    accounts[0]["username"] = json!("renamed");
    let groups = root.join("groups");
    fs::create_dir_all(groups.join("3")).unwrap();
    fs::write(groups.join("_all.ndjson"), "2\n3\n").unwrap();
    for row in [
        json!({"id":2,"name":"Team","path":"team","parent_id":null}),
        json!({"id":3,"name":"Nested","path":"nested","parent_id":2}),
    ] {
        fs::write(groups.join(format!("{}.json", row["id"])), row.to_string()).unwrap();
    }
    let members =
        |kind: &str, id: i64| {
            [7,8,9,10,11].map(|author|json!({
        "id":author+100,"source_id":id,"source_type":kind,"user_id":author,"access_level":30
    }))
        };
    lab.rows("groups/3/members.ndjson", &members("Namespace", 3));
    let roles = lab.rows("project-members.ndjson", &members("Project", 8));
    let key = PublicKey::generate(root, "local").ssh(20, 7);
    let denied = refused(&mut lab.ssh_keys("ce-lab", &[key]));
    assert!(denied.contains("cannot own credentials"), "{denied}");
    assert!(refused(&mut lab.group(&groups, "sam")).contains("cannot own a group"));
    let repo = root.join("empty.git");
    checked(
        Command::new("git")
            .args(["init", "--bare", "--initial-branch=main"])
            .arg(&repo),
    );
    for name in ["sam", "former", "robot"] {
        let refusal = refused(
            lab.db
                .forge()
                .args([
                    "import-repository",
                    "--owner",
                    name,
                    "--name",
                    "personal",
                    "--source",
                ])
                .arg(&repo)
                .arg("--repos")
                .arg(root.join("repos")),
        );
        assert!(
            refusal.contains("cannot own an imported project"),
            "{refusal}"
        );
    }
    assert_eq!(
        lab.sql("SELECT count(*) FROM public.forge_projects WHERE name='personal'"),
        "0"
    );
    let notes=[7,9,10,11].map(|author|json!({
        "id":200+author,"noteable_id":87,"noteable_type":"MergeRequest","project_id":8,
        "system":false,"note":format!("author {author}"),"author_id":author,"created_at":TIME,"updated_at":TIME
    }));
    let reviews = lab.rows(
        "reviews.ndjson",
        &[json!({
            "id":87,"iid":15,"source_project_id":8,"target_project_id":8,
            "source_branch":"old-topic","target_branch":"main","state":"closed",
            "title":"Old review","author_id":8,"created_at":TIME,"updated_at":TIME,"notes":notes
        })],
    );
    let review = format!("/api/v4/projects/{}/merge_requests/15", project["id"]);
    for pass in 0..2 {
        assert_eq!(checked(&mut lab.accounts(&accounts, "")), mapping);
        checked(lab.group(&groups, "owner").arg("--users").arg(&users));
        checked(
            lab.relation("import-project-members", &roles)
                .arg("--users")
                .arg(&users),
        );
        checked(
            lab.relation("import-merge-requests", &reviews)
                .arg("--users")
                .arg(&users)
                .arg("--repos")
                .arg(root.join("repos")),
        );
        let mr = owner.get(&review);
        assert_eq!(mr["author"]["username"], "former");
        assert_eq!(mr["state"], "closed");
        let comments = owner.get(&format!("{review}/notes"));
        let comments = comments.as_array().unwrap();
        assert_eq!(comments.len(), 4);
        for (number, username) in [(7, "sam"), (9, "robot"), (10, "external"), (11, "other")] {
            let note = comments
                .iter()
                .find(|row| row["body"] == format!("author {number}"))
                .unwrap();
            assert_eq!(note["author"]["username"], username);
        }
        let expected = if pass == 0 { "external,other" } else { "other" };
        assert_eq!(lab.sql("SELECT string_agg(username,',' ORDER BY username) FROM group_members m JOIN namespaces n ON n.id=m.namespace_id WHERE n.full_path='team/nested'"),expected);
        assert_eq!(lab.sql("SELECT string_agg(username,',' ORDER BY username) FROM members WHERE username<>'owner'"),expected);
        assert_eq!(
            lab.sql("SELECT count(*) FROM accounts WHERE NOT blocked"),
            "3"
        );
        if pass == 0 {
            // A replay cannot reinstate a locally revoked membership.
            lab.sql("DELETE FROM group_members WHERE username='external'; DELETE FROM members WHERE username='external'");
        }
    }
}
