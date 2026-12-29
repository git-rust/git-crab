use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use serde_json::{Value, json};
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_users_follow_live_membership_and_account_visibility() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let guest = auth_for(&db, "devops");
    let developer = auth_for(&db, "dev");
    let outsider = auth_for(&db, "outsider");
    checked(
        db.forge()
            .args(["set-primary-email", "dev", "hidden@example.invalid"]),
    );
    checked(
        db.forge()
            .args(["set-primary-email", "devops", "shown@example.invalid"]),
    );
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE accounts SET display_name='Amber Cedar', public_email=primary_email,
            login_locked_until=now()+interval '10 minutes' WHERE username='devops'",
    ]));
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path: &str, body| api(&base, path, &owner, "POST", Some(body), 201);
    let get = |path: &str, user| api(&base, path, user, "GET", None, 200);
    let group = create("/api/v4/groups", json!({"name":"Team", "path":"team"}));
    let project = create(
        "/api/v4/projects",
        json!({"name":"sample", "namespace_id":group["id"]}),
    );
    let grants = json!([{
        "access":"SelectedMemberships", "resource":{"type":"Project","id":project["id"]},
        "permissions":["read_project"]
    }]);
    checked(Command::new("psql").args([
        "-Xq", "-v", "ON_ERROR_STOP=1", db.dsn.as_str(), "-c",
        &format!("INSERT INTO personal_access_tokens(username,name,digest,scopes,expires_at,granular_scopes)
                  VALUES('owner','selected',sha256('selected'::bytea),'{{}}',CURRENT_DATE+7,'{grants}')"),
    ]));
    let selected = ["--header", "PRIVATE-TOKEN: selected"];
    let project = format!("/api/v4/projects/{}", project["id"]);
    let users = format!("{project}/users");
    let members = format!("/api/v4/groups/{}/members", group["id"]);
    let owner_id = get("/api/v4/user", &owner)["id"].as_i64().unwrap();
    let guest_id = get("/api/v4/user", &guest)["id"].as_i64().unwrap();
    let dev_id = get("/api/v4/user", &developer)["id"].as_i64().unwrap();
    create(&members, json!({"user_id":dev_id, "access_level":20}));
    create(
        &format!("{project}/members"),
        json!({"user_id":dev_id, "access_level":30}),
    );
    create(
        &format!("{project}/members"),
        json!({"user_id":guest_id, "access_level":10}),
    );
    api(&base, &users, &outsider, "GET", None, 404);
    assert_eq!(request(&base, &users, &[]).0, 404);
    let team = get(&users, &developer);
    assert_eq!(get("/api/v4/projects/team%2Fsample/users", &guest), team);
    assert_eq!(team.as_array().unwrap().len(), 3);
    assert_eq!(team[0]["id"], owner_id);
    assert_eq!(team[1]["id"], guest_id);
    assert_eq!(team[1]["name"], "Amber Cedar");
    assert_eq!(team[1]["locked"], true);
    assert_eq!(request(&base, &users, &selected).0, 200);
    assert_eq!(team[1]["public_email"], "shown@example.invalid");
    assert_eq!(team[2]["id"], dev_id);
    assert_eq!(team[2]["username"], "dev");
    assert_eq!(team[2]["state"], "active");
    assert!(team[2]["public_email"].is_null());
    for key in ["email", "external", "access_level", "is_admin"] {
        assert!(team[2].get(key).is_none());
    }
    let list = |query: &str| get(&format!("{users}?{query}"), &developer);
    assert_eq!(list("search=%40DeV"), json!([team[2], team[1]]));
    assert_eq!(list("search=de"), json!([]));
    assert_eq!(list("search=cEd+amb"), json!([team[1]]));
    assert_eq!(list("search=%22cEd+amb%22"), json!([]));
    assert_eq!(list("search=De_"), json!([]));
    assert_eq!(list("search=shown%40example.invalid"), json!([team[1]]));
    assert_eq!(list("search=hidden%40example.invalid"), json!([]));
    assert_eq!(
        list(&format!("skip_users={owner_id},{dev_id}")),
        json!([team[1]])
    );
    assert_eq!(
        list(&format!(
            "skip_users%5B%5D={guest_id}&skip_users%5B%5D={owner_id}"
        )),
        json!([team[2]])
    );
    let (status, page) = request(
        &base,
        &format!("{users}?skip_users={owner_id}&per_page=1&page=2"),
        &[
            "--include",
            "--header",
            &format!("@{}", developer.path().display()),
        ],
    );
    assert_eq!(status, 200);
    let (headers, page) = page.split_once("\r\n\r\n").unwrap();
    assert!(
        headers
            .lines()
            .any(|line| line.eq_ignore_ascii_case("x-total: 2"))
    );
    assert_eq!(
        serde_json::from_str::<Value>(page).unwrap(),
        json!([team[2]])
    );

    api(
        &base,
        &format!("{project}/members/{dev_id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    assert_eq!(get(&users, &developer), team);
    api(
        &base,
        &format!("{members}/{dev_id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    api(&base, &users, &developer, "GET", None, 404);
    assert_eq!(get(&users, &owner), json!([team[0], team[1]]));

    let public = create(
        "/api/v4/projects",
        json!({"name":"open", "visibility":"public"}),
    );
    let public = format!("/api/v4/projects/{}", public["id"]);
    let expires = chrono::Utc::now().date_naive() + chrono::Days::new(7);
    create(
        &format!("{public}/access_tokens"),
        json!({
            "name":"project-bot", "scopes":["read_api"], "access_level":20, "expires_at":expires
        }),
    );
    let users = format!("{public}/users");
    assert_eq!(request(&base, &users, &selected).0, 403);
    let mut expected = get(&users, &owner);
    assert_eq!(expected[0], team[0]);
    assert_eq!(expected[1]["name"], "project-bot");
    expected[1]["name"] = json!("****");
    let (status, body) = request(&base, &users, &[]);
    assert_eq!(status, 200);
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), expected);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn directory_created_order_uses_public_ids_across_page_boundaries() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let reader = auth_for(&db, "chronoz");
    let _second = auth_for(&db, "chronoy");
    let _third = auth_for(&db, "chronox");
    // The first two share a timestamp and the highest ID has the earliest timestamp.
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE accounts SET created_at=CASE WHEN username='chronox'
             THEN TIMESTAMPTZ '2022-01-02 00:00:00+00'
             ELSE TIMESTAMPTZ '2022-01-03 00:00:00+00' END
         WHERE username IN ('chronox','chronoy','chronoz')",
    ]));
    let (_app, base) = serve(db.forge(), root.path());
    let list = |query: &str| {
        api(
            &base,
            &format!("/api/v4/users?{query}"),
            &reader,
            "GET",
            None,
            200,
        )
    };
    let ascending = list("search=chrono&order_by=id&sort=asc");
    assert_eq!(ascending.as_array().unwrap().len(), 3);
    for (i, name) in ["chronoz", "chronoy", "chronox"].iter().enumerate() {
        assert_eq!(ascending[i]["username"], *name);
    }
    for (direction, positions) in [("asc", [0usize, 1, 2]), ("desc", [2, 1, 0])] {
        let path =
            format!("/api/v4/users?search=chrono&order_by=created_at&sort={direction}&per_page=1");
        for (index, position) in positions.into_iter().enumerate() {
            let page = index + 1;
            let (status, response) = request(
                &base,
                &format!("{path}&page={page}"),
                &[
                    "--include",
                    "--header",
                    &format!("@{}", reader.path().display()),
                ],
            );
            assert_eq!(status, 200);
            let (headers, body) = response.split_once("\r\n\r\n").unwrap();
            let header = |name: &str| {
                headers
                    .lines()
                    .find_map(|line| {
                        let (key, value) = line.split_once(':')?;
                        key.eq_ignore_ascii_case(name).then(|| value.trim())
                    })
                    .unwrap()
            };
            assert_eq!(header("x-total"), "3");
            assert_eq!(header("x-total-pages"), "3");
            assert_eq!(header("x-per-page"), "1");
            assert_eq!(header("x-page"), page.to_string());
            assert_eq!(header("x-prev-page"), ["", "1", "2"][index]);
            assert_eq!(header("x-next-page"), ["2", "3", ""][index]);
            let rows = serde_json::from_str::<Value>(body).unwrap();
            assert_eq!(rows, json!([ascending[position]]));
        }
    }
    assert_eq!(
        list("search=chrono&order_by=created_at"),
        list("search=chrono&order_by=id&sort=desc")
    );
    assert_eq!(
        list("username=CHRONOY&order_by=created_at"),
        json!([ascending[1]])
    );
    assert_eq!(
        request(
            &base,
            "/api/v4/users?username=chronoy&order_by=magic",
            &["--header", &format!("@{}", reader.path().display())]
        )
        .0,
        400
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn directory_without_projects_filters_members_before_paging_for_admins_only() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "operator");
    checked(db.forge().args(["grant-instance-admin", "operator"]));
    let owner = auth_for(&db, "owner");
    let reporter = auth_for(&db, "dirreporter");
    let guest = auth_for(&db, "dirguest");
    let outside = auth_for(&db, "dirz");
    let _other = auth_for(&db, "dira");
    // Keep the names tied across removal so the account ID determines each page.
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE accounts SET display_name='Same' WHERE username IN ('dirreporter','dirz','dira')",
    ]));
    let (_app, base) = serve(db.forge(), root.path());
    let get = |path: &str, user| api(&base, path, user, "GET", None, 200);
    let create = |path: &str, body| api(&base, path, &owner, "POST", Some(body), 201);
    assert_eq!(get("/api/v4/user", &admin)["is_admin"], true);
    let group = create("/api/v4/groups", json!({"name":"Team", "path":"team"}));
    let project = create(
        "/api/v4/projects",
        json!({"name":"sample", "namespace_id":group["id"]}),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let reporter_id = get("/api/v4/user", &reporter)["id"].as_i64().unwrap();
    let guest_id = get("/api/v4/user", &guest)["id"].as_i64().unwrap();
    for (scope, id, level) in [
        (path.clone(), reporter_id, 20),
        (format!("/api/v4/groups/{}", group["id"]), guest_id, 10),
    ] {
        create(
            &format!("{scope}/members"),
            json!({"user_id":id, "access_level":level}),
        );
        let member = get(&format!("{path}/members/all/{id}"), &owner);
        assert_eq!(member["access_level"], level);
    }
    let public = create(
        "/api/v4/projects",
        json!({"name":"open", "visibility":"public"}),
    );
    get(&format!("/api/v4/projects/{}", public["id"]), &outside);

    let fetch = |actor: &tempfile::NamedTempFile, query: &str, total: &str| {
        let (status, headers, body) = super::request_with_headers(
            &base,
            &format!("/api/v4/users?{query}"),
            &["--header", &format!("@{}", actor.path().display())],
            &root.path().join("directory.headers"),
        );
        assert_eq!(status, 200);
        assert_eq!(super::header_value(&headers, "x-total"), Some(total));
        (headers, serde_json::from_str::<Vec<Value>>(&body).unwrap())
    };
    let list = |actor, query: &str, total: &str| fetch(actor, query, total).1;
    let reporter_query = "username=dirreporter&without_projects=true";
    let guest_query = "username=dirguest&without_projects=true";
    let regular = list(&reporter, "username=dirreporter", "1");
    assert_eq!(regular[0]["state"], "active");
    assert_eq!(list(&reporter, reporter_query, "1"), regular);
    let all = list(&admin, "search=dir&order_by=id&sort=asc", "4");
    assert_eq!(
        list(
            &admin,
            "search=dir&order_by=id&sort=asc&without_projects=false",
            "4"
        ),
        all
    );
    assert!(list(&admin, reporter_query, "0").is_empty());
    assert!(list(&admin, guest_query, "0").is_empty());
    let query = "search=dir&without_projects=true&order_by=name&sort=asc&per_page=1";
    let check_pages = |expected: &[&str]| {
        let total = expected.len().to_string();
        for (index, &username) in expected.iter().enumerate() {
            let page = (index + 1).to_string();
            let (headers, users) = fetch(&admin, &format!("{query}&page={page}"), &total);
            assert_eq!(
                super::header_value(&headers, "x-total-pages"),
                Some(total.as_str())
            );
            assert_eq!(super::header_value(&headers, "x-page"), Some(page.as_str()));
            assert_eq!(users.len(), 1);
            assert_eq!(users[0]["username"], username);
        }
    };
    check_pages(&["dirz", "dira"]);

    api(
        &base,
        &format!("{path}/members/{reporter_id}"),
        &owner,
        "DELETE",
        None,
        204,
    );
    api(
        &base,
        &format!("{path}/members/all/{reporter_id}"),
        &owner,
        "GET",
        None,
        404,
    );
    let inherited = get(&format!("{path}/members/all/{guest_id}"), &owner);
    assert_eq!(inherited["access_level"], 10);
    assert!(list(&admin, guest_query, "0").is_empty());
    let restored = list(&admin, reporter_query, "1");
    assert_eq!(restored.len(), 1);
    assert_eq!(restored[0]["id"], reporter_id);
    check_pages(&["dirreporter", "dirz", "dira"]);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn directory_updated_order_uses_account_changes_and_stable_page_boundaries() {
    let root = tempfile::tempdir().expect("temporary root");
    let db = Postgres::start(root.path());
    let admin = auth_for(&db, "admin");
    checked(db.forge().args(["grant-instance-admin", "admin"]));
    for name in ["swapowner", "swapreader", "swapguest"] {
        auth_for(&db, name);
    }
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-Xq",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]));
    };
    sql(
        "UPDATE accounts SET updated_at=CASE WHEN username='swapowner'
         THEN TIMESTAMPTZ '2022-01-03 00:00:00Z' ELSE TIMESTAMPTZ '2022-01-02 00:00:00Z' END
         WHERE username LIKE 'swap%'",
    );
    let (_app, base) = serve(db.forge(), root.path());
    let users = |order: &str, status| {
        api(
            &base,
            &format!("/api/v4/users?search=swap&order_by={order}"),
            &admin,
            "GET",
            None,
            status,
        )
    };
    let ids = users("id&sort=asc", 200);
    let sorted = users("updated_at&sort=asc", 200);
    assert_eq!(sorted, json!([ids[1], ids[2], ids[0]]));
    assert_eq!(sorted, users("updated_at&sort=asc", 200));
    assert_eq!(
        users("updated_at&sort=desc", 200),
        json!([ids[0], ids[2], ids[1]])
    );
    for page in 1..=3usize {
        assert_eq!(
            users(&format!("updated_at&sort=asc&per_page=1&page={page}"), 200),
            json!([sorted[page - 1]])
        );
    }
    users("unknown", 400);
    sql("UPDATE accounts SET display_name='Reader' WHERE username='swapreader'");
    assert_eq!(
        users("updated_at&sort=desc", 200)[0]["username"],
        "swapreader"
    );
}
