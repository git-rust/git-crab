use super::{Api, GitAccount, Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::{fs, process::Command};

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
