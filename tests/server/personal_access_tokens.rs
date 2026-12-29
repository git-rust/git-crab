use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{Days, Utc};
use serde_json::{Value, json};
use std::{fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_user_returns_account_creation_time_in_utc_milliseconds() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = super::GitAccount::create(&db, root.path(), &base, "owner");
    let peer = super::GitAccount::create(&db, root.path(), &base, "peer");
    checked(Command::new("psql").args([
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        db.dsn.as_str(),
        "-c",
        "UPDATE accounts SET created_at=TIMESTAMPTZ '2024-01-02 03:04:05.123987+02' WHERE username='owner';
         UPDATE accounts SET created_at=TIMESTAMPTZ '2023-04-05 06:07:08Z' WHERE username='peer'",
    ]));
    let owner = super::Api::new(&base, &owner);
    let peer = super::Api::new(&base, &peer);
    let user = owner.get("/api/v4/user");
    assert_eq!(user["created_at"], "2024-01-02T01:04:05.123Z");
    assert_eq!(
        peer.get("/api/v4/user")["created_at"],
        "2023-04-05T06:07:08.000Z"
    );
    assert_eq!(owner.get("/api/v4/user")["created_at"], user["created_at"]);

    let directory = peer.get("/api/v4/users?username=owner");
    assert_eq!(directory[0]["id"], user["id"]);
    assert!(directory[0].get("created_at").is_none());
    let visible = peer.get(&format!("/api/v4/users/{}", user["id"]));
    assert_eq!(visible["username"], "owner");
    let (status, body) = request(
        &base,
        "/api/v4/user",
        &["--header", "PRIVATE-TOKEN: invalid-synthetic-token"],
    );
    assert_eq!(status, 401);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap(),
        json!({"message":"401 Unauthorized"})
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn current_user_rejects_missing_and_unknown_tokens_like_ce() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = super::GitAccount::create(&db, root.path(), &base, "owner");
    let current = |options: &[&str]| {
        let (status, body) = request(&base, "/api/v4/user", options);
        (status, serde_json::from_str::<Value>(&body).unwrap())
    };
    let (status, user) = current(&["--header", &owner.private]);
    assert_eq!(status, 200);
    assert_eq!(user["username"], "owner");

    // GitLab CE 19.6.2 returns the same JSON for both guest requests.
    let denied = (401, json!({"message":"401 Unauthorized"}));
    assert_eq!(
        [
            current(&[]),
            current(&["--header", "PRIVATE-TOKEN: invalid-synthetic-token"]),
        ],
        [denied.clone(), denied]
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn granular_repository_tags_preserve_the_selected_project_on_rotation() {
    use super::{
        deploy_keys::{api, auth_for},
        integration_commands::login,
    };
    use sha2::{Digest, Sha256};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "owner");
    let (_app, base) = serve(db.forge(), root.path());
    let post = |path: &str, value| api(&base, path, &owner, "POST", Some(value), 201);
    let project = |name: &str| {
        post(
            "/api/v4/projects",
            json!({"name":name,"visibility":"private","initialize_with_readme":true}),
        )["id"]
            .as_i64()
            .unwrap()
    };
    let selected = project("selected");
    let other = project("other");
    let repo = format!("/api/v4/projects/{selected}/repository");
    let tags = format!("{repo}/tags");
    post(&tags, json!({"tag_name":"v1","ref":"main"}));
    let jar = root.path().join("cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "owner", jar);
    let graphql = |query: &str, variables: Value| {
        let (status, body) = request(
            &base,
            "/api/graphql",
            &[
                "--cookie",
                jar,
                "-H",
                &format!("Origin: {base}"),
                "--json",
                &json!({"query":query,"variables":variables}).to_string(),
            ],
        );
        assert_eq!(status, 200);
        let mut reply: Value = serde_json::from_str(&body).unwrap();
        assert!(reply["errors"].is_null(), "{}", reply["errors"]);
        reply["data"].take()
    };
    let mut catalog = graphql(
        "query getAccessTokenPermissions { accessTokenPermissions { name action description category
            categoryName resource resourceName resourceDescription boundaries } }", json!({}));
    // CE 19.6.2, 1d622aeef06. Compare all fields of these nine permissions using
    // the E8 canonical JSON order. E8 separately checks the complete catalog.
    let rows = catalog["accessTokenPermissions"].as_array_mut().unwrap();
    assert!(rows.iter().all(|row| row["name"] != "read_tag"));
    rows.retain(|row| {
        matches!(
            row["name"].as_str().unwrap(),
            "download_code"
                | "push_code"
                | "read_branch"
                | "read_group"
                | "read_metadata"
                | "read_project"
                | "read_repository"
                | "read_repository_tag"
                | "read_user"
        )
    });
    rows.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
    for row in rows.iter_mut() {
        row.sort_all_objects();
    }
    assert_eq!(
        format!("{:x}", Sha256::digest(serde_json::to_vec(rows).unwrap())),
        "f1c241c20d86991340dc3912e4484bdb5a1ab4e2715f693316e5534a2c3d62bf"
    );
    let issue = |name: &str, permission: &str| {
        graphql(
            "mutation create($input: PersonalAccessTokenCreateInput!) {
                personalAccessTokenCreate(input:$input) { token errors }
            }",
            json!({"input":{"name":name,"granularScopes":[{
                "access":"SELECTED_MEMBERSHIPS","resourceIds":[format!("gid://gitlab/Project/{selected}")],
                "permissions":[permission]
            }]}}),
        )["personalAccessTokenCreate"].take()
    };
    let invalid = issue("tags", "read_tag");
    assert!(invalid["token"].is_null());
    assert_eq!(
        invalid["errors"],
        json!(["Invalid granular token permissions for this boundary"])
    );
    let credential = |result: Value| {
        assert_eq!(result["errors"], json!([]));
        let file = tempfile::NamedTempFile::new().unwrap();
        fs::write(
            file.path(),
            format!("PRIVATE-TOKEN: {}\n", result["token"].as_str().unwrap()),
        )
        .unwrap();
        file
    };
    let check = |auth: &tempfile::NamedTempFile| {
        let get = |path: &str, status| api(&base, path, auth, "GET", None, status);
        assert_eq!(get(&tags, 200)[0]["name"], "v1");
        get(&format!("/api/v4/projects/{other}/repository/tags"), 403);
        get(&format!("{repo}/branches"), 403);
        api(&base, &format!("{tags}/v1"), auth, "DELETE", None, 403);
        assert_eq!(get(&format!("{tags}/v1"), 200)["name"], "v1");
    };
    let token = credential(issue("tags", "read_repository_tag"));
    check(&token);
    let report = format!("{repo}/health?generate=true");
    api(&base, &report, &token, "GET", None, 403);
    // Simulate a grant persisted before the permission was renamed.
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            db.dsn.as_str(),
            "-c",
            statement,
        ]))
    };
    assert_eq!(
        sql("UPDATE personal_access_tokens SET granular_scopes =
                jsonb_set(granular_scopes,'{0,permissions,0}',to_jsonb('read_tag'::text))
             WHERE username='owner' AND name='tags'
             RETURNING granular_scopes #>> '{0,permissions,0}'"),
        b"read_tag\n"
    );
    check(&token);
    let user = api(&base, "/api/v4/user", &owner, "GET", None, 200);
    let profile = graphql(
        include_str!("../profile_personal_access_tokens.graphql"),
        json!({"id":format!("gid://gitlab/User/{}",user["id"]),"first":10}),
    );
    let legacy = &profile["user"]["personalAccessTokens"]["nodes"][0];
    assert_eq!(
        legacy["scopes"][0]["permissions"][0]["name"],
        "read_repository_tag"
    );
    let mut rotated = graphql(
        "mutation rotate($id: PersonalAccessTokenID!) {
            personalAccessTokenRotate(input:{id:$id}) { token errors }
        }",
        json!({"id":legacy["id"]}),
    );
    api(&base, &tags, &token, "GET", None, 401);
    check(&credential(rotated["personalAccessTokenRotate"].take()));
    assert_eq!(
        sql(
            "SELECT granular_scopes #>> '{0,permissions,0}' FROM personal_access_tokens
             WHERE username='owner' AND name='tags' AND revoked_at IS NULL"
        ),
        b"read_repository_tag\n"
    );

    let health = credential(issue("health", "read_repository_health"));
    api(&base, &tags, &health, "GET", None, 403);
    api(&base, &report, &health, "GET", None, 200);
    api(
        &base,
        &format!("/api/v4/projects/{other}/repository/health"),
        &health,
        "GET",
        None,
        403,
    );
}

// The original GitLab FOSS 1d622ae personal access token statistics request.
const STATISTICS: &str = r#"
query getUserPersonalAccessTokenStatistics($id: UserID, $expiresBefore: Date) {
  user(id: $id) {
    id
    active: personalAccessTokens(state: ACTIVE) {
      count
    }
    expiringSoon: personalAccessTokens(state: ACTIVE, expiresBefore: $expiresBefore) {
      count
    }
    revoked: personalAccessTokens(revoked: true) {
      count
    }
    expired: personalAccessTokens(state: INACTIVE, revoked: false) {
      count
    }
  }
}
"#;

// Table projection of GitLab FOSS 1d622ae (MIT),
// app/assets/javascripts/personal_access_tokens/graphql/get_user_personal_access_tokens.query.graphql.
const TOKEN_PAGE: &str = r#"
query getUserPersonalAccessTokens(
  $id: UserID
  $first: Int
  $last: Int
  $before: String
  $after: String
  $sort: AccessTokenSort
  $state: AccessTokenState
  $search: String
  $expiresAfter: Date
  $createdBefore: Time
  $createdAfter: Time
  $lastUsedBefore: Time
  $lastUsedAfter: Time
) {
  user(id: $id) {
    id
    personalAccessTokens(
      first: $first
      last: $last
      before: $before
      after: $after
      sort: $sort
      state: $state
      search: $search
      expiresAfter: $expiresAfter
      createdBefore: $createdBefore
      createdAfter: $createdAfter
      lastUsedBefore: $lastUsedBefore
      lastUsedAfter: $lastUsedAfter
    ) {
      nodes {
        id
        name
        description
        revoked
        active
        expiresAt
        createdAt
        lastUsedAt
        granular
        sudo
        scopes {
          __typename
          ... on AccessTokenLegacyScope {
            value
          }
        }
      }
      pageInfo {
        hasNextPage
        hasPreviousPage
        startCursor
        endCursor
      }
    }
  }
}
"#;

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn profile_tokens_filter_count_and_paginate() {
    let root = tempfile::Builder::new()
        .prefix("profile-token-statistics-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |username: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", username]))).unwrap();
        let file = root.path().join(username);
        fs::write(&file, format!("PRIVATE-TOKEN: {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let peer = credential("peer");
    checked(Command::new("psql").args([
        "--no-psqlrc",
        "--set=ON_ERROR_STOP=1",
        "--dbname",
        postgres.dsn.as_str(),
        "--command",
        "INSERT INTO personal_access_tokens(username,name,digest,scopes,expires_at,revoked_at)
         SELECT username, label, decode(repeat(fixture_digest,32),'hex'), ARRAY['read_api'],
             (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date + days,
             CASE WHEN revoked THEN CURRENT_TIMESTAMP END
         FROM (VALUES
             ('owner','soon','10',3,false),
             ('owner','other soon','70',3,false),
             ('owner','at cutoff','20',7,false),
             ('owner','later','30',30,false),
             ('owner','expired today','40',0,false),
             ('owner','expired and revoked','50',-2,true),
             ('peer','peer token','60',10,false)
         ) AS fixtures(username,label,fixture_digest,days,revoked);
         UPDATE personal_access_tokens
         SET description=CASE WHEN name='soon' THEN '' ELSE 'Existing description' END,
             created_at=CASE WHEN name='soon' THEN TIMESTAMPTZ '2024-01-01T10:00:00Z'
                             ELSE TIMESTAMPTZ '2024-01-02T10:00:00Z' END,
             last_used_at=CASE WHEN name='soon' THEN TIMESTAMPTZ '2024-01-03T10:00:00Z'
                               ELSE TIMESTAMPTZ '2024-01-04T10:00:00Z' END
         WHERE username='owner' AND name IN ('soon','other soon')",
    ]));
    let (_app, base) = serve(postgres.forge(), root.path());
    let (status, body) = request(&base, "/api/v4/user", &["--header", &owner]);
    assert_eq!(status, 200);
    let account: Value = serde_json::from_str(&body).unwrap();
    let id = format!("gid://gitlab/User/{}", account["id"]);
    let expires_before = Utc::now().date_naive() + Days::new(7);
    let graphql = |credential: Option<&str>, query: &str, variables: Value| -> Value {
        let payload = json!({"query": query, "variables": variables}).to_string();
        let mut options = vec!["--json", payload.as_str()];
        if let Some(credential) = credential {
            options.extend(["--header", credential]);
        }
        let (status, body) = request(&base, "/api/graphql", &options);
        assert_eq!(status, 200);
        serde_json::from_str(&body).unwrap()
    };
    let fetch = |credential: Option<&str>, target: &str| {
        graphql(
            credential,
            STATISTICS,
            json!({"id": target, "expiresBefore": expires_before}),
        )
    };
    assert_eq!(
        fetch(Some(&owner), &id),
        json!({"data":{"user":{
            "id":id,"active":{"count":4},"expiringSoon":{"count":2},
            "revoked":{"count":1},"expired":{"count":1}
        }}})
    );
    assert_eq!(
        fetch(Some(&peer), &id),
        json!({"data":{"user":{
            "id":id,"active":null,"expiringSoon":null,"revoked":null,"expired":null
        }}})
    );
    assert_eq!(
        fetch(Some(&owner), "gid://gitlab/User/9223372036854775807"),
        json!({"data":{"user":null}})
    );
    let anonymous = fetch(None, &id);
    assert_eq!(anonymous["data"], json!({"user":null}));
    assert_eq!(anonymous["errors"][0]["path"], json!(["user"]));

    let page = |credential, arguments: Value| {
        let mut variables = json!({"id": id, "state": "ACTIVE", "sort": "EXPIRES_ASC"});
        variables
            .as_object_mut()
            .unwrap()
            .extend(arguments.as_object().unwrap().clone());
        let response = graphql(Some(credential), TOKEN_PAGE, variables);
        assert!(response["errors"].is_null(), "{response}");
        response["data"]["user"]["personalAccessTokens"].clone()
    };
    let list = |credential, sort, state, search, first| {
        page(
            credential,
            json!({"sort": sort, "state": state, "search": search, "first": first}),
        )
    };
    let ascending = list(&owner, "EXPIRES_ASC", "ACTIVE", "SOON", 2);
    let nodes = ascending["nodes"].as_array().unwrap();
    assert_eq!(nodes.len(), 2);
    assert_eq!(
        nodes[0],
        json!({
            "id": "gid://gitlab/PersonalAccessToken/1",
            "name": "soon",
            "description": "",
            "revoked": false,
            "active": true,
            "expiresAt": Utc::now().date_naive() + Days::new(3),
            "createdAt": "2024-01-01T10:00:00Z",
            "lastUsedAt": "2024-01-03T10:00:00Z",
            "granular": false,
            "sudo": false,
            "scopes": [{"__typename": "AccessTokenLegacyScope", "value": "read_api"}],
        })
    );
    assert_eq!(nodes[1]["name"], "other soon");
    assert_eq!(nodes[1]["description"], "Existing description");
    let descending = list(&owner, "EXPIRES_DESC", "ACTIVE", "soon", 1);
    assert_eq!(descending["nodes"], json!([nodes[1]]));
    let expiry = Utc::now().date_naive() + Days::new(3);
    let expiry_cursor =
        |id| URL_SAFE_NO_PAD.encode(format!(r#"{{"expires_at":"{expiry}","id":"{id}"}}"#));
    assert_eq!(
        descending["pageInfo"],
        json!({"hasNextPage":true,"hasPreviousPage":false,
            "startCursor":expiry_cursor(2),"endCursor":expiry_cursor(2)})
    );
    let next = page(
        &owner,
        json!({
            "sort":"EXPIRES_DESC","search":"soon","first":1,
            "after":descending["pageInfo"]["endCursor"]
        }),
    );
    assert_eq!(next["nodes"], json!([nodes[0]]));
    assert_eq!(
        next["pageInfo"],
        json!({"hasNextPage":false,"hasPreviousPage":true,
            "startCursor":expiry_cursor(1),"endCursor":expiry_cursor(1)})
    );
    let previous = page(
        &owner,
        json!({
            "sort":"EXPIRES_DESC","search":"soon","last":1,
            "before":next["pageInfo"]["startCursor"]
        }),
    );
    assert_eq!(previous, descending);
    let beyond_end = page(
        &owner,
        json!({
            "sort":"EXPIRES_DESC","search":"soon","first":1,
            "after":next["pageInfo"]["endCursor"]
        }),
    );
    assert_eq!(
        beyond_end,
        json!({"nodes":[],"pageInfo":{"hasNextPage":false,"hasPreviousPage":true,
            "startCursor":null,"endCursor":null}})
    );
    let expiry_lower_bound = page(&owner, json!({"expiresAfter":expires_before}));
    assert_eq!(expiry_lower_bound["nodes"][0]["name"], "at cutoff");
    assert_eq!(expiry_lower_bound["nodes"].as_array().unwrap().len(), 2);

    let created = page(
        &owner,
        json!({
            "createdBefore":"2024-01-01T10:00:00Z","createdAfter":"2024-01-01T10:00:00Z"
        }),
    );
    assert_eq!(created["nodes"], json!([nodes[0]]));
    let used = page(
        &owner,
        json!({
            "lastUsedBefore":"2024-01-04T10:00:00Z","lastUsedAfter":"2024-01-04T10:00:00Z"
        }),
    );
    assert_eq!(used["nodes"], json!([nodes[1]]));
    let date_picker_filters = page(
        &owner,
        json!({
            "createdAfter":"2024-01-02","createdBefore":"2024-01-03",
            "lastUsedAfter":"2024-01-04","lastUsedBefore":"2024-01-05"
        }),
    );
    assert_eq!(date_picker_filters["nodes"], json!([nodes[1]]));
    let revoked = list(&owner, "EXPIRES_ASC", "INACTIVE", "revoked", 10);
    assert_eq!(revoked["nodes"][0]["active"], false);
    assert_eq!(revoked["nodes"][0]["revoked"], true);
    assert_eq!(list(&peer, "EXPIRES_ASC", "ACTIVE", "soon", 1), Value::Null);
    assert_eq!(
        list(&owner, "EXPIRES_ASC", "ACTIVE", "not present", 1)["nodes"],
        json!([])
    );

    let (status, body) = request(
        &base,
        "/api/v4/personal_access_tokens?state=active&sort=expires_asc",
        &["--header", &owner],
    );
    assert_eq!(status, 200);
    let tokens: Vec<Value> = serde_json::from_str(&body).unwrap();
    assert_eq!(
        tokens
            .iter()
            .map(|token| &token["name"])
            .collect::<Vec<_>>(),
        ["soon", "other soon", "at cutoff", "later"]
    );

    checked(Command::new("psql").args([
        "--no-psqlrc",
        "--set=ON_ERROR_STOP=1",
        "--dbname",
        postgres.dsn.as_str(),
        "--command",
        "INSERT INTO personal_access_tokens(username,name,digest,scopes,expires_at,created_at,last_used_at)
         SELECT 'owner', label, decode(repeat(fixture_digest,32),'hex'), ARRAY['read_api'],
             (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date + days,
             TIMESTAMPTZ '2024-01-02T10:00:00Z' + make_interval(secs => seconds),
             CASE WHEN used THEN TIMESTAMPTZ '2024-01-03T10:00:00.100100Z' END
         FROM (VALUES
             ('fixture-sort-zulu','11',3,0.1001,true),
             ('fixture-sort-Alpha','12',10,0.1001,false),
             ('fixture-sort-alpha','13',7,0.1002,true),
             ('fixture-sort-Alpha','14',1,0.1,false)
         ) AS fixtures(label,fixture_digest,days,seconds,used)",
    ]));
    let names = |connection: &Value| {
        connection["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|node| node["name"].as_str().unwrap().to_owned())
            .collect::<Vec<_>>()
    };
    for (sort, first_names, second_names) in [
        (
            "NAME_ASC",
            ["fixture-sort-Alpha", "fixture-sort-Alpha"],
            ["fixture-sort-alpha", "fixture-sort-zulu"],
        ),
        (
            "NAME_DESC",
            ["fixture-sort-zulu", "fixture-sort-alpha"],
            ["fixture-sort-Alpha", "fixture-sort-Alpha"],
        ),
    ] {
        let first = list(&owner, sort, "ACTIVE", "FIXTURE-SORT-", 2);
        let second = page(
            &owner,
            json!({"sort":sort,"search":"fixture-sort-","first":2,
                   "after":first["pageInfo"]["endCursor"]}),
        );
        assert_eq!(names(&first), first_names);
        assert_eq!(names(&second), second_names);
        assert_eq!(first["pageInfo"]["hasNextPage"], true);
        assert_eq!(second["pageInfo"]["hasNextPage"], false);
        assert_eq!(
            page(
                &owner,
                json!({"sort":sort,"search":"fixture-sort-","last":2,
                       "before":second["pageInfo"]["startCursor"]}),
            ),
            first
        );
        let ties = if sort == "NAME_ASC" { &first } else { &second };
        let row_id = |index: usize| {
            ties["nodes"][index]["id"]
                .as_str()
                .unwrap()
                .rsplit('/')
                .next()
                .unwrap()
                .parse::<i64>()
                .unwrap()
        };
        assert_eq!(row_id(0) < row_id(1), sort == "NAME_ASC");
        assert_eq!(
            ties["pageInfo"]["endCursor"],
            URL_SAFE_NO_PAD.encode(format!(
                r#"{{"name":"fixture-sort-Alpha","id":"{}"}}"#,
                row_id(1),
            ))
        );
    }
    let one = list(&owner, "NAME_ASC", "ACTIVE", "fixture-sort-", 1);
    let next_tie = page(
        &owner,
        json!({"sort":"NAME_ASC","search":"fixture-sort-","first":1,
               "after":one["pageInfo"]["endCursor"]}),
    );
    assert_eq!(names(&next_tie), ["fixture-sort-Alpha"]);
    assert_ne!(one["nodes"][0]["id"], next_tie["nodes"][0]["id"]);
    assert_eq!(
        list(&peer, "NAME_ASC", "ACTIVE", "fixture-sort-", 2),
        Value::Null
    );
    let wrong_order = graphql(
        Some(&owner),
        TOKEN_PAGE,
        json!({"id":id,"sort":"NAME_ASC","first":2,"after":expiry_cursor(1)}),
    );
    assert_eq!(
        wrong_order["errors"][0]["message"],
        "Please provide a valid cursor"
    );

    for (sort, first_names, second_names) in [
        (
            "CREATED_ASC",
            ["fixture-sort-Alpha", "fixture-sort-zulu"],
            ["fixture-sort-Alpha", "fixture-sort-alpha"],
        ),
        (
            "CREATED_DESC",
            ["fixture-sort-alpha", "fixture-sort-Alpha"],
            ["fixture-sort-zulu", "fixture-sort-Alpha"],
        ),
    ] {
        let first = list(&owner, sort, "ACTIVE", "fixture-sort-", 2);
        let boundary_id = first["nodes"][1]["id"]
            .as_str()
            .unwrap()
            .rsplit('/')
            .next()
            .unwrap();
        let stock_cursor = URL_SAFE_NO_PAD.encode(format!(
            r#"{{"created_at":"2024-01-02 10:00:00.100100000 +0000","id":"{boundary_id}"}}"#,
        ));
        assert_eq!(first["pageInfo"]["endCursor"], stock_cursor);
        let second = page(
            &owner,
            json!({"sort":sort,"search":"fixture-sort-","first":2,"after":stock_cursor}),
        );
        assert_eq!(names(&first), first_names);
        assert_eq!(names(&second), second_names);
        assert_eq!(first["pageInfo"]["hasNextPage"], true);
        assert_eq!(second["pageInfo"]["hasNextPage"], false);
        assert_eq!(
            page(
                &owner,
                json!({"sort":sort,"search":"fixture-sort-","last":2,
                       "before":second["pageInfo"]["startCursor"]}),
            ),
            first
        );
        assert_eq!(list(&peer, sort, "ACTIVE", "fixture-sort-", 2), Value::Null);
    }

    let by_expiry = list(&owner, "EXPIRES_ASC", "ACTIVE", "fixture-sort-", 4);
    let [last_unused, first_used, last_used, first_unused] =
        by_expiry["nodes"].as_array().unwrap().as_slice()
    else {
        panic!("expected four seeded tokens");
    };
    let ascending =
        [first_used, last_used, first_unused, last_unused].map(|node| node["id"].clone());
    let mut descending = ascending.clone();
    descending.reverse();
    for (sort, expected_ids) in [("LAST_USED_ASC", ascending), ("LAST_USED_DESC", descending)] {
        let mut current = list(&owner, sort, "ACTIVE", "fixture-sort-", 1);
        for (index, expected_id) in expected_ids.iter().enumerate() {
            let node = &current["nodes"][0];
            assert_eq!(&node["id"], expected_id);
            let used = (index < 2) == (sort == "LAST_USED_ASC");
            let time = used.then_some("2024-01-03 10:00:00.100100000 +0000");
            let id = node["id"].as_str().unwrap().rsplit('/').next().unwrap();
            let cursor = URL_SAFE_NO_PAD.encode(format!(
                r#"{{"last_used_at":{},"id":"{id}"}}"#,
                serde_json::to_string(&time).unwrap(),
            ));
            assert_eq!(current["pageInfo"]["endCursor"], cursor);
            assert_eq!(node["lastUsedAt"].is_string(), used);
            assert_eq!(current["pageInfo"]["hasPreviousPage"], index > 0);
            let has_next = index + 1 < expected_ids.len();
            assert_eq!(current["pageInfo"]["hasNextPage"], has_next);
            if has_next {
                let next = page(
                    &owner,
                    json!({"sort":sort,"search":"fixture-sort-","first":1,"after":cursor}),
                );
                let back = page(
                    &owner,
                    json!({"sort":sort,"search":"fixture-sort-","last":1,
                           "before":next["pageInfo"]["startCursor"]}),
                );
                assert_eq!(back, current);
                current = next;
            }
        }
        assert_eq!(list(&peer, sort, "ACTIVE", "fixture-sort-", 1), Value::Null);
    }
    let missing_sort_value = graphql(
        Some(&owner),
        TOKEN_PAGE,
        json!({"id":id,"sort":"LAST_USED_ASC","first":1,
               "after":URL_SAFE_NO_PAD.encode(r#"{"id":"1"}"#)}),
    );
    assert_eq!(
        missing_sort_value["errors"][0]["message"],
        "Please provide a valid cursor"
    );

    checked(postgres.forge().args(["grant-instance-admin", "owner"]));
    let create = format!("/api/v4/users/{}/personal_access_tokens", account["id"]);
    for (name, description) in [
        ("description omitted", None),
        ("description blank", Some("")),
        ("description set", Some("Saved from the form")),
    ] {
        let mut input = json!({"name": name, "scopes": ["read_api", "read_repository"]});
        if let Some(description) = description {
            input["description"] = json!(description);
        }
        let (status, body) = request(
            &base,
            &create,
            &["--header", &owner, "--json", &input.to_string()],
        );
        assert_eq!(status, 201);
        let created: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(created["description"], json!(description));
        let result = page(&owner, json!({"search": name}));
        let rows = result["nodes"].as_array().unwrap();
        assert_eq!(rows.len(), 1);
        let node = &rows[0];
        let created_at =
            chrono::DateTime::parse_from_rfc3339(created["created_at"].as_str().unwrap())
                .unwrap()
                .to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        assert_eq!(node["name"], name);
        assert_eq!(node["description"], json!(description));
        assert_eq!(node["createdAt"], created_at);
        assert!(node["lastUsedAt"].is_null());
        assert_eq!(
            node["scopes"],
            json!([
                {"__typename": "AccessTokenLegacyScope", "value": "read_api"},
                {"__typename": "AccessTokenLegacyScope", "value": "read_repository"}
            ])
        );
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn self_inspection_distinguishes_revoked_and_unknown_personal_tokens() {
    let root = tempfile::tempdir().expect("temporary root");
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let admin = super::GitAccount::create(&db, root.path(), &base, "admin");
    let user = super::GitAccount::create(&db, root.path(), &base, "member");
    checked(db.forge().args(["grant-instance-admin", "admin"]));
    let id = super::Api::new(&base, &user).get("/api/v4/user")["id"].clone();
    let token = super::Api::new(&base, &admin).post(
        &format!("/api/v4/users/{id}/personal_access_tokens"),
        json!({"name":"revoke-self","scopes":["api"]}),
    );
    let secret = token["token"].as_str().expect("created token");
    let path = "/api/v4/personal_access_tokens/self";
    let header = format!("PRIVATE-TOKEN: {secret}");
    let read = |auth: &str, status| {
        let (actual, body) = request(&base, path, &["--header", auth]);
        assert_eq!(actual, status);
        serde_json::from_str::<Value>(&body).expect("token response")
    };
    assert_eq!(read(&header, 200)["id"], token["id"]);
    assert_eq!(
        request(&base, path, &["--header", &header, "-X", "DELETE"]).0,
        204
    );
    let revoked = json!({
        "error":"invalid_token",
        "error_description":"Token was revoked. You have to re-authorize from the user."
    });
    assert_eq!(read(&header, 401), revoked);
    assert_eq!(
        read(&format!("Authorization: Bearer {secret}"), 401),
        revoked
    );
    assert_eq!(
        read("PRIVATE-TOKEN: unknown-synthetic-token", 401),
        json!({"message":"Invalid access token"})
    );
}
