use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{fs, io::Write as _, process::Stdio};

const PROFILE: &str = "/-/user_settings/profile";
const PRIMARY: &str = "profile+primary@example.invalid";

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_user_twitter_defaults_without_mutating_profile_storage() {
    use super::{
        deploy_keys::{api, auth_for},
        integration_commands::login,
    };
    use std::process::Command;

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let (_app, base) = serve(db.forge(), root.path());
    let read = |path: &str| api(&base, path, &owner, "GET", None, 200);
    let verify = |expected: &str| {
        for _ in 0..2 {
            let current = read("/api/v4/user");
            assert_eq!(current["username"], "owner");
            assert_eq!(current["twitter"], expected);
        }
        let list = read("/api/v4/users?username=owner");
        assert_eq!(list[0]["username"], "owner");
        assert!(list[0].get("twitter").is_none());
        let path = format!("/api/v4/users/{}", list[0]["id"]);
        let visible = api(&base, &path, &peer, "GET", None, 200);
        assert_eq!(visible["id"], list[0]["id"]);
        assert_eq!(visible["twitter"], expected);
        assert!(visible.get("email").is_none());
        assert!(visible.get("created_at").is_none());
    };
    let stored = || {
        let row = checked(Command::new("psql").args([
            "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", db.dsn.as_str(), "-c",
            "SELECT coalesce(profile_details ? 'twitter', false) FROM accounts WHERE username='owner'",
        ]));
        String::from_utf8(row).unwrap().trim().to_owned()
    };
    assert_eq!(stored(), "f");
    verify("");
    assert_eq!(stored(), "f");

    let jar = root.path().join("profile.cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "owner", jar);
    for (field, expected, present) in [
        ("user[bio]=Synthetic", "", "f"),
        ("user[twitter]=@qa_one", "@qa_one", "t"),
        ("user[bio]=Updated", "@qa_one", "t"),
        ("user[twitter]=@qa_two", "@qa_two", "t"),
        ("user[twitter]=", "", "t"),
    ] {
        let (status, body) = request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                &format!("Origin: {base}"),
                "--header",
                "Accept: application/json",
                "--data",
                "_method=put",
                "--data-urlencode",
                field,
            ],
        );
        assert_eq!(status, 200);
        let saved = serde_json::from_str::<Value>(&body).unwrap();
        assert_eq!(saved["message"], "Profile was successfully updated");
        assert!(saved.get("status").is_none());
        verify(expected);
        assert_eq!(stored(), present);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn published_email_requires_browser_opt_in_and_clears_on_address_change() {
    let root = tempfile::Builder::new()
        .prefix("profile-public-email-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |username: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", username]))).unwrap();
        let file = root.path().join(username);
        let value = STANDARD.encode(format!("{username}:{}", token.trim()));
        fs::write(&file, format!("Authorization: Basic {value}\n")).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let peer = credential("peer");
    let primary = |email| {
        checked(postgres.forge().args(["set-primary-email", "owner", email]));
    };
    primary(PRIMARY);
    let password = "public-email-test-password";
    let mut set_password = postgres
        .forge()
        .args(["set-password", "owner"])
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    writeln!(set_password.stdin.take().unwrap(), "{password}").unwrap();
    assert!(set_password.wait().unwrap().success());

    let (_app, base) = serve(postgres.forge(), root.path());
    let json_get = |path, credential| {
        let (status, body) = request(&base, path, &["--header", credential]);
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let account = json_get("/api/v4/user", &owner);
    let user_path = format!("/api/v4/users/{}", account["id"]);
    assert!(account["public_email"].is_null());
    let unselected = json_get(&user_path, &peer);
    assert!(unselected["public_email"].is_null());
    assert!(unselected.get("email").is_none());
    assert_eq!(account["theme_id"], 3);
    assert!(unselected.get("theme_id").is_none());
    assert_eq!(account["github"], "");
    assert_eq!(unselected["github"], "");
    let (status, token_page) = request(&base, PROFILE, &["--header", &owner]);
    assert_eq!(status, 200);
    assert!(!token_page.contains(PRIMARY));

    let jar = root.path().join("cookies");
    let jar = jar.to_str().unwrap();
    let (status, login) = request(&base, "/users/sign_in", &["--cookie-jar", jar]);
    assert_eq!(status, 200);
    let csrf = login
        .split_once("<meta name=\"csrf-token\" content=\"")
        .unwrap()
        .1
        .split('"')
        .next()
        .unwrap();
    let login_form = url::form_urlencoded::Serializer::new(String::new())
        .append_pair("authenticity_token", csrf)
        .append_pair("user[login]", "owner")
        .append_pair("user[password]", password)
        .finish();
    let login_file = root.path().join("login");
    fs::write(&login_file, login_form).unwrap();
    let origin = format!("Origin: {base}");
    let (status, _) = request(
        &base,
        "/users/sign_in",
        &[
            "--cookie",
            jar,
            "--cookie-jar",
            jar,
            "--header",
            &origin,
            "--data-binary",
            &format!("@{}", login_file.display()),
        ],
    );
    assert_eq!(status, 303);
    let (status, profile) = request(&base, PROFILE, &["--cookie", jar]);
    assert_eq!(status, 200);
    assert!(profile.contains("name=\"user[public_email]\""));
    assert!(profile.contains(&format!("<option value=\"{PRIMARY}\">{PRIMARY}</option>")));

    let assert_defaults = |user: &Value, bio: &str| {
        assert_eq!(user["id"], account["id"]);
        assert_eq!(user["name"], account["name"]);
        assert_eq!(user["bio"], bio);
        for key in ["location", "website_url", "organization", "job_title"] {
            assert_eq!(user[key], "");
        }
        assert_eq!(user.get("pronouns"), Some(&Value::Null));
        assert_eq!(user["private_profile"], false);
        assert_eq!(user["preferred_language"], "en");
    };
    assert_defaults(&account, "");
    for bio in ["Short bio", ""] {
        let response = request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                &origin,
                "--header",
                "Accept: application/json",
                "--data",
                "_method=put",
                "--data-urlencode",
                &format!("user[bio]={bio}"),
            ],
        );
        assert_eq!(response.0, 200);
        assert_defaults(&json_get("/api/v4/user", &owner), bio);
    }

    // A profile with only a bio still has no saved GitHub handle.
    assert_eq!(json_get("/api/v4/user", &owner)["github"], "");
    assert_eq!(json_get(&user_path, &peer)["github"], "");
    for handle in ["fixture-dev", "fixture-new", ""] {
        let response = request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                &origin,
                "--header",
                "Accept: application/json",
                "--data",
                "_method=put",
                "--data-urlencode",
                &format!("user[github]={handle}"),
            ],
        );
        assert_eq!(response.0, 200);
        assert_eq!(json_get("/api/v4/user", &owner)["github"], handle);
        let visible = json_get(&user_path, &peer);
        assert_eq!(visible["github"], handle);
        assert!(visible.get("email").is_none());
        let list = json_get("/api/v4/users?username=owner", &peer);
        assert_eq!(list[0]["id"], account["id"]);
        assert!(list[0].get("github").is_none());
        assert!(list[0].get("theme_id").is_none());
    }

    let update = |email, bio, origin| {
        request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                origin,
                "--header",
                "Accept: application/json",
                "--data",
                "_method=put",
                "--data-urlencode",
                &format!("user[public_email]={email}"),
                "--data-urlencode",
                &format!("user[bio]={bio}"),
            ],
        )
    };
    assert_eq!(
        update(PRIMARY, "untrusted", "Origin: https://example.invalid").0,
        403
    );
    assert_eq!(
        request(
            &base,
            PROFILE,
            &[
                "--header",
                &owner,
                "--header",
                &origin,
                "--data",
                "_method=put",
                "--data-urlencode",
                &format!("user[public_email]={PRIMARY}"),
            ],
        )
        .0,
        401
    );
    assert!(json_get(&user_path, &peer)["public_email"].is_null());
    assert_eq!(update(PRIMARY, "public profile", &origin).0, 200);
    assert_eq!(json_get("/api/v4/user", &owner)["public_email"], PRIMARY);
    let published = json_get(&user_path, &peer);
    assert_eq!(published["public_email"], PRIMARY);
    assert!(published.get("email").is_none());

    let (status, rejected) = update("unverified@example.invalid", "must not be saved", &origin);
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&rejected).unwrap(),
        json!({"status":"error","message":"Public email must be an email you have verified"})
    );
    assert_eq!(json_get(&user_path, &peer), published);
    let query = url::form_urlencoded::Serializer::new(String::new())
        .append_pair("public_email", PRIMARY)
        .finish();
    let directory = format!("/api/v4/users?{query}");
    assert_eq!(json_get(&directory, &peer)[0]["id"], account["id"]);

    assert_eq!(update("", "public profile", &origin).0, 200);
    assert_eq!(json_get(&user_path, &peer)["public_email"], "");
    assert_eq!(json_get(&directory, &peer), json!([]));
    assert_eq!(update(PRIMARY, "public profile", &origin).0, 200);
    primary(PRIMARY);
    assert_eq!(json_get(&user_path, &peer)["public_email"], PRIMARY);
    primary("replacement@example.invalid");
    assert_eq!(json_get(&user_path, &peer)["public_email"], "");
    assert_eq!(json_get(&directory, &peer), json!([]));
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn profile_linkedin_round_trips_without_changing_directory_entries() {
    check_profile_handle("linkedin", "fixture-first", "fixture-next");
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn discord_on_current_and_peer_profiles_preserves_saved_and_cleared_values() {
    check_profile_handle("discord", "12345678901234567", "12345678901234567890");
}

fn check_profile_handle(handle: &str, first: &str, next: &str) {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = super::deploy_keys::auth_for(&db, "owner");
    let peer = super::deploy_keys::auth_for(&db, "peer");
    let (_app, base) = serve(db.forge(), root.path());
    let jar = root.path().join("profile.cookies");
    let jar = jar.to_str().unwrap();
    super::integration_commands::login(&db, &base, "owner", jar);
    let read = || {
        let (status, body) = request(&base, "/api/v4/user", &["--cookie", jar]);
        assert_eq!(status, 200);
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let id = read()["id"].as_i64().unwrap();
    let path = format!("/api/v4/users/{id}");
    let peer_read = |route: &str| super::deploy_keys::api(&base, route, &peer, "GET", None, 200);
    let verify = |expected: &str| {
        let current = read();
        assert_eq!(current["username"], "owner");
        assert_eq!(current["id"], id);
        assert_eq!(current[handle], expected);
        assert_eq!(read()[handle], expected);
        let own = super::deploy_keys::api(&base, "/api/v4/user", &owner, "GET", None, 200);
        assert_eq!(own["id"], id);
        assert_eq!(own[handle], expected);
        let visible = peer_read(&path);
        assert_eq!(visible["id"], id);
        assert_eq!(visible[handle], expected);
        for key in [
            "email",
            "created_at",
            "preferred_language",
            "private_profile",
        ] {
            assert!(visible.get(key).is_none());
        }
        let list = peer_read("/api/v4/users?username=owner");
        assert_eq!(list[0]["id"], id);
        assert!(list[0].get(handle).is_none());
    };
    verify("");
    for (field, value, expected) in [
        ("bio", "Synthetic", ""),
        (handle, first, first),
        ("bio", "Updated", first),
        (handle, next, next),
        (handle, "", ""),
    ] {
        let (status, body) = request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                &format!("Origin: {base}"),
                "--header",
                "Accept: application/json",
                "--data",
                "_method=put",
                "--data-urlencode",
                &format!("user[{field}]={value}"),
            ],
        );
        assert_eq!(status, 200);
        let saved = serde_json::from_str::<Value>(&body).unwrap();
        assert_eq!(saved["message"], "Profile was successfully updated");
        assert!(saved.get("status").is_none());
        verify(expected);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn profile_detail_renders_only_unset_public_text_as_empty() {
    use super::{
        deploy_keys::{api, auth_for},
        integration_commands::login,
    };

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let (_app, base) = serve(db.forge(), root.path());
    let who = api(&base, "/api/v4/user", &owner, "GET", None, 200);
    let path = format!("/api/v4/users/{}", who["id"]);
    let keys = [
        "bio",
        "location",
        "website_url",
        "organization",
        "job_title",
    ];
    let verify = |values: [&str; 5]| {
        let current = api(&base, "/api/v4/user", &owner, "GET", None, 200);
        let detail = api(&base, &path, &peer, "GET", None, 200);
        let list = api(
            &base,
            "/api/v4/users?username=owner",
            &peer,
            "GET",
            None,
            200,
        );
        assert_eq!(detail["id"], who["id"]);
        assert_eq!(list[0]["id"], who["id"]);
        for key in [
            "email",
            "commit_email",
            "created_at",
            "is_admin",
            "private_profile",
            "preferred_language",
            "timezone",
        ] {
            assert!(list[0].get(key).is_none());
            assert!(detail.get(key).is_none());
        }
        for (key, value) in keys.into_iter().zip(values) {
            assert_eq!(current[key].as_str(), Some(value), "{key}");
            assert_eq!(detail[key].as_str(), Some(value), "{key}");
            assert!(list[0].get(key).is_none());
        }
    };
    verify([""; 5]);

    let jar = root.path().join("profile.cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "owner", jar);
    let save = |changes: &[(&str, &str)]| {
        let mut form = url::form_urlencoded::Serializer::new(String::new());
        form.append_pair("_method", "put");
        for (field, value) in changes {
            form.append_pair(&format!("user[{field}]"), value);
        }
        let (status, body) = request(
            &base,
            PROFILE,
            &[
                "--cookie",
                jar,
                "--header",
                &format!("Origin: {base}"),
                "--header",
                "Accept: application/json",
                "--data",
                &form.finish(),
            ],
        );
        assert_eq!(status, 200);
        assert_eq!(
            serde_json::from_str::<Value>(&body).unwrap()["message"],
            "Profile was successfully updated"
        );
    };
    save(&[("bio", "Short profile")]);
    verify(["Short profile", "", "", "", ""]);
    let url = "https://profile.example.invalid/team";
    save(&[
        ("location", "North"),
        ("website_url", url),
        ("company", "Lab"),
        ("job_title", "Tester"),
    ]);
    let saved = ["Short profile", "North", url, "Lab", "Tester"];
    verify(saved);
    save(&[("pronouns", "they"), ("private_profile", "1")]);
    verify(saved);
    save(&[("website_url", "")]);
    verify(["Short profile", "North", "", "Lab", "Tester"]);
    save(&[
        ("bio", ""),
        ("location", ""),
        ("company", ""),
        ("job_title", ""),
    ]);
    verify([""; 5]);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn profile_work_information_uses_visible_fields_and_reader_language() {
    use super::{
        deploy_keys::{api, auth_for},
        integration_commands::login,
    };
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let peer = auth_for(&db, "peer");
    let (_app, base) = serve(db.forge(), root.path());
    let jar = root.path().join("work.cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "owner", jar);
    let submit = |jar: &str, path: &str, body: &str| {
        let (status, response) = request(
            &base,
            path,
            &[
                "--cookie",
                jar,
                "--header",
                &format!("Origin: {base}"),
                "--header",
                "Accept: application/json",
                "--request",
                if path == PROFILE { "POST" } else { "PUT" },
                "--data",
                body,
            ],
        );
        assert_eq!(status, 200);
        let saved = serde_json::from_str::<Value>(&response).unwrap();
        assert!(saved.get("status").is_none());
    };
    let save = |path: &str, body: &str| submit(jar, path, body);
    let verify = |expected: Value, peer_expected: Value| {
        let me = api(&base, "/api/v4/user", &owner, "GET", None, 200);
        assert_eq!(me.get("work_information"), Some(&expected));
        let path = format!("/api/v4/users/{}", me["id"]);
        let own = api(&base, &path, &owner, "GET", None, 200);
        assert_eq!(own.get("work_information"), Some(&expected));
        assert_eq!(own["created_at"], me["created_at"]);
        let detail = api(&base, &path, &peer, "GET", None, 200);
        assert_eq!(detail["id"], me["id"]);
        assert_eq!(detail.get("work_information"), Some(&peer_expected));
        for key in [
            "email",
            "created_at",
            "preferred_language",
            "private_profile",
            "theme_id",
        ] {
            assert!(detail.get(key).is_none(), "{key}");
        }
        let list = api(
            &base,
            "/api/v4/users?username=owner",
            &peer,
            "GET",
            None,
            200,
        );
        assert_eq!(list[0]["id"], me["id"]);
        assert!(list[0].get("work_information").is_none());
    };
    verify(Value::Null, Value::Null);
    save(PROFILE, "_method=put&user[job_title]=Engineer");
    verify(json!("Engineer"), json!("Engineer"));
    save(PROFILE, "_method=put&user[company]=Lab+%26+Team");
    verify(
        json!("Engineer at Lab & Team"),
        json!("Engineer at Lab & Team"),
    );
    save("/-/profile/preferences", "user[preferred_language]=ru");
    verify(
        json!("Engineer в Lab & Team"),
        json!("Engineer at Lab & Team"),
    );
    save(
        PROFILE,
        "_method=put&user[bio]=Unrelated&user[private_profile]=1",
    );
    verify(
        json!("Engineer в Lab & Team"),
        json!("Engineer at Lab & Team"),
    );
    save("/-/profile/preferences", "user[preferred_language]=en");
    let reader = root.path().join("reader.cookies");
    let reader = reader.to_str().unwrap();
    login(&db, &base, "peer", reader);
    submit(
        reader,
        "/-/profile/preferences",
        "user[preferred_language]=ru",
    );
    let viewer = api(&base, "/api/v4/user", &peer, "GET", None, 200);
    assert_eq!(viewer["preferred_language"], "ru");
    verify(
        json!("Engineer at Lab & Team"),
        json!("Engineer в Lab & Team"),
    );
    save(PROFILE, "_method=put&user[job_title]=");
    verify(json!("Lab & Team"), json!("Lab & Team"));
    save(PROFILE, "_method=put&user[company]=");
    verify(Value::Null, Value::Null);
}
