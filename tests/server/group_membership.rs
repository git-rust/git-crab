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
    let effective = format!("{members}/all/{id}");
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
    set("UPDATE accounts SET public_email=primary_email WHERE username='reader'");
    let updated = api.put(&direct, json!({"access_level":30}));
    assert_eq!(updated["public_email"], "reader@example.invalid");
    for path in [&members, &format!("{members}/all")] {
        let list = api.get(&format!("{path}?query=reader"));
        assert_eq!(list[0]["public_email"], updated["public_email"]);
        assert_eq!(
            api.get(&format!("{path}/{id}"))["public_email"],
            updated["public_email"]
        );
    }
    set("UPDATE accounts SET public_email='unconfirmed@example.invalid' WHERE username='reader'");
    assert_eq!(api.get(&effective).get("public_email"), Some(&Value::Null));
    set("UPDATE accounts SET public_email='' WHERE username='reader'");
    assert_eq!(api.get(&direct)["public_email"], "");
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
