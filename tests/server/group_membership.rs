use super::{Api, GitAccount, Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn group_member_user_ids_filter_before_pagination() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let owner_id = api.get("/api/v4/user")["id"].as_i64().unwrap();
    let reader_id = peer.get("/api/v4/user")["id"].as_i64().unwrap();
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let roster = format!("/api/v4/projects/{}/members", project["id"]);
    peer.expect("GET", &format!("{roster}?user_ids={reader_id}"), None, 404);
    api.post(&roster, json!({"user_id":reader_id,"access_level":20}));
    let direct = format!("/api/v4/groups/{}/members", group["id"]);
    let all = format!("{direct}/all");
    peer.expect("GET", &format!("{all}?user_ids={owner_id}"), None, 403);
    let file = root.path().join("headers");
    let check = |path: &str, query: &str, page: u32, total: &str, expected: &[i64]| {
        let (status, headers, body) = super::request_with_headers(
            &base,
            &format!("{path}?per_page=1&page={page}{query}"),
            &["--header", &owner.private],
            &file,
        );
        assert_eq!(status, 200);
        assert_eq!(super::header_value(&headers, "X-Total"), Some(total));
        let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
        let ids: Vec<_> = rows.iter().map(|row| row["id"].as_i64().unwrap()).collect();
        assert_eq!(ids, expected);
        if total == "2" && page == 1 {
            let links = super::header_value(&headers, "Link").unwrap();
            assert!(links.contains("rel=\"next\""));
            assert!(links.contains("user_ids%5B%5D="));
        } else {
            assert_eq!(super::header_value(&headers, "X-Next-Page"), Some(""));
        }
    };
    for path in [&direct, &all] {
        check(path, "", 1, "1", &[owner_id]);
        check(path, &format!("&user_ids%5B%5D={reader_id}"), 1, "0", &[]);
        check(
            path,
            &format!("&user_ids={reader_id},{reader_id}"),
            1,
            "0",
            &[],
        );
    }
    let child = api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":group["id"],"visibility":"private"}),
    );
    let inherited = format!("/api/v4/groups/{}/members/all", child["id"]);
    api.post(&direct, json!({"user_id":reader_id,"access_level":20}));
    for path in [&direct, &all, &inherited] {
        check(
            path,
            &format!("&user_ids={reader_id},0"),
            1,
            "1",
            &[reader_id],
        );
        check(
            path,
            &format!("&user_ids={reader_id}&query=owner"),
            1,
            "0",
            &[],
        );
        let both = format!(
            "&user_ids%5B%5D={reader_id}&user_ids%5B%5D={owner_id}&user_ids%5B%5D={reader_id}"
        );
        check(path, &both, 1, "2", &[owner_id]);
        check(path, &both, 2, "2", &[reader_id]);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn group_members_show_two_factor_status_to_owners_and_admins() -> anyhow::Result<()> {
    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let accounts = ["owner", "developer", "maintainer"]
        .map(|name| GitAccount::create(&db, root.path(), &base, name));
    let [owner, developer, maintainer] = accounts.each_ref().map(|user| Api::new(&base, user));
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    let [owner_id, developer_id, maintainer_id] =
        [owner, developer, maintainer].map(|actor| actor.get("/api/v4/user")["id"].clone());
    for (id, level) in [(&developer_id, 30), (&maintainer_id, 40)] {
        let grant = owner.post(&members, json!({"user_id":id,"access_level":level}));
        assert_eq!(grant.get("two_factor_enabled"), Some(&json!(false)));
    }
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XAtqw",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]));
    };
    sql("INSERT INTO account_totp(id,secret,last_counter)
         SELECT api_id,decode(repeat('00',48),'hex'),CASE WHEN username='developer' THEN 0 END
         FROM accounts WHERE username IN ('developer','maintainer')");
    let check = |viewer: Api<'_>, visible: bool| -> anyhow::Result<()> {
        for path in [&members, &format!("{members}/all")] {
            let rows: Vec<Value> = serde_json::from_value(viewer.get(path))?;
            assert_eq!(rows.len(), 3);
            for (id, enabled) in [
                (&owner_id, false),
                (&developer_id, true),
                (&maintainer_id, false),
            ] {
                let member = rows
                    .iter()
                    .find(|row| row.get("id") == Some(id))
                    .ok_or_else(|| anyhow::anyhow!("missing group member"))?;
                assert_eq!(
                    member.get("two_factor_enabled"),
                    visible.then_some(json!(enabled)).as_ref()
                );
            }
            let detail = viewer.get(&format!("{path}/{developer_id}"));
            assert_eq!(detail["id"], developer_id);
            assert_eq!(
                detail.get("two_factor_enabled"),
                visible.then_some(json!(true)).as_ref()
            );
        }
        Ok(())
    };
    check(owner, true)?;
    check(developer, false)?;
    check(maintainer, false)?;
    sql("UPDATE accounts SET instance_admin=true WHERE username='maintainer'");
    check(maintainer, true)?;

    let promoted = owner.put(
        &format!("{members}/{developer_id}"),
        json!({"access_level":50}),
    );
    assert_eq!(promoted["two_factor_enabled"], true);
    let demoted = owner.put(&format!("{members}/{owner_id}"), json!({"access_level":40}));
    assert_eq!(demoted["access_level"], 40);
    assert!(demoted.get("two_factor_enabled").is_none());
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn group_members_expose_only_the_selected_public_email() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    assert_eq!(api.get(&members)[0].get("public_email"), Some(&Value::Null));
    peer.expect("GET", &members, None, 404);
    let id = peer.get("/api/v4/user")["id"].clone();
    let direct = format!("{members}/{id}");
    let child = api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":group["id"],"visibility":"private"}),
    );
    let inherited = format!("/api/v4/groups/{}/members/all", child["id"]);
    let set = |stmt: &str| {
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            stmt,
        ]));
    };
    set("UPDATE accounts SET primary_email='reader@example.invalid' WHERE username='reader'");
    let grant = api.post(&members, json!({"user_id":id,"access_level":20}));
    assert_eq!(grant.get("public_email"), Some(&Value::Null));
    assert!(grant.get("email").is_none());
    assert!(grant["created_at"].is_string());
    let verify = |expected: Value| {
        let profile = api.get(&format!("/api/v4/users/{id}"));
        assert_eq!(profile.get("public_email"), Some(&expected));
        for path in [&members, &format!("{members}/all"), &inherited] {
            let row = api.get(&format!("{path}/{id}"));
            assert_eq!(row["id"], id);
            assert_eq!(row["created_at"], grant["created_at"]);
            assert_eq!(row.get("public_email"), Some(&expected));
            for field in ["email", "primary_email", "commit_email"] {
                assert!(row.get(field).is_none());
            }
            let list = api.get(&format!("{path}?query=rEaDeR&per_page=1"));
            assert_eq!(list, json!([row]));
        }
    };
    let search = |email: &str, found: bool| {
        for path in [&members, &inherited] {
            let list = api.get(&format!("{path}?query={email}"));
            if found {
                assert_eq!(list.as_array().unwrap().len(), 1);
                assert_eq!(list[0]["id"], id);
            } else {
                assert_eq!(list, json!([]));
            }
        }
    };
    verify(Value::Null);
    search("reader@example.invalid", false);
    set("UPDATE accounts SET public_email=primary_email WHERE username='reader'");
    let updated = api.put(&direct, json!({"access_level":30}));
    assert_eq!(updated["public_email"], "reader@example.invalid");
    verify(json!("reader@example.invalid"));
    search("READER@example.invalid", true);
    search("reader@example", false);
    set("UPDATE accounts SET primary_email_verified_at=NULL WHERE username='reader'");
    verify(Value::Null);
    search("reader@example.invalid", false);
    set("INSERT INTO account_secondary_emails(username,email)
         VALUES ('reader','alias@example.invalid');
         UPDATE accounts SET public_email='alias@example.invalid' WHERE username='reader'");
    verify(Value::Null);
    search("alias@example.invalid", false);
    set("UPDATE account_secondary_emails SET confirmed_at=now() WHERE username='reader'");
    verify(json!("alias@example.invalid"));
    search("alias@example.invalid", true);
    search("reader@example.invalid", false);
    set("UPDATE accounts SET resource_bot=true WHERE username='reader'");
    assert_eq!(api.get(&direct).get("public_email"), Some(&Value::Null));
    search("alias@example.invalid", false);
    set("UPDATE accounts SET resource_bot=false,public_email='' WHERE username='reader'");
    verify(json!(""));
    search("alias@example.invalid", false);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn private_group_members_include_the_user_profile_url() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let outsider = GitAccount::create(&db, root.path(), &base, "outsider");
    let api = Api::new(&base, &owner);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let path = format!("/api/v4/groups/{}/members", group["id"]);
    let outside = Api::new(&base, &outsider);
    outside.expect("GET", &path, None, 404);
    let members = api.get(&path);
    assert_eq!(members.as_array().unwrap().len(), 1);
    assert_eq!(members[0]["username"], "owner");
    assert_eq!(members[0]["id"], api.get("/api/v4/user")["id"]);
    assert_eq!(members[0].get("locked"), Some(&json!(false)));
    let owner_avatar = format!("/api/v4/users/{}/avatar", members[0]["id"]);
    assert_eq!(members[0]["avatar_url"], format!("{base}{owner_avatar}"));
    let image = request(&base, &owner_avatar, &["--header", &owner.private]);
    assert_eq!(image.0, 200);
    assert!(image.1.starts_with("<svg"));
    checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        r#"UPDATE accounts SET profile_details='{"private_profile":true}' WHERE username='owner'"#,
    ]));
    assert_eq!(api.get("/api/v4/user")["private_profile"], true);
    assert_eq!(api.get(&path), members);
    assert_eq!(request(&base, &owner_avatar, &[]), image);
    outside.expect("GET", &path, None, 404);
    let child = api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":group["id"],"visibility":"private"}),
    );
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let other = Api::new(&base, &reader);
    let id = other.get("/api/v4/user")["id"].clone();
    let direct = format!("{path}/{id}");
    let grant = api.post(&path, json!({"user_id":id,"access_level":20}));
    let visible = other.get(&format!("{path}?query=owner"));
    assert_eq!(visible[0]["avatar_url"], members[0]["avatar_url"]);
    assert!(visible[0].get("private_profile").is_none());
    assert_eq!(grant["web_url"], format!("{base}/reader"));
    assert_eq!(
        grant["avatar_url"],
        format!("{base}/api/v4/users/{id}/avatar")
    );
    outside.expect("GET", &direct, None, 404);
    other.expect("PUT", &direct, Some(json!({"access_level":40})), 403);
    assert_eq!(api.get(&direct), grant);
    let nested = format!("/api/v4/groups/{}/members", child["id"]);
    api.expect("GET", &format!("{nested}/{id}"), None, 404);
    for route in [format!("{nested}/all"), format!("{nested}/all/{id}")] {
        outside.expect("GET", &route, None, 404);
    }
    for scope in [&path, &nested] {
        let list = api.get(&format!("{scope}/all?query=reader"));
        assert_eq!(list.as_array().unwrap().len(), 1);
        assert_eq!(list[0]["id"], id);
        let detail = api.get(&format!("{scope}/all/{id}"));
        assert_eq!(list[0]["web_url"], format!("{base}/reader"));
        assert_eq!(detail["web_url"], list[0]["web_url"]);
        assert_eq!(list[0]["avatar_url"], grant["avatar_url"]);
        assert_eq!(detail["avatar_url"], grant["avatar_url"]);
    }
    let updated = api.put(&direct, json!({"access_level":30}));
    assert_eq!(updated["access_level"], 30);
    assert_eq!(updated["web_url"], grant["web_url"]);
    assert_eq!(updated["avatar_url"], grant["avatar_url"]);
    assert_eq!(api.get(&direct), updated);
    assert_eq!(members[0]["web_url"], format!("{base}/owner"));
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn direct_group_members_show_the_original_grant_date() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let other = Api::new(&base, &reader);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    other.expect("GET", &members, None, 404);
    let id = other.get("/api/v4/user")["id"].clone();
    let path = format!("{members}/{id}");
    let grant = api.post(&members, json!({"user_id":id,"access_level":20}));
    assert!(grant["created_at"].is_string());
    assert_eq!(api.get(&path)["created_at"], grant["created_at"]);

    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE group_members SET created_at='2022-01-02T05:04:05.123456+02:00' WHERE username='reader'",
    ]));
    let expected = "2022-01-02T03:04:05.123Z";
    let listed = api.get(&format!("{members}?query=reader&per_page=1"));
    assert_eq!(listed[0]["id"], id);
    assert_eq!(listed[0]["created_at"], expected);
    other.expect("PUT", &path, Some(json!({"access_level":40})), 403);
    let saved = api.get(&path);
    assert_eq!(saved["access_level"], 20);
    assert_eq!(saved["created_at"], expected);
    let updated = api.put(&path, json!({"access_level":30,"expires_at":"2099-01-01"}));
    assert_eq!(updated["created_at"], expected);
    assert_eq!(updated["expires_at"], "2099-01-01");
    assert_eq!(api.get(&path), updated);
    let effective = api.get(&format!("{members}/all/{id}"));
    for field in ["id", "access_level", "created_at", "expires_at"] {
        assert_eq!(effective[field], updated[field]);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_member_user_ids_filter_before_pagination() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let owner_id = api.get("/api/v4/user")["id"].as_i64().unwrap();
    let reader_id = peer.get("/api/v4/user")["id"].as_i64().unwrap();
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let roster = format!("/api/v4/projects/{}/members", project["id"]);
    peer.expect("GET", &format!("{roster}?user_ids={reader_id}"), None, 404);
    api.post(&roster, json!({"user_id":reader_id,"access_level":20}));
    let all = format!("{roster}/all");
    let file = root.path().join("headers");
    let check = |path: &str, query: &str, page: u32, total: &str, expected: &[i64]| {
        let (status, headers, body) = super::request_with_headers(
            &base,
            &format!("{path}?per_page=1&page={page}{query}"),
            &["--header", &reader.private],
            &file,
        );
        assert_eq!(status, 200);
        assert_eq!(super::header_value(&headers, "X-Total"), Some(total));
        let rows: Vec<Value> = serde_json::from_str(&body).unwrap();
        let ids: Vec<_> = rows.iter().map(|row| row["id"].as_i64().unwrap()).collect();
        assert_eq!(ids, expected);
        if total == "2" && page == 1 {
            let links = super::header_value(&headers, "Link").unwrap();
            assert!(links.contains("rel=\"next\""));
            assert!(links.contains("user_ids%5B%5D="));
        } else {
            assert_eq!(super::header_value(&headers, "X-Next-Page"), Some(""));
        }
    };
    check(&roster, "", 1, "1", &[reader_id]);
    for filter in [
        format!("&user_ids%5B%5D={owner_id}"),
        format!("&user_ids={owner_id},{owner_id}"),
    ] {
        check(&roster, &filter, 1, "0", &[]);
        check(&all, &filter, 1, "1", &[owner_id]);
    }
    for path in [&roster, &all] {
        check(
            path,
            &format!("&user_ids%5B%5D={reader_id}"),
            1,
            "1",
            &[reader_id],
        );
        check(
            path,
            &format!("&user_ids={reader_id},{reader_id}"),
            1,
            "1",
            &[reader_id],
        );
        check(
            path,
            &format!("&user_ids={owner_id}&query=reader"),
            1,
            "0",
            &[],
        );
        check(path, "&user_ids=abc", 1, "0", &[]);
    }
    let both =
        format!("&user_ids%5B%5D={reader_id}&user_ids%5B%5D={owner_id}&user_ids%5B%5D={reader_id}");
    check(&all, &both, 1, "2", &[owner_id]);
    check(&all, &both, 2, "2", &[reader_id]);
    check(
        &all,
        &format!("&user_ids={reader_id}tail"),
        1,
        "1",
        &[reader_id],
    );
    check(
        &all,
        &format!("&user_ids={owner_id}&user_ids={reader_id}"),
        1,
        "1",
        &[reader_id],
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_member_dates_follow_direct_and_inherited_grants() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let other = Api::new(&base, &reader);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let members = format!("/api/v4/projects/{}/members", project["id"]);
    let id = other.get("/api/v4/user")["id"].clone();
    let direct = format!("{members}/{id}");
    let inherited = format!("{members}/all/{id}");
    other.expect("GET", &format!("{members}/all"), None, 404);
    let grant = api.post(&members, json!({"user_id":id,"access_level":20}));
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]))
    };
    let stored = String::from_utf8(sql(
        r#"SELECT to_char(created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')
           FROM members WHERE username='reader'"#,
    ))
    .unwrap();
    assert_eq!(grant["created_at"], stored.trim());
    assert_eq!(api.get(&members)[0]["created_at"], grant["created_at"]);
    assert_eq!(api.get(&direct)["created_at"], grant["created_at"]);
    let changed = api.put(&direct, json!({"access_level":30}));
    assert_eq!(changed["created_at"], grant["created_at"]);

    api.post(
        &format!("/api/v4/groups/{}/members", group["id"]),
        json!({"user_id":id,"access_level":40}),
    );
    sql(
        "UPDATE group_members SET created_at='2022-01-02T03:04:05.123Z' WHERE username='owner';
         UPDATE group_members SET created_at='2023-02-03T04:05:06.456Z' WHERE username='reader'",
    );
    let owner = api.get(&format!("{members}/all?query=owner"));
    assert_eq!(owner[0]["access_level"], 50);
    assert_eq!(owner[0]["created_at"], "2022-01-02T03:04:05.123Z");
    // Effective access can be higher than the direct membership's role.
    let combined = api.get(&inherited);
    assert_eq!(combined["access_level"], 40);
    assert_eq!(combined["created_at"], grant["created_at"]);

    sql("UPDATE members SET expires_at=CURRENT_DATE-1 WHERE username='reader'");
    api.expect("GET", &direct, None, 404);
    assert_eq!(
        api.get(&inherited)["created_at"],
        "2023-02-03T04:05:06.456Z"
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn project_members_retain_the_granting_user_after_a_role_change() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let lead = GitAccount::create(&db, root.path(), &base, "lead");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let maintainer = Api::new(&base, &lead);
    let peer = Api::new(&base, &reader);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let path = format!("/api/v4/projects/{}/members", project["id"]);
    let owner_id = api.get("/api/v4/user")["id"].clone();
    let lead_id = maintainer.get("/api/v4/user")["id"].clone();
    let id = peer.get("/api/v4/user")["id"].clone();
    let member = format!("{path}/{id}");
    let effective = format!("{path}/all/{id}");
    let all = format!("{path}/all?query=reader");
    let first = api.post(&path, json!({"user_id":lead_id,"access_level":40}));
    peer.expect("GET", &all, None, 404);
    let today = chrono::Utc::now().date_naive().to_string();
    let dated = api.post(
        &path,
        json!({"user_id":id,"access_level":20,"expires_at":today}),
    );
    assert_eq!(dated["expires_at"], today);
    assert_eq!(dated["created_by"]["id"], owner_id);
    api.expect("GET", &member, None, 404);
    api.expect("GET", &effective, None, 404);
    peer.expect("GET", &all, None, 404);
    let grant = maintainer.post(&path, json!({"user_id":id,"access_level":20}));
    let listed = api.get(&all);
    assert_eq!(listed.as_array().unwrap().len(), 1);
    let edited = api.put(&member, json!({"access_level":30}));
    let detail = peer.get(&effective);
    assert_eq!(detail["access_level"], 30);
    assert_eq!(first["created_by"]["id"], owner_id);
    for row in [&grant, &listed[0], &edited, &detail, &api.get(&member)] {
        assert_eq!(row["id"], id);
        assert_eq!(row["created_by"]["id"], lead_id);
        assert_eq!(row["created_by"]["username"], "lead");
        assert_eq!(row["created_by"]["web_url"], format!("{base}/lead"));
        assert!(row["created_by"].get("email").is_none());
    }
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]));
    };
    sql(
        "UPDATE accounts SET primary_email='lead@example.test',public_email='lead@example.test',
         login_locked_until=statement_timestamp()+INTERVAL '1 hour' WHERE username='lead'",
    );
    let creator = &peer.get(&effective)["created_by"];
    assert_eq!(creator["public_email"], "lead@example.test");
    assert_eq!(creator["locked"], true);
    sql("UPDATE accounts SET blocked=true,login_locked_until=NULL WHERE username='lead'");
    assert!(api.get(&effective).get("created_by").is_none());
    sql("UPDATE accounts SET blocked=false WHERE username='lead'");
    assert_eq!(api.get(&member)["created_by"]["id"], lead_id);

    sql("UPDATE members SET expires_at=CURRENT_DATE-1 WHERE username='reader'");
    peer.expect("GET", &effective, None, 404);
    let new = api.post(&path, json!({"user_id":id,"access_level":20}));
    assert_eq!(new["created_by"]["id"], owner_id);
    assert_eq!(api.get(&effective)["created_by"]["id"], owner_id);

    api.expect("DELETE", &member, None, 204);
    peer.expect("GET", &effective, None, 404);
    let start = std::sync::Barrier::new(2);
    let compete = |actor: Api<'_>| {
        start.wait();
        actor
            .send("POST", &path, Some(json!({"user_id":id,"access_level":20})))
            .0
    };
    let (a, b) = std::thread::scope(|s| {
        let a = s.spawn(|| compete(api));
        let b = compete(maintainer);
        (a.join().unwrap(), b)
    });
    let winner = match (a, b) {
        (201, 409) => &owner_id,
        (409, 201) => &lead_id,
        status => panic!("unexpected grant statuses {status:?}"),
    };
    assert_eq!(&api.get(&effective)["created_by"]["id"], winner);

    // In CE a higher group role overrides only the effective access level.
    api.expect("DELETE", &member, None, 204);
    let direct = maintainer.post(&path, json!({"user_id":id,"access_level":20}));
    api.post(
        &format!("/api/v4/groups/{}/members", group["id"]),
        json!({"user_id":id,"access_level":40}),
    );
    assert_eq!(api.get(&member)["access_level"], 20);
    for row in [&api.get(&effective), &api.get(&all)[0]] {
        assert_eq!(row["access_level"], 40);
        assert_eq!(row["created_by"]["id"], lead_id);
        assert_eq!(row["created_at"], direct["created_at"]);
    }
    sql("UPDATE members SET expires_at=CURRENT_DATE-1 WHERE username='reader'");
    api.expect("GET", &member, None, 404);
    let inherited = api.get(&effective);
    assert_eq!(inherited["access_level"], 40);
    assert!(inherited.get("created_by").is_none());
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_member_creator_follows_grants_not_readers_or_editors() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let accounts =
        ["owner", "editor", "reader"].map(|name| GitAccount::create(&db, root.path(), &base, name));
    let [owner, editor, reader] = accounts.each_ref().map(|user| Api::new(&base, user));
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]));
    };
    sql("UPDATE accounts SET display_name='Original Grantor',
         primary_email='hidden@example.test' WHERE username='owner'");
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private"}),
    );
    let members = format!("/api/v4/projects/{}/members", project["id"]);
    let id = reader.get("/api/v4/user")["id"].clone();
    let direct = format!("{members}/{id}");
    let effective = format!("{members}/all/{id}");
    let grant = json!({"user_id":id,"access_level":20});
    reader.expect("GET", &direct, None, 404);
    let added = owner.post(&members, grant.clone());
    let creator = &added["created_by"];
    assert_eq!(creator["id"], owner.get("/api/v4/user")["id"]);
    assert_eq!(creator["name"], "Original Grantor");
    assert_eq!(creator["username"], "owner");
    assert_eq!(creator["web_url"], format!("{base}/owner"));
    assert!(creator.get("email").is_none());
    assert!(creator.get("is_admin").is_none());
    assert!(creator["public_email"].is_null());
    for path in [&members, &format!("{members}/all")] {
        assert_eq!(reader.get(&format!("{path}?query=reader")), json!([added]));
    }
    assert_eq!(reader.get(&effective), added);
    let edit = json!({"access_level":30});
    reader.expect("PUT", &direct, Some(edit.clone()), 403);
    owner.post(&members, json!({"username":"editor","access_level":40}));
    editor.expect("POST", &members, Some(grant.clone()), 409);
    assert_eq!(editor.get(&direct), added);
    for _ in 0..2 {
        let changed = editor.put(&direct, edit.clone());
        assert_eq!(&changed["created_by"], creator);
        assert_eq!(changed["created_at"], added["created_at"]);
    }
    let old_api = "/api/projects/private-group/sample/members/reader";
    let level = json!({"role":"reader"});
    editor.expect("PUT", old_api, Some(level.clone()), 204);
    assert_eq!(&reader.get(&effective)["created_by"], creator);

    editor.expect("DELETE", &direct, None, 204);
    reader.expect("GET", &effective, None, 404);
    let readded = editor.post(&members, grant);
    assert_eq!(
        readded["created_by"]["id"],
        editor.get("/api/v4/user")["id"]
    );
    sql(
        "UPDATE members SET expires_at='2000-01-01',created_at='1999-01-01T00:00:00Z'
         WHERE username='reader'",
    );
    owner.expect("GET", &direct, None, 404);
    owner.expect("PUT", old_api, Some(level), 204);
    let renewed = reader.get(&direct);
    assert_eq!(&renewed["created_by"], creator);
    assert_ne!(renewed["created_at"], "1999-01-01T00:00:00.000Z");

    // A row from a pre-attribution installation has no known grantor.
    owner.expect("DELETE", &direct, None, 204);
    sql("INSERT INTO members(project_id,username,role)
         SELECT id,'reader','reader' FROM public.forge_projects WHERE name='sample'");
    assert!(editor.put(&direct, edit).get("created_by").is_none());
    assert!(reader.get(&effective).get("created_by").is_none());
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_member_creator_masks_private_group_bot_name() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let accounts =
        ["owner", "reader"].map(|name| GitAccount::create(&db, root.path(), &base, name));
    let [owner, reader] = accounts.each_ref().map(|user| Api::new(&base, user));
    let group = owner.post(
        "/api/v4/groups",
        json!({"name":"Private group","path":"private-group","visibility":"private"}),
    );
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"sample","namespace_id":group["id"],"visibility":"private",
            "default_branch":"main","initialize_with_readme":true}),
    );
    let issued = owner.post(
        &format!("/api/v4/groups/{}/access_tokens", group["id"]),
        json!({"name":"Group manager","scopes":["api"],"access_level":40,
            "expires_at":chrono::Utc::now().date_naive() + chrono::Days::new(7)}),
    );
    let manager = GitAccount::with_token(
        root.path(),
        &base,
        "manager",
        issued["token"].as_str().unwrap(),
    );
    let manager = Api::new(&base, &manager);
    let members = format!("/api/v4/projects/{}/members", project["id"]);
    let id = reader.get("/api/v4/user")["id"].clone();
    let body = json!({"user_id":id,"access_level":20});
    let created = manager.post(&members, body.clone());
    assert_eq!(created["created_by"]["id"], issued["user_id"]);
    assert_eq!(created["created_by"]["name"], "Group manager");
    let path = format!("{members}/all/{id}");
    let from_project = reader.get(&path);
    assert_eq!(from_project["created_by"]["id"], issued["user_id"]);
    assert_eq!(from_project["created_by"]["name"], "****");

    // A project grant and a merge by the same group bot follow the same visibility rule.
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let commit = owner.post(
        &format!("{scope}/repository/commits"),
        json!({
            "branch":"topic","start_branch":"main","commit_message":"Add guide",
            "actions":[{"action":"create","file_path":"guide","content":"topic"}]
        }),
    );
    let list = format!("{scope}/merge_requests");
    let request = owner.post(
        &list,
        json!({"title":"Add guide","source_branch":"topic","target_branch":"main"}),
    );
    let detail = format!("{list}/{}", request["iid"]);
    let merged = manager.put(&format!("{detail}/merge"), json!({"sha":commit["id"]}));
    assert_eq!(merged["merge_user"], created["created_by"]);
    let check_actor = |membership: &serde_json::Value| {
        let row = reader.get(&detail);
        assert_eq!(row["merge_user"], membership["created_by"]);
        assert_eq!(row["merged_by"], row["merge_user"]);
    };
    check_actor(&from_project);
    owner.post(&format!("/api/v4/groups/{}/members", group["id"]), body);
    let from_group = reader.get(&path);
    assert_eq!(from_group["created_by"]["name"], "Group manager");
    check_actor(&from_group);
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn project_members_upgrade_without_inventing_a_grantor() {
    use sqlx::{Connection, PgConnection};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version < 403);
    older.run(&mut conn).await.unwrap();
    sqlx::raw_sql(
        "INSERT INTO accounts(username,token_digest,projects_limit,can_create_group)
            SELECT name,sha256(name::bytea),10,true
            FROM (VALUES ('owner'), ('reader'), ('issuer')) AS u(name);
         INSERT INTO public.forge_projects(id,name,owner,ready) VALUES(gen_random_uuid(),'fixture','owner',true);
         INSERT INTO members(project_id,username,role,created_at)
            SELECT id,'reader','reader','2024-01-02T03:04:05Z' FROM public.forge_projects;",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    let preview = db
        .forge()
        .args([
            "import-repository",
            "--owner",
            "owner",
            "--name",
            "fixture",
            "--source",
        ])
        .arg(root.path().join("nonexistent"))
        .arg("--dry-run")
        .output()
        .unwrap();
    assert!(!preview.status.success());
    assert!(String::from_utf8_lossy(&preview.stderr).contains("target schema is missing"));
    let pending: bool =
        sqlx::query_scalar("SELECT NOT EXISTS(SELECT FROM _sqlx_migrations WHERE version=403)")
            .fetch_one(&mut conn)
            .await
            .unwrap();
    assert!(pending);
    checked(db.forge().args(["create-user", "fresh"]));
    let intact = "SELECT created_by_id IS NULL AND created_at='2024-01-02T03:04:05Z'
        AND role='reader' AND expires_at IS NULL FROM members WHERE username='reader'";
    assert!(
        sqlx::query_scalar::<_, bool>(intact)
            .fetch_one(&mut conn)
            .await
            .unwrap()
    );
    sqlx::raw_sql(
        "UPDATE members SET created_by_id=(SELECT api_id FROM accounts WHERE username='issuer');
         DELETE FROM namespaces WHERE personal_owner='issuer';
         UPDATE accounts SET username='changed' WHERE username='issuer';",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    let issuer: String = sqlx::query_scalar(
        "SELECT a.username FROM members m JOIN accounts a ON a.api_id=m.created_by_id",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!(issuer, "changed");
    sqlx::raw_sql(
        "DELETE FROM accounts WHERE username='changed';
         INSERT INTO accounts(username,token_digest) VALUES('issuer',sha256('issuer'::bytea));",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    assert!(
        sqlx::query_scalar::<_, bool>(intact)
            .fetch_one(&mut conn)
            .await
            .unwrap()
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn deleting_group_membership_cascades_unless_subresources_are_skipped() {
    let root = tempfile::Builder::new()
        .prefix("forge-membership-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let authorization = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = authorization("owner");
    let member = authorization("member");
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        postgres.dsn.as_str(),
        "-c",
        "UPDATE accounts SET display_name='Fixture Cedar Example' WHERE username='member'",
    ]));
    let (_app, base) = serve(postgres.forge(), root.path());
    let get =
        |path: &str, auth: &str| request(&base, &format!("/api/v4{path}"), &["--header", auth]);
    let create = |path: &str, input: Value| {
        let (status, body) = request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", &owner, "--json", &input.to_string()],
        );
        assert_eq!(status, 201, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let remove = |path: &str, auth: &str| {
        request(
            &base,
            &format!("/api/v4{path}"),
            &["--header", auth, "--request", "DELETE"],
        )
    };
    let change = |path: &str, method: &str, body: Value| {
        request(
            &base,
            &format!("/api/v4{path}"),
            &[
                "--header",
                &owner,
                "--request",
                method,
                "--json",
                &body.to_string(),
            ],
        )
        .0
    };
    let role = |path: &str| {
        let (status, body) = get(path, &owner);
        assert_eq!(status, 200, "{path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()["access_level"]
            .as_i64()
            .unwrap()
    };
    let owner_id = serde_json::from_str::<Value>(&get("/user", &owner).1).unwrap()["id"]
        .as_i64()
        .unwrap();
    let member_id = serde_json::from_str::<Value>(&get("/user", &member).1).unwrap()["id"]
        .as_i64()
        .unwrap();
    let grant = |scope: &str, access_level: i64| {
        let row = create(
            &format!("{scope}/members"),
            json!({"user_id": member_id, "access_level": access_level}),
        );
        assert_eq!(row["name"], "Fixture Cedar Example");
    };
    let outside = create("/groups", json!({"path": "outside", "name": "Outside"}));
    let outside = format!("/groups/{}", outside["id"]);
    grant(&outside, 20);
    let outside_member = format!("{outside}/members/{member_id}");

    for (name, options, expected) in [
        ("cascade", "", 404),
        ("skip", "?skip_subresources=true", 200),
    ] {
        let parent = create("/groups", json!({"path": name, "name": name}));
        let child = create(
            "/groups",
            json!({"path": "child", "name": "Child", "parent_id": parent["id"]}),
        );
        let parent_project = create(
            "/projects",
            json!({"name": "direct", "namespace_id": parent["id"]}),
        );
        let child_project = create(
            "/projects",
            json!({"name": "nested", "namespace_id": child["id"]}),
        );
        let unassigned_group = create(
            "/groups",
            json!({"path":"unassigned","name":"Unassigned","parent_id":parent["id"]}),
        );
        let parent = format!("/groups/{}", parent["id"]);
        let child = format!("/groups/{}", child["id"]);
        let parent_project = format!("/projects/{}", parent_project["id"]);
        let child_project = format!("/projects/{}", child_project["id"]);
        for scope in [&child, &parent_project] {
            grant(scope, 20);
        }
        grant(&parent, 30);
        let project_members = format!("{child_project}/members");
        let project_member = format!("{project_members}/{member_id}");
        let lower_level = json!({"access_level": 20});
        let lower_grant = json!({"user_id": member_id, "access_level": 20});
        let unassigned_members = format!("/groups/{}/members", unassigned_group["id"]);
        assert_eq!(
            change(&unassigned_members, "POST", lower_grant.clone()),
            400
        );
        let child_member = format!("{child}/members/{member_id}");
        assert_eq!(change(&child_member, "PUT", lower_level.clone()), 400);
        assert_eq!(role(&child_member), 20);
        assert_eq!(change(&project_member, "PUT", lower_level.clone()), 404);
        assert_eq!(change(&project_members, "POST", lower_grant.clone()), 400);
        assert_eq!(get(&project_member, &owner).0, 404);
        grant(&child_project, 30);
        assert_eq!(change(&project_members, "POST", lower_grant), 409);
        assert_eq!(change(&project_member, "PUT", lower_level), 400);
        assert_eq!(role(&project_member), 30);
        let parent_member = format!("{parent}/members/{member_id}");
        let child_owner = format!("{child}/members/{owner_id}");
        assert_eq!(
            role(&format!("{child_project}/members/all/{member_id}")),
            30
        );
        for scope in [&child, &child_project] {
            let path = format!("{scope}/members/all?query=cEdAR%20eXa");
            let (status, body) = get(&path, &owner);
            assert_eq!(status, 200, "{path}: {body}");
            let members: Vec<Value> = serde_json::from_str(&body).unwrap();
            assert_eq!(members.len(), 1);
            assert_eq!(members[0]["id"], member_id);
            assert_eq!(members[0]["name"], "Fixture Cedar Example");
            assert_eq!(members[0]["access_level"], 30);
        }

        assert_eq!(remove(&parent_member, &member).0, 403);
        assert_eq!(
            remove(&format!("{parent}/members/{owner_id}"), &owner).0,
            400
        );
        assert_eq!(role(&child_owner), 50);
        assert_eq!(role(&parent_member), 30);

        assert_eq!(remove(&format!("{parent_member}{options}"), &owner).0, 204);
        assert_eq!(get(&parent_member, &owner).0, 404);
        for scope in [&child, &parent_project, &child_project] {
            let direct = format!("{scope}/members/{member_id}");
            assert_eq!(get(&direct, &owner).0, expected, "{direct}");
            assert_eq!(get(scope, &member).0, expected, "{scope}");
        }
        assert_eq!(role(&child_owner), 50);
        assert_eq!(role(&outside_member), 20);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn effective_group_members_show_the_selected_grant_date() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reader = GitAccount::create(&db, root.path(), &base, "reader");
    let api = Api::new(&base, &owner);
    let parent = api.post(
        "/api/v4/groups",
        json!({"name":"Parent","path":"parent","visibility":"private"}),
    );
    let child = api.post(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":parent["id"],"visibility":"private"}),
    );
    let leaf = api.post(
        "/api/v4/groups",
        json!({"name":"Leaf","path":"leaf","parent_id":child["id"],"visibility":"private"}),
    );
    let top = format!("/api/v4/groups/{}/members", parent["id"]);
    let nested = format!("/api/v4/groups/{}/members", child["id"]);
    let other = Api::new(&base, &reader);
    let id = other.get("/api/v4/user")["id"].clone();
    let effective = format!("/api/v4/groups/{}/members/all", leaf["id"]);
    let detail = format!("{nested}/all/{id}");
    let list = format!("{nested}/all?query=reader&per_page=1");
    other.expect("GET", &list, None, 404);
    other.expect("GET", &detail, None, 404);
    let check = |level: i64, expected: &str| {
        let row = api.get(&detail);
        assert_eq!(row["id"], id);
        assert_eq!(row["access_level"], level);
        assert_eq!(row["created_at"], expected);
        let members = api.get(&list);
        assert_eq!(members.as_array().unwrap().len(), 1);
        assert_eq!(members[0], row);
    };
    let grant = |scope: &str, group: &Value, timestamp: &str| {
        api.post(scope, json!({"user_id":id,"access_level":20}));
        checked(Command::new("psql").args([
            "-Xq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            &format!("UPDATE group_members SET created_at='{timestamp}' WHERE username='reader' AND namespace_id={}",group["id"].as_i64().unwrap()),
        ]));
    };
    let inherited = "2022-01-02T03:04:05.123Z";
    grant(&top, &parent, "2022-01-02T05:04:05.123456+02:00");
    api.expect("GET", &format!("{nested}/{id}"), None, 404);
    check(20, inherited);
    let direct = "2023-02-03T04:05:06.456Z";
    grant(&nested, &child, direct);
    check(20, direct);
    // A shorter, equally strong direct grant supplies both dates on the child.
    // The permanent parent grant still wins on the leaf.
    api.put(
        &format!("{nested}/{id}"),
        json!({"access_level":20,"expires_at":"2099-01-01"}),
    );
    check(20, direct);
    assert_eq!(api.get(&detail)["expires_at"], "2099-01-01");
    assert_eq!(
        api.get(&format!("{effective}/{id}"))["created_at"],
        inherited
    );
    assert!(api.get(&format!("{effective}/{id}"))["expires_at"].is_null());
    api.put(
        &format!("{nested}/{id}"),
        json!({"access_level":20,"expires_at":null}),
    );
    assert!(api.get(&detail)["expires_at"].is_null());
    // Neither grant is direct on the leaf. The older grant wins on equal expiry.
    let inherited_date = || {
        let listing = api.get(&format!("{effective}?query=reader"));
        assert_eq!(listing.as_array().unwrap().len(), 1);
        let row = api.get(&format!("{effective}/{id}"));
        assert_eq!(row, listing[0]);
        row["created_at"].clone()
    };
    assert_eq!(inherited_date(), inherited);
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        &format!("UPDATE group_members SET expires_at=CURRENT_DATE+7 WHERE username='reader' AND namespace_id={}",parent["id"].as_i64().unwrap()),
    ]));
    // The later expiry now wins between two ancestors of equal rank.
    assert_eq!(inherited_date(), direct);
    api.put(&format!("{top}/{id}"), json!({"access_level":30}));
    check(30, inherited);
    assert_eq!(inherited_date(), inherited);
}

fn with_public_parent_project(check: impl Fn(Api, Api, Api, &str, bool)) {
    let dir = tempfile::tempdir().expect("project fixture");
    let db = Postgres::start(dir.path());
    let (app, base) = serve(db.forge(), dir.path());
    let owner = GitAccount::create(&db, dir.path(), &base, "owner");
    let child = GitAccount::create(&db, dir.path(), &base, "childdev");
    let parent = GitAccount::create(&db, dir.path(), &base, "parentdev");
    let api = Api::new(&base, &owner);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Fixture","path":"fixture","visibility":"public"}),
    );
    let nested = api.post(
        "/api/v4/groups",
        json!({"name":"Nested","path":"nested","visibility":"public","parent_id":group["id"]}),
    );
    let create = |group: &Value, name: &str, visibility: &str| {
        api.post(
            "/api/v4/projects",
            json!({
                "name":name,"namespace_id":group["id"],"visibility":visibility,
                "default_branch":"main","initialize_with_readme":true
            }),
        )
    };
    let public = create(&group, "sample", "public");
    create(&group, "hidden", "private");
    create(&nested, "sample", "public");
    for (group, user) in [(&group, &parent), (&nested, &child)] {
        let id = Api::new(&base, user).get("/api/v4/user")["id"].clone();
        api.post(
            &format!("/api/v4/groups/{}/members", group["id"]),
            json!({"user_id":id,"access_level":30}),
        );
    }
    let project = format!("/api/v4/projects/{}", public["id"]);
    let branches = format!("{project}/repository/branches");
    let before = api.get(&branches);
    let verify = |base: &str, restarted| {
        let owner = Api::new(base, &owner);
        check(
            owner,
            Api::new(base, &child),
            Api::new(base, &parent),
            &project,
            restarted,
        );
        let after = owner.get(&branches);
        assert_eq!(after.as_array().map(Vec::len), Some(1));
        assert_eq!(after[0]["name"], "main");
        assert_eq!(after[0]["commit"]["id"], before[0]["commit"]["id"]);
    };
    verify(&base, false);
    drop(app);
    let (_app, base) = serve(db.forge(), dir.path());
    verify(&base, true);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn subgroup_developer_cannot_write_public_parent_files_or_commits() {
    with_public_parent_project(|_, child, parent, project, restarted| {
        for (resource, payload) in [
            (
                "files/test.txt",
                json!({"branch":"try-file","start_branch":"main","content":"new file","commit_message":"Add file"}),
            ),
            (
                "commits",
                json!({"branch":"try-commit","start_branch":"main","commit_message":"Add file",
                "actions":[{"action":"create","file_path":"test.txt","content":"new file"}]}),
            ),
        ] {
            for path in [project, "/api/v4/projects/fixture%2Fsample"] {
                child.get(&format!("{path}/repository/branches/main"));
                let error = child.expect(
                    "POST",
                    &format!("{path}/repository/{resource}"),
                    Some(payload.clone()),
                    403,
                );
                assert_eq!(
                    serde_json::from_str::<Value>(&error).expect("JSON API error")["message"],
                    "403 Forbidden - You are not allowed to push into this branch"
                );
            }
            for name in ["hidden", "absent"] {
                child.expect(
                    "POST",
                    &format!("/api/v4/projects/fixture%2F{name}/repository/{resource}"),
                    Some(payload.clone()),
                    404,
                );
            }
            if !restarted {
                parent.post(
                    &format!("/api/v4/projects/fixture%2Fnested%2Fsample/repository/{resource}"),
                    payload,
                );
            }
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn push_discovery_explains_denial_only_for_readable_projects() {
    with_public_parent_project(|_, child, parent, _, restarted| {
        let discovery =
            |project: &str| format!("/fixture/{project}.git/info/refs?service=git-receive-pack");
        let body = child.expect("GET", &discovery("sample"), None, 403);
        assert_eq!(body, "You are not allowed to push code to this project.");
        for project in ["hidden", "absent"] {
            child.expect("GET", &discovery(project), None, 404);
        }
        let (status, _) = super::request_bytes(
            parent.base,
            &discovery("nested/sample"),
            &["--header", &parent.user.basic],
        );
        assert_eq!(status, 200);
        if !restarted {
            let work = tempfile::tempdir().expect("public clone");
            let remote = format!("{}/fixture/sample.git", child.base);
            checked(child.user.git(work.path()).args(["clone", &remote, "."]));
            let push = child
                .user
                .git(work.path())
                .args(["push", "origin", "HEAD:refs/heads/denied"])
                .output()
                .expect("push");
            assert!(!push.status.success());
            assert!(
                String::from_utf8_lossy(&push.stderr)
                    .contains("You are not allowed to push code to this project.")
            );
        }
    });
}
