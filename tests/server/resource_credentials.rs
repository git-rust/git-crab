use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    request, serve,
};
use chrono::{Days, Utc};
use serde_json::json;
use std::{io::Write, process::Command};

fn header(value: &str) -> tempfile::NamedTempFile {
    let mut file = tempfile::NamedTempFile::new().unwrap();
    writeln!(file, "{value}").unwrap();
    file
}

#[test]
#[ignore = "requires PostgreSQL, curl and Git"]
fn directory_exclude_humans_validates_grape_boolean_spellings() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let get = |flag: &str| {
        super::request_with_headers(
            &base,
            &format!("/api/v4/users?username=owner&per_page=1&page=1&exclude_humans={flag}"),
            &["--header", &format!("@{}", owner.path().display())],
            &root.path().join("directory.headers"),
        )
    };
    for flag in ["fAlSe", "invalid"] {
        let (status, _, body) = get(flag);
        assert_eq!(status, 400, "{flag}");
        let error = serde_json::from_str::<serde_json::Value>(&body).unwrap();
        assert_eq!(error, json!({"error": "exclude_humans is invalid"}));
    }
    for (flag, total) in [
        ("", "1"),
        ("0", "1"),
        ("False", "1"),
        ("off", "1"),
        ("1", "0"),
        ("TRUE", "0"),
        ("yes", "0"),
    ] {
        let (status, headers, body) = get(flag);
        assert_eq!(status, 200, "{flag}");
        assert_eq!(super::header_value(&headers, "x-total"), Some(total));
        let users = serde_json::from_str::<Vec<serde_json::Value>>(&body).unwrap();
        if total == "0" {
            assert!(users.is_empty());
        } else {
            assert_eq!(users.len(), 1);
            assert_eq!(users[0]["username"], "owner");
        }
    }
}

#[test]
#[ignore = "requires PostgreSQL, curl and Git"]
fn directory_excludes_humans_before_counting_and_paging() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let get = |q: &str| {
        let (status, headers, body) = super::request_with_headers(
            &base,
            &format!("/api/v4/users?{q}"),
            &["--header", &format!("@{}", owner.path().display())],
            &root.path().join("directory.headers"),
        );
        assert_eq!(status, 200);
        let total = super::header_value(&headers, "x-total")
            .unwrap()
            .parse::<usize>()
            .unwrap();
        let data = serde_json::from_str::<Vec<serde_json::Value>>(&body).unwrap();
        (total, data)
    };
    let ordinary = get("username=owner");
    assert_eq!(ordinary.0, 1);
    assert_eq!(ordinary.1[0]["username"], "owner");
    for flag in ["0", "false"] {
        assert_eq!(
            get(&format!("username=owner&exclude_humans={flag}")),
            ordinary
        );
    }
    for flag in ["1", "true"] {
        assert_eq!(
            get(&format!(
                "username=owner&exclude_humans={flag}&per_page=1&page=1"
            )),
            (0, vec![])
        );
    }
    api(
        &base,
        "/api/v4/users?exclude_humans=invalid",
        &owner,
        "GET",
        None,
        400,
    );

    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"directory","visibility":"private","initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}/access_tokens", project["id"]);
    let bot = api(
        &base,
        &path,
        &owner,
        "POST",
        Some(json!({
            "name":"Contributor", "scopes":["api"], "access_level":30,
            "expires_at":Utc::now().date_naive() + Days::new(7)
        })),
        201,
    )["user_id"]
        .as_i64()
        .unwrap();
    let all = get("order_by=id&sort=asc&per_page=1");
    assert_eq!(all.0, 2);
    assert_eq!(all.1, ordinary.1);
    let query = "exclude_humans=true&order_by=id&sort=asc&per_page=1";
    let first = get(query);
    assert_eq!(first.0, 1);
    assert_eq!(first.1.len(), 1);
    assert_eq!(first.1[0]["id"], bot);
    assert_eq!(get(&format!("{query}&page=2")), (1, vec![]));
}

#[test]
#[ignore = "requires PostgreSQL, curl and Git"]
fn merge_request_author_bot_flag_follows_the_author() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let owner = auth_for(&postgres, "owner");
    let (_app, base) = serve(postgres.forge(), root.path());
    let post = |path: &str, body| api(&base, path, &owner, "POST", Some(body), 201);
    let project = post(
        "/api/v4/projects",
        json!({"name":"reviews","visibility":"private","initialize_with_readme":true}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    let issued = post(
        &format!("{project}/access_tokens"),
        json!({
            "name":"Contributor", "scopes":["api"], "access_level":30,
            "expires_at":Utc::now().date_naive() + Days::new(7)
        }),
    );
    let bot = header(&format!(
        "PRIVATE-TOKEN: {}",
        issued["token"].as_str().unwrap()
    ));
    let reviews = format!("{project}/merge_requests");
    let mut expected = Vec::new();
    for (branch, author, reader, is_bot) in [
        ("automated", &bot, &owner, true),
        ("manual", &owner, &bot, false),
    ] {
        let account = api(&base, "/api/v4/user", author, "GET", None, 200);
        post(
            &format!("{project}/repository/files/{branch}"),
            json!({"branch":branch,"start_branch":"main","content":branch,"commit_message":"Add file"}),
        );
        let created = api(
            &base,
            &reviews,
            author,
            "POST",
            Some(json!({"title":branch,"source_branch":branch,"target_branch":"main"})),
            201,
        );
        let path = format!("{reviews}/{}", created["iid"]);
        assert_eq!(request(&base, &path, &[]).0, 404);
        let read = api(&base, &path, reader, "GET", None, 200);
        let updated = api(
            &base,
            &path,
            &owner,
            "PUT",
            Some(json!({"title":"Reviewed"})),
            200,
        );
        expected.push((created["id"].clone(), account["id"].clone(), is_bot));
        for response in [created, read, updated] {
            assert_eq!(response["author"]["id"], account["id"]);
            assert_eq!(response["author"]["bot"], is_bot);
            assert!(response["author"].get("email").is_none());
            assert!(response["author"].get("token").is_none());
        }
    }
    let listed = api(&base, &reviews, &owner, "GET", None, 200);
    let rows = listed.as_array().unwrap();
    for (id, author_id, is_bot) in expected {
        let row = rows.iter().find(|row| row["id"] == id).unwrap();
        assert_eq!(row["author"]["id"], author_id);
        assert_eq!(row["author"]["bot"].as_bool(), Some(is_bot));
    }
}

#[test]
#[ignore = "requires PostgreSQL, curl and Git"]
fn resource_credentials_follow_source_membership_and_revocation() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let owner = auth_for(&postgres, "owner");
    let stranger = auth_for(&postgres, "stranger");
    let (_app, base) = serve(postgres.forge(), root.path());
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"Group","path":"group","visibility":"private"})),
        201,
    );
    let group_id = group["id"].as_i64().unwrap();
    let create = |name, namespace| {
        api(
            &base,
            "/api/v4/projects",
            &owner,
            "POST",
            Some(json!({
                "name":name,"namespace_id":namespace,"initialize_with_readme":true,"visibility":"private"
            })),
            201,
        )
    };
    let first = create("first", Some(group_id));
    let sibling = create("sibling", Some(group_id));
    let outside = create("outside", None);
    let project = |row: &serde_json::Value| format!("/api/v4/projects/{}", row["id"]);
    let expires = (Utc::now().date_naive() + Days::new(7)).to_string();
    for (scope, group_token) in [
        (project(&first), false),
        (format!("/api/v4/groups/{group_id}"), true),
    ] {
        let tokens = format!("{scope}/access_tokens");
        let input =
            json!({"name":"Reporter","scopes":["api"],"access_level":20,"expires_at":expires});
        api(&base, &tokens, &stranger, "POST", Some(input.clone()), 404);
        let issued = api(&base, &tokens, &owner, "POST", Some(input), 201);
        let secret = issued["token"].as_str().unwrap();
        let bot = header(&format!("PRIVATE-TOKEN: {secret}"));
        assert_eq!(
            api(&base, "/api/v4/user", &bot, "GET", None, 200)["bot"],
            true
        );
        api(&base, &project(&first), &bot, "GET", None, 200);
        api(
            &base,
            &project(&sibling),
            &bot,
            "GET",
            None,
            if group_token { 200 } else { 404 },
        );
        api(&base, &project(&outside), &bot, "GET", None, 404);
        let id = issued["id"].as_i64().unwrap();
        assert!(
            api(&base, &format!("{tokens}/{id}"), &owner, "GET", None, 200)
                .get("token")
                .is_none()
        );
        let rotated = api(
            &base,
            &format!("{tokens}/{id}/rotate"),
            &owner,
            "POST",
            None,
            200,
        );
        assert_eq!(rotated["user_id"], issued["user_id"]);
        api(&base, "/api/v4/user", &bot, "GET", None, 401);
        let replacement = header(&format!(
            "PRIVATE-TOKEN: {}",
            rotated["token"].as_str().unwrap()
        ));
        api(&base, &project(&first), &replacement, "GET", None, 200);
        api(
            &base,
            &format!("{tokens}/{}", rotated["id"]),
            &owner,
            "DELETE",
            None,
            204,
        );
        api(&base, "/api/v4/user", &replacement, "GET", None, 401);

        let deploy = format!("{scope}/deploy_tokens");
        let issued = api(
            &base,
            &deploy,
            &owner,
            "POST",
            Some(json!({"name":"Deploy","scopes":["read_repository"]})),
            201,
        );
        let username = issued["username"].as_str().unwrap();
        let token = issued["token"].as_str().unwrap();
        let auth = header(&format!("PRIVATE-TOKEN: {token}"));
        api(&base, "/api/v4/user", &auth, "GET", None, 401);
        let git = |row: &serde_json::Value| {
            let url = format!(
                "{}/{}.git",
                base,
                row["path_with_namespace"].as_str().unwrap()
            );
            // Supply test credentials through process configuration so no error logs include the secret.
            use base64::{Engine as _, engine::general_purpose::STANDARD};
            let credentials = STANDARD.encode(format!("{username}:{token}"));
            Command::new("git")
                .env("GIT_TERMINAL_PROMPT", "0")
                .env("GIT_CONFIG_COUNT", "1")
                .env("GIT_CONFIG_KEY_0", "http.extraHeader")
                .env(
                    "GIT_CONFIG_VALUE_0",
                    format!("Authorization: Basic {credentials}"),
                )
                .args(["ls-remote", &url, "HEAD"])
                .output()
                .unwrap()
                .status
                .success()
        };
        assert!(git(&first));
        assert_eq!(git(&sibling), group_token);
        assert!(!git(&outside));
        api(
            &base,
            &format!("{deploy}/{}", issued["id"]),
            &owner,
            "DELETE",
            None,
            204,
        );
        assert!(!git(&first));
    }
}

#[test]
#[ignore = "requires PostgreSQL and curl"]
fn oauth_exchange_checks_redirect_and_revokes_refresh_with_access() {
    use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
    use sha2::{Digest, Sha256};
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let actor = auth_for(&postgres, "owner");
    checked(postgres.forge().args(["grant-instance-admin", "owner"]));
    let (_app, base) = serve(postgres.forge(), root.path());
    let callback = "http://127.0.0.1:39101/oauth/callback";
    let client = api(
        &base,
        "/api/v4/applications",
        &actor,
        "POST",
        Some(
            json!({"name":"Client","redirect_uri":callback,"scopes":"read_user","confidential":true}),
        ),
        201,
    );
    let client_id = client["application_id"].as_str().unwrap();
    let secret = client["secret"].as_str().unwrap();
    let verifier = "o".repeat(50);
    let challenge = URL_SAFE_NO_PAD.encode(Sha256::digest(verifier.as_bytes()));
    // Seed a grant from the authorization half to exercise the protocol's atomic exchange.
    let code = "one-use-test-code";
    let hashed = format!("{:x}", Sha256::digest(code.as_bytes()));
    let id = client["id"].as_i64().unwrap();
    checked(Command::new("psql").args(["-Xq",postgres.dsn.as_str(),"-v","ON_ERROR_STOP=1","-c",&format!(
        "INSERT INTO oauth_authorization_codes(digest,application_id,username,redirect_uri,scopes,challenge)\
         VALUES (decode('{hashed}','hex'),{id},'owner','{callback}',ARRAY['read_user'],'{challenge}')"
    )]));
    let form = |url: &str, fields: &[(&str, &str)]| {
        let encoded: String = url::form_urlencoded::Serializer::new(String::new())
            .extend_pairs(fields)
            .finish();
        request(
            &base,
            url,
            &[
                "-X",
                "POST",
                "-H",
                "Content-Type: application/x-www-form-urlencoded",
                "--data",
                &encoded,
            ],
        )
    };
    let exchange = |redirect: &str, proof: &str| {
        form(
            "/oauth/token",
            &[
                ("client_id", client_id),
                ("client_secret", secret),
                ("grant_type", "authorization_code"),
                ("code", code),
                ("redirect_uri", redirect),
                ("code_verifier", proof),
            ],
        )
    };
    assert_eq!(
        exchange("https://example.invalid/another", &verifier).0,
        400
    );
    assert_eq!(exchange(callback, &"x".repeat(50)).0, 400);
    let (status, response) = exchange(callback, &verifier);
    assert_eq!(status, 200);
    let response: serde_json::Value = serde_json::from_str(&response).unwrap();
    assert_eq!(exchange(callback, &verifier).0, 400);
    let access = response["access_token"].as_str().unwrap();
    let refresh = response["refresh_token"].as_str().unwrap();
    let bearer = header(&format!("Authorization: Bearer {access}"));
    let profile = api(&base, "/api/v4/user", &bearer, "GET", None, 200);
    let preferences = "/api/v4/user/preferences";
    let before = api(&base, preferences, &bearer, "GET", None, 200);
    assert_eq!(before["user_id"], profile["id"]);
    assert_eq!(before["show_whitespace_in_diffs"], true);
    api(
        &base,
        preferences,
        &bearer,
        "PUT",
        Some(json!({"show_whitespace_in_diffs":false})),
        403,
    );
    assert_eq!(api(&base, preferences, &bearer, "GET", None, 200), before);
    api(&base, "/api/v4/projects", &bearer, "GET", None, 403);
    assert_eq!(
        form(
            "/oauth/revoke",
            &[
                ("client_id", client_id),
                ("client_secret", secret),
                ("token", access)
            ]
        )
        .0,
        200
    );
    api(&base, "/api/v4/user", &bearer, "GET", None, 401);
    api(&base, preferences, &bearer, "GET", None, 401);
    assert_eq!(
        form(
            "/oauth/token",
            &[
                ("client_id", client_id),
                ("client_secret", secret),
                ("grant_type", "refresh_token"),
                ("refresh_token", refresh)
            ]
        )
        .0,
        400
    );
}
