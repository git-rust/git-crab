use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use chrono::DateTime;
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn restores_file_diff_discussions_with_source_identity() {
    let root = tempfile::Builder::new()
        .prefix("forge-file-discussion-")
        .tempdir()
        .unwrap();
    let work = root.path().join("source");
    fs::create_dir(&work).unwrap();
    let git = |args: &[&str]| {
        let output = checked(
            Command::new("git")
                .current_dir(&work)
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .args([
                    "-c",
                    "user.name=Import Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                ])
                .args(args),
        );
        String::from_utf8(output).unwrap().trim().to_owned()
    };
    git(&["init", "-b", "main"]);
    fs::write(work.join("README.md"), "source\n").unwrap();
    git(&["add", "README.md"]);
    git(&["commit", "-m", "Source history"]);
    let base_sha = git(&["rev-parse", "HEAD"]);
    git(&["switch", "-c", "feature"]);
    fs::write(work.join("README.md"), "first draft\n").unwrap();
    git(&["commit", "-am", "First draft"]);
    let first_head = git(&["rev-parse", "HEAD"]);
    fs::write(work.join("README.md"), "change to review\n").unwrap();
    git(&["commit", "-am", "Review change"]);
    let head_sha = git(&["rev-parse", "HEAD"]);
    let bundle = root.path().join("project.bundle");
    git(&["bundle", "create", bundle.to_str().unwrap(), "--all"]);

    let db = Postgres::start(root.path());
    let account = |user: &str| {
        let token = String::from_utf8(checked(db.forge().args(["create-user", user]))).unwrap();
        let header = root.path().join(user);
        let basic = STANDARD.encode(format!("{user}:{}", token.trim()));
        fs::write(&header, format!("Authorization: Basic {basic}\n")).unwrap();
        format!("@{}", header.display())
    };
    let owner = account("owner");
    let reader = account("reader");
    let outsider = account("outsider");
    let (_app, base) = serve(db.forge(), root.path());
    let repos = root.path().join("repos");
    checked(
        db.forge()
            .args([
                "import-repository",
                "--owner",
                "owner",
                "--name",
                "archive",
                "--default-branch",
                "main",
                "--source",
            ])
            .arg(&bundle)
            .arg("--repos")
            .arg(&repos),
    );
    let project = "/api/v4/projects/owner%2Farchive";
    assert_eq!(
        request(
            &base,
            &format!("{project}/members"),
            &[
                "--header",
                &owner,
                "--json",
                r#"{"username":"reader","access_level":20}"#,
            ]
        )
        .0,
        201
    );

    let date = "2026-01-02T03:04:05Z";
    let created_ms = DateTime::parse_from_rfc3339(date)
        .unwrap()
        .timestamp_millis();
    let reply_date = "2026-01-02T03:04:06Z";
    let discussion_id = "a".repeat(40);
    let position = json!({
        "position_type": "file", "old_path": "README.md", "new_path": "README.md",
        "base_sha": base_sha, "start_sha": base_sha, "head_sha": head_sha
    });
    let review = json!({
        "iid": 4, "target_project_id": 8, "source_project_id": 8, "state": "opened",
        "title": "Review README", "author_id": 1,
        "source_branch": "feature", "target_branch": "main", "source_branch_sha": head_sha,
        "target_branch_sha": base_sha, "created_at": date, "updated_at": date
    });
    let mut original = position.clone();
    original["head_sha"] = json!(first_head);
    assert_ne!(original, position);
    let file_note = json!({
        "project_id": 8, "noteable_type": "MergeRequest", "type": "DiffNote", "system": false,
        "author_id": 2, "created_at": date, "updated_at": date,
        "discussion_id": discussion_id, "note": "Comment on the file", "position": position,
        "original_position": original
    });
    let reply = json!({
        "project_id": 8, "noteable_type": "MergeRequest", "type": "DiscussionNote", "system": false,
        "author_id": 1, "created_at": reply_date, "updated_at": reply_date,
        "discussion_id": discussion_id, "note": "Reply to the file discussion"
    });
    // Stock CE omits record and parent IDs. A read-only identity manifest for
    // the same CE snapshot supplies the parent, discussion, author and time.
    let identities = root.path().join("identity.ndjson");
    let records = [
        json!({"kind":"project", "project":8}),
        json!({"kind":"merge_requests", "project":8, "id":71, "iid":4, "created_ms":created_ms}),
        json!({"kind":"notes", "project":8, "id":51, "parent":71, "parent_type":"MergeRequest",
               "actor":2, "thread":discussion_id, "created_ms":created_ms, "restricted":false}),
        json!({"kind":"notes", "project":8, "id":52, "parent":71, "parent_type":"MergeRequest",
               "actor":1, "thread":discussion_id, "created_ms":created_ms + 1_000, "restricted":false}),
    ];
    fs::write(
        &identities,
        records
            .iter()
            .map(|record| format!("{record}\n"))
            .collect::<String>(),
    )
    .unwrap();
    let users = root.path().join("users.tsv");
    fs::write(&users, "1\towner\n2\treader\n").unwrap();
    let raw = root.path().join("merge_requests.ndjson");
    let prepare = |name: &str, notes: Value| {
        let mut row = review.clone();
        row["notes"] = notes;
        fs::write(&raw, format!("{row}\n")).unwrap();
        let output = root.path().join(name);
        checked(
            db.forge()
                .env_remove("DATABASE_URL")
                .args([
                    "prepare-export-relation",
                    "--source-project",
                    "8",
                    "--identities",
                ])
                .arg(&identities)
                .arg("--source")
                .arg(&raw)
                .arg("--output")
                .arg(&output),
        );
        output
    };
    let import = |source: &Path| {
        let mut command = db.forge();
        command
            .args([
                "import-merge-requests",
                "--owner",
                "owner",
                "--name",
                "archive",
                "--source-project",
                "8",
            ])
            .arg("--source")
            .arg(source)
            .arg("--users")
            .arg(&users)
            .arg("--repos")
            .arg(&repos);
        command
    };
    let discussions = format!("{project}/merge_requests/4/discussions");
    let discussion = format!("{discussions}/{discussion_id}");
    let get_notes = |user: &str| {
        let (status, body) = request(&base, &discussion, &["--header", user]);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()["notes"]
            .as_array()
            .unwrap()
            .clone()
    };

    // Before file anchors were supported, the same snapshot imported only its reply.
    let previous = prepare("previous.ndjson", json!([reply]));
    checked(&mut import(&previous));
    let old = get_notes(&reader);
    assert_eq!(old.len(), 1);
    assert_eq!(old[0]["type"], "DiscussionNote");
    let full = prepare("full.ndjson", json!([file_note, reply]));
    let prepared: Value = serde_json::from_slice(&fs::read(&full).unwrap()).unwrap();
    assert_eq!(prepared["id"], 71);
    assert_eq!(prepared["notes"][0]["id"], 51);
    assert_eq!(prepared["notes"][1]["id"], 52);
    checked(&mut import(&full));
    assert!(String::from_utf8_lossy(&checked(&mut import(&full))).contains("0 comments imported"));

    let notes = get_notes(&reader);
    assert_eq!(notes.len(), 2);
    let file = &notes[0];
    assert_eq!(file["type"], "DiffNote");
    assert_eq!(file["position"], position);
    assert_eq!(file["body"], "Comment on the file");
    assert_eq!(file["author"]["username"], "reader");
    assert_eq!(file["created_at"], date);
    assert_eq!(file["updated_at"], date);
    assert_eq!(notes[1], old[0]);
    assert_eq!(request(&base, &discussion, &["--header", &outsider]).0, 404);

    let mut invalid_note = file_note.clone();
    invalid_note["position"]["old_path"] = json!("");
    let invalid = prepare("invalid.ndjson", json!([invalid_note, reply]));
    let failed = import(&invalid).output().unwrap();
    assert!(
        !failed.status.success()
            && String::from_utf8_lossy(&failed.stderr).contains("invalid file path")
    );

    let mut mixed_note = file_note.clone();
    mixed_note["position"]["position_type"] = json!("text");
    mixed_note["position"]["new_line"] = json!(1);
    let mixed = prepare("mixed.ndjson", json!([mixed_note, reply]));
    let failed = import(&mixed).output().unwrap();
    assert!(
        !failed.status.success()
            && String::from_utf8_lossy(&failed.stderr)
                .contains("original and current diff position types differ")
    );

    let mut changed_note = file_note;
    changed_note["position"]["old_path"] = json!("different-file.md");
    let changed = prepare("changed.ndjson", json!([changed_note, reply]));
    let failed = import(&changed).output().unwrap();
    assert!(
        !failed.status.success()
            && String::from_utf8_lossy(&failed.stderr).contains("changed since import")
    );
    assert_eq!(get_notes(&reader), notes);

    let check_original = |note: &Value| {
        let persisted = checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            "SELECT jsonb_object_agg(id,original_position) FROM review_comments",
        ]));
        let positions: Value = serde_json::from_slice(&persisted).unwrap();
        assert_eq!(positions[note["id"].to_string()], original);
    };
    check_original(file);

    let mut live_position = position.clone();
    live_position["new_line"] = json!(1);
    let post_input = json!({"body":"New file note", "position":live_position}).to_string();
    let (status, body) = request(
        &base,
        &discussions,
        &["--header", &owner, "--json", &post_input],
    );
    assert_eq!(status, 201, "{body}");
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["notes"][0]["position"],
        position
    );

    // The older file note was imported second and has the larger local ID.
    // Replies follow the chronological first note, leaving earlier replies intact.
    let (status, body) = request(
        &base,
        &format!("{discussion}/notes"),
        &["--header", &owner, "--json", r#"{"body":"Local reply"}"#],
    );
    assert_eq!(status, 201);
    let local: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(local["type"], "DiffNote");
    assert_eq!(local["position"], position);
    checked(&mut import(&full));
    let saved = get_notes(&reader);
    assert_eq!(saved.len(), 3);
    assert!(saved.contains(file));
    assert!(saved.contains(&old[0]));
    assert!(saved.contains(&local));
    check_original(&local);

    // Removing the anchor leaves a plain imported reply first. A subsequent
    // reply follows that note, even though the local DiffNote still exists.
    let remove = |note: &Value| {
        request(
            &base,
            &format!("{discussion}/notes/{}", note["id"]),
            &["--header", &reader, "--request", "DELETE"],
        )
        .0
    };
    assert_eq!(remove(&local), 403);
    assert_eq!(get_notes(&reader), saved);
    assert_eq!(remove(file), 204);
    checked(&mut import(&full));
    assert_eq!(get_notes(&reader), vec![old[0].clone(), local.clone()]);
    check_original(&local);

    let (status, body) = request(
        &base,
        &format!("{discussion}/notes"),
        &["--header", &owner, "--json", r#"{"body":"After deletion"}"#],
    );
    assert_eq!(status, 201);
    let next: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(next["type"], "DiscussionNote");
    assert!(next.get("position").is_none());
    assert_eq!(get_notes(&reader), vec![old[0].clone(), local, next]);
}
