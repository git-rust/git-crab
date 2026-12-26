use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn global_notifications_keep_owner_levels_and_custom_events() {
    let root = tempfile::Builder::new()
        .prefix("notification-settings-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let account = |username: &str, email: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", username]))).unwrap();
        checked(
            postgres
                .forge()
                .args(["set-primary-email", username, email]),
        );
        let credential = root.path().join(username);
        fs::write(&credential, format!("PRIVATE-TOKEN: {}\n", token.trim())).unwrap();
        format!("@{}", credential.display())
    };
    let owner = account("owner", "owner@example.invalid");
    let other = account("other", "other@example.invalid");
    let (_app, base) = serve(postgres.forge(), root.path());
    let path = "/api/v4/notification_settings";
    assert_eq!(request(&base, path, &[]).0, 401);
    let settings = |expected, options: &[&str]| -> Value {
        let (status, body) = request(&base, path, options);
        assert_eq!(status, expected, "{body}");
        serde_json::from_str(&body).unwrap()
    };
    let read = |credential| settings(200, &["--header", credential]);
    let put =
        |expected, kind, value| settings(expected, &["--header", &owner, "-X", "PUT", kind, value]);
    assert_eq!(
        read(&owner),
        json!({"level":"participating","notification_email":"owner@example.invalid"})
    );
    let original_other = read(&other);
    let custom = put(200, "--json", r#"{"level":"custom","new_note":true}"#);
    let events = custom["events"].as_object().unwrap();
    assert_eq!(events.len(), 19);
    assert_eq!(events["failed_pipeline"], Value::Null);
    assert_eq!(events["moved_project"], true);
    assert_eq!(events["merge_when_pipeline_succeeds"], false);
    assert_eq!(events["new_note"], true);
    let updated = put(200, "--data", "fixed_pipeline=false");
    assert_eq!(updated["events"]["fixed_pipeline"], false);
    assert_eq!(updated["events"]["new_note"], true);
    let rejected = put(
        400,
        "--data",
        "level=disabled&notification_email=other%40example.invalid",
    );
    assert_eq!(
        rejected["message"]["notification_email"],
        json!(["must be an email you have verified"])
    );
    assert_eq!(
        read(&owner),
        json!({"level":"disabled","notification_email":"owner@example.invalid"})
    );
    assert_eq!(put(200, "--data", "level=custom"), updated);
    assert_eq!(read(&other), original_other);

    let create = |path: &str, data: Value| {
        let (status, body) = request(
            &base,
            path,
            &["--header", &owner, "--json", &data.to_string()],
        );
        assert_eq!(status, 201, "{body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let group = create(
        "/api/v4/groups",
        json!({"name":"Private notifications","path":"private-notifications","visibility":"private"}),
    );
    let project = create(
        "/api/v4/projects",
        json!({"name":"inbox","namespace_id":group["id"],"visibility":"private"}),
    );
    let overview = |credential: &str| {
        request(
            &base,
            "/private-notifications/inbox",
            &["--header", credential, "--header", "Accept: text/html"],
        )
    };
    let (status, html) = overview(&owner);
    assert_eq!(status, 200);
    assert!(html.contains(r#"data-notification-level="global""#));
    assert!(html.contains(r#"data-emails-disabled="false""#));

    let group_path = format!("/api/v4/groups/{}/notification_settings", group["id"]);
    let project_path = format!("/api/v4/projects/{}/notification_settings", project["id"]);

    let project_url = format!("/api/v4/projects/{}", project["id"]);
    let get = |actor: &str, url: &str| {
        let (status, body) = request(&base, url, &["--header", actor]);
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let check_group = |level: i32| {
        for url in [
            project_url.as_str(),
            "/api/v4/projects/private-notifications%2Finbox",
            "/api/v4/projects?search=inbox",
        ] {
            let value = get(&owner, url);
            let row = if value.is_array() { &value[0] } else { &value };
            assert_eq!(row["id"], project["id"]);
            assert_eq!(
                row["permissions"]["group_access"],
                json!({"access_level":50,"notification_level":level})
            );
            assert_eq!(row["permissions"]["project_access"], Value::Null);
        }
    };
    check_group(3);

    for scope in [&group_path, &project_path] {
        let (status, body) = request(&base, scope, &["--header", &owner]);
        assert_eq!(status, 200);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap(),
            json!({"level":"global"})
        );
        assert_eq!(
            request(
                &base,
                scope,
                &["--header", &other, "-X", "PUT", "--data", "level=watch"]
            )
            .0,
            404
        );
    }
    let (status, body) = request(
        &base,
        &group_path,
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--data",
            "level=custom&new_note=true&notification_email=other%40example.invalid",
        ],
    );
    assert_eq!(status, 200, "{body}");
    let scoped: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(scoped["level"], "custom");
    check_group(5);
    assert_eq!(scoped["events"]["new_note"], true);
    assert_eq!(scoped["events"]["moved_project"], true);
    assert!(scoped.get("notification_email").is_none());
    let (status, body) = request(
        &base,
        &project_path,
        &["--header", &owner, "-X", "PUT", "--data", "level=watch"],
    );
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap(),
        json!({"level":"watch"})
    );
    let (status, html) = overview(&owner);
    assert_eq!(status, 200);
    assert!(html.contains(r#"data-notification-level="watch""#));
    check_group(5);
    assert_eq!(overview(&other).0, 404);
    let (status, body) = request(&base, &group_path, &["--header", &owner]);
    assert_eq!(status, 200);
    assert_eq!(serde_json::from_str::<Value>(&body).unwrap(), scoped);
    assert_eq!(read(&owner), updated);

    // ProjectAccess carries the viewer's project preference, never a delivery address
    // or a level resolved from the account, group, or another user.
    let other_id = get(&other, "/api/v4/user")["id"].clone();
    assert_eq!(
        request(
            &base,
            &format!("{project_url}/members"),
            &[
                "--header",
                &owner,
                "--json",
                &json!({"user_id":other_id,"access_level":20}).to_string()
            ]
        )
        .0,
        201
    );
    let check = |level: i32| {
        let detail = get(&other, &project_url);
        let list = get(&other, "/api/v4/projects?search=inbox");
        assert_eq!(list[0]["id"], project["id"]);
        for row in [&detail, &list[0]] {
            assert_eq!(
                row["permissions"]["project_access"],
                json!({"access_level":20, "notification_level":level})
            );
            assert_eq!(row["permissions"]["group_access"], Value::Null);
        }
        let inherited = get(&owner, &project_url);
        assert!(inherited["permissions"]["project_access"].is_null());
    };
    check(3);
    for (name, value) in [
        ("watch", 2),
        ("disabled", 0),
        ("participating", 1),
        ("mention", 4),
        ("custom", 5),
        ("global", 3),
    ] {
        let (status, _) = request(
            &base,
            &project_path,
            &[
                "--header",
                &other,
                "-X",
                "PUT",
                "--data",
                &format!("level={name}"),
            ],
        );
        assert_eq!(status, 200);
        assert_eq!(get(&other, &project_path)["level"], name);
        check(value);
    }
    let simple = get(&other, "/api/v4/projects?search=inbox&simple=true");
    assert_eq!(simple[0]["id"], project["id"]);
    assert!(simple[0].get("permissions").is_none());

    // A grant from an ancestor uses that group's setting until a stronger
    // direct membership in the subgroup takes precedence.
    create(
        &format!("/api/v4/groups/{}/members", group["id"]),
        json!({"user_id":other_id,"access_level":30}),
    );
    assert_eq!(
        request(
            &base,
            &group_path,
            &["--header", &other, "-X", "PUT", "--data", "level=mention"]
        )
        .0,
        200
    );
    let mixed = get(&other, &project_url);
    assert_eq!(
        mixed["permissions"]["project_access"],
        json!({"access_level":20,"notification_level":3})
    );
    assert_eq!(
        mixed["permissions"]["group_access"],
        json!({"access_level":30,"notification_level":4})
    );
    let child = create(
        "/api/v4/groups",
        json!({"name":"Child","path":"child","parent_id":group["id"],"visibility":"private"}),
    );
    let nested = create(
        "/api/v4/projects",
        json!({"name":"nested","namespace_id":child["id"],"visibility":"private"}),
    );
    let nested_url = format!("/api/v4/projects/{}", nested["id"]);
    let check_nested = |access: i32, level: i32| {
        let detail = get(&other, &nested_url);
        let list = get(&other, "/api/v4/projects?search=nested");
        assert_eq!(list[0]["id"], nested["id"]);
        for row in [&detail, &list[0]] {
            assert_eq!(
                row["permissions"]["group_access"],
                json!({"access_level":access,"notification_level":level})
            );
            assert!(row["permissions"]["project_access"].is_null());
        }
    };
    check_nested(30, 4);
    create(
        &format!("/api/v4/groups/{}/members", child["id"]),
        json!({"user_id":other_id,"access_level":40,"expires_at":"2099-01-01"}),
    );
    check_nested(40, 3);

    // On a tie, prefer the project's own group even if the parent grant lasts longer.
    let (status, _) = request(
        &base,
        &format!("/api/v4/groups/{}/members/{other_id}", group["id"]),
        &[
            "--header",
            &owner,
            "-X",
            "PUT",
            "--json",
            r#"{"access_level":40}"#,
        ],
    );
    assert_eq!(status, 200);
    check_nested(40, 3);

    // On a leaf neither grant is direct, so the permanent parent grant wins.
    let leaf = create(
        "/api/v4/groups",
        json!({"name":"Leaf","path":"leaf","parent_id":child["id"],"visibility":"private"}),
    );
    let deep = create(
        "/api/v4/projects",
        json!({"name":"deep","namespace_id":leaf["id"],"visibility":"private"}),
    );
    let detail = get(&other, &format!("/api/v4/projects/{}", deep["id"]));
    assert_eq!(
        detail["permissions"]["group_access"],
        json!({"access_level":40,"notification_level":4})
    );
}
