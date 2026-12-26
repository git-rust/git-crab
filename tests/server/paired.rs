use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use std::{env, io::Write, panic};
use tempfile::NamedTempFile;

fn credential(key: &str) -> NamedTempFile {
    let token = env::var(key).unwrap_or_else(|_| panic!("missing {key} for the test CE instance"));
    assert!(!token.is_empty() && !token.contains(['\r', '\n']));
    let mut headers = NamedTempFile::new().unwrap();
    writeln!(headers, "Authorization: Bearer {token}").unwrap();
    headers
}

// Only the explicit CE run uses external credentials. Both runs own their
// fixture, even when a test fails midway through changing permissions.
pub(super) fn with_project(
    mut options: Value,
    run: impl FnOnce(&str, &NamedTempFile, &NamedTempFile, &Value),
) {
    if let Some(expected) = env::var_os("FORGE_TEST_PAIRED_BINARY") {
        assert_eq!(
            std::path::Path::new(env!("CARGO_BIN_EXE_forge-server")),
            std::path::Path::new(&expected),
        );
    }
    let root;
    let db;
    let _server;
    let (base, owner, peer) = match env::var("FORGE_TEST_CE_URL") {
        Ok(url) => (
            url.trim_end_matches('/').to_owned(),
            credential("QA_TOKEN"),
            credential("QA_PEER_TOKEN"),
        ),
        Err(env::VarError::NotPresent) => {
            root = tempfile::tempdir().unwrap();
            db = Postgres::start(root.path());
            let owner = auth_for(&db, "apiowner");
            let peer = auth_for(&db, "apipeer");
            let base;
            (_server, base) = serve(db.forge(), root.path());
            (base, owner, peer)
        }
        Err(error) => panic!("invalid FORGE_TEST_CE_URL: {error}"),
    };
    options["name"] = json!(format!("paired-{}", uuid::Uuid::new_v4().simple()));
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(options),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    let result = panic::catch_unwind(panic::AssertUnwindSafe(|| {
        run(&base, &owner, &peer, &project)
    }));
    api(&base, &path, &owner, "DELETE", None, 202);
    if let Err(error) = result {
        panic::resume_unwind(error);
    }
}
