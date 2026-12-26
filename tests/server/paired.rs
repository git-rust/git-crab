use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use std::{env, io::Write, panic, process::Command};
use tempfile::NamedTempFile;

fn credential(key: &str) -> NamedTempFile {
    let token = env::var(key).unwrap_or_else(|_| panic!("missing {key} for the test CE instance"));
    assert!(!token.is_empty() && !token.contains(['\r', '\n']));
    let mut headers = NamedTempFile::new().unwrap();
    writeln!(headers, "Authorization: Bearer {token}").unwrap();
    headers
}

// A curl timeout can follow a committed DELETE. Never retry it. Keep the
// response, headers and curl diagnostics out of both the marker and the panic.
fn delete_outcome(code: Option<i32>, output: &[u8]) -> Result<u16, &'static str> {
    match code {
        Some(0) => {}
        Some(28) => return Err("timeout"),
        _ => return Err("transport"),
    }
    let split = output.iter().rposition(|b| *b == b'\n').ok_or("invalid")?;
    let status = std::str::from_utf8(&output[split + 1..])
        .ok()
        .filter(|value| value.len() == 3)
        .and_then(|value| value.parse::<u16>().ok())
        .filter(|value| (100..=599).contains(value))
        .ok_or("invalid")?;
    if status == 202 && split != 0 && serde_json::from_slice::<Value>(&output[..split]).is_err() {
        return Err("invalid");
    }
    Ok(status)
}

#[test]
fn project_delete_requires_a_complete_response_and_hides_private_data() {
    let response = b"{\"message\":\"private-fixture\"}\n202";
    assert_eq!(delete_outcome(Some(0), response), Ok(202));
    assert_eq!(delete_outcome(Some(0), b"\n202"), Ok(202));
    assert_eq!(delete_outcome(Some(28), response), Err("timeout"));
    assert_eq!(delete_outcome(Some(7), response), Err("transport"));
    assert_eq!(delete_outcome(Some(0), b"private-fixture\n403"), Ok(403));
    for data in ["private-fixture\n202", "\nprivate-fixture", "202", "\n000"] {
        assert_eq!(delete_outcome(Some(0), data.as_bytes()), Err("invalid"));
    }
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
    let ce = env::var("FORGE_TEST_CE_URL");
    // Allow the same cold-start budget as CE project creation.
    let timeout = if ce.is_ok() { "30" } else { "5" };
    let (base, owner, peer) = match ce {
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
    let cleanup = Command::new("curl")
        .args(["--disable", "--silent", "--noproxy", "*"])
        .args(["--max-time", timeout])
        .args(["--write-out", "\n%{http_code}", "-X", "DELETE", "-H"])
        .arg(format!("@{}", owner.path().display()))
        .arg(format!("{base}{path}"))
        .output()
        .map_err(|_| "transport")
        .and_then(|reply| delete_outcome(reply.status.code(), &reply.stdout));
    match cleanup {
        Ok(status) => println!("\nCE_PROJECT_DELETE {status}"),
        Err(reason) => println!("\nCE_PROJECT_DELETE {reason}"),
    }
    assert_eq!(
        cleanup,
        Ok(202),
        "fixture project deletion was not accepted"
    );
    if let Err(error) = result {
        panic::resume_unwind(error);
    }
}
