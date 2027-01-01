use super::{Postgres, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::io::Write;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_ci_visibility_is_persistent_and_the_legacy_default_is_unchanged() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let account = |username| {
        let bytes = checked(postgres.forge().args(["create-user", username]));
        let token = std::str::from_utf8(&bytes).unwrap().trim();
        let credential = STANDARD.encode(format!("{username}:{token}"));
        let mut headers = tempfile::NamedTempFile::new_in(root).unwrap();
        writeln!(headers, "Authorization: Basic {credential}").unwrap();
        let argument = format!("@{}", headers.path().display());
        (headers, argument)
    };
    let (_owner_headers, owner) = account("owner");
    let (_reader_headers, reader) = account("reader");
    let (_outsider_headers, outsider) = account("outsider");
    let (_guest_headers, guest) = account("visitor");
    let (_app, base) = serve(postgres.forge(), root);
    let api = |actor: Option<&str>, method, path: &str, data: Option<Value>, expected| {
        let mut options = vec!["-X", method];
        if let Some(actor) = actor {
            options.extend(["-H", actor]);
        }
        let payload = data.map(|data| data.to_string());
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, path, &options);
        assert_eq!(status, expected, "{method} {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap_or(Value::Null)
    };
    let owner = Some(owner.as_str());
    let reader = Some(reader.as_str());
    let outsider = Some(outsider.as_str());
    let guest = Some(guest.as_str());
    let legacy = "/api/v4/projects/owner%2Flegacy";
    api(
        owner,
        "POST",
        "/api/projects",
        Some(json!({"name":"legacy"})),
        201,
    );
    assert!(
        api(owner, "GET", legacy, None, 200)
            .get("public_jobs")
            .is_none()
    );
    api(owner, "GET", &format!("{legacy}/pipelines"), None, 200);
    let partial = api(owner, "PUT", legacy, Some(json!({"public_jobs":true})), 200);
    assert_eq!(partial["public_jobs"], true);
    assert_eq!(partial["builds_access_level"], "private");

    let project = api(
        owner,
        "POST",
        "/api/v4/projects",
        Some(json!({"name":"ci-access","visibility":"public"})),
        201,
    );
    assert_eq!(project["public_jobs"], true);
    assert_eq!(project["builds_access_level"], "enabled");
    assert_eq!(project["jobs_enabled"], true);
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let number = api(reader, "GET", "/api/v4/user", None, 200)["id"].clone();
    api(
        owner,
        "POST",
        &format!("{scope}/members"),
        Some(json!({"user_id":number,"access_level":20})),
        201,
    );
    assert_eq!(api(outsider, "GET", &scope, None, 200)["public_jobs"], true);
    let jobs_enabled = |actor| {
        api(actor, "GET", &scope, None, 200)
            .get("jobs_enabled")
            .cloned()
    };
    assert_eq!(jobs_enabled(outsider), Some(json!(true)));
    assert_eq!(jobs_enabled(None), None);
    let list = api(
        owner,
        "GET",
        "/api/v4/projects?search=ci-access&simple=true",
        None,
        200,
    );
    assert_eq!(list[0]["id"], project["id"]);
    assert!(list[0].get("jobs_enabled").is_none());
    assert!(
        api(None, "GET", &scope, None, 200)
            .get("public_jobs")
            .is_none()
    );

    let disabled = json!({"public_jobs":false,"builds_access_level":"disabled"});
    api(reader, "PUT", &scope, Some(disabled.clone()), 403);
    api(outsider, "PUT", &scope, Some(disabled.clone()), 403);
    let invalid = api(
        owner,
        "PUT",
        &scope,
        Some(json!({"public_jobs":false,"builds_access_level":"bogus"})),
        400,
    );
    assert_eq!(
        invalid["error"],
        "builds_access_level does not have a valid value"
    );
    assert_eq!(api(owner, "GET", &scope, None, 200)["public_jobs"], true);
    api(owner, "GET", &format!("{scope}/pipelines"), None, 200);

    let stored = api(owner, "PUT", &scope, Some(disabled), 200);
    assert_eq!(stored["public_jobs"], false);
    assert_eq!(stored["builds_access_level"], "disabled");
    let fetched = api(reader, "GET", &scope, None, 200);
    assert_eq!(fetched["public_jobs"], false);
    assert_eq!(fetched["builds_access_level"], "disabled");
    assert_eq!(stored["jobs_enabled"], false);
    assert_eq!(fetched["jobs_enabled"], false);
    assert_eq!(jobs_enabled(owner), Some(json!(false)));
    assert_eq!(jobs_enabled(outsider), Some(json!(false)));
    api(reader, "GET", &format!("{scope}/pipelines"), None, 403);

    let restored = api(
        owner,
        "PUT",
        &scope,
        Some(json!({"builds_access_level":"private"})),
        200,
    );
    assert_eq!(restored["public_jobs"], false);
    assert_eq!(restored["builds_access_level"], "private");
    assert_eq!(restored["jobs_enabled"], true);
    assert_eq!(jobs_enabled(reader), Some(json!(true)));
    assert_eq!(jobs_enabled(outsider), Some(json!(false)));
    let visitor = api(guest, "GET", "/api/v4/user", None, 200);
    api(
        owner,
        "POST",
        &format!("{scope}/members"),
        Some(json!({"user_id":visitor["id"],"access_level":10})),
        201,
    );
    assert_eq!(jobs_enabled(guest), Some(json!(true)));
    api(reader, "GET", &format!("{scope}/pipelines"), None, 200);

    let project_id = project["id"].as_i64().unwrap();
    let sql = |statement: &str| {
        checked(std::process::Command::new("psql").args([
            "-d",
            postgres.dsn.as_str(),
            "-Atq",
            "-c",
            statement,
        ]))
    };
    // The local fixture pins terminal status and bytes independently of the Runner rehearsal.
    let jobs = sql(&format!(
        "WITH pipeline AS (
            INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 1,id,repeat('a',40),'main','owner','success','api',gen_random_uuid() FROM public.forge_projects WHERE api_id={project_id}
            RETURNING id
        ), previous AS (
            INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,retried)
            SELECT id,'success','test',0,ARRAY['echo fixture'],'{{}}','{{}}','success',true FROM pipeline
        ) INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,trace)
          SELECT pipeline.id,state,'test',0,ARRAY['echo fixture'],'{{}}','{{}}',state,
                 convert_to('synthetic trace ' || state, 'UTF8')
          FROM pipeline CROSS JOIN unnest(ARRAY['success','failed','running']) AS state
          RETURNING name || ':' || id"
    ));
    let jobs = std::str::from_utf8(&jobs)
        .unwrap()
        .lines()
        .map(|line| line.split_once(':').unwrap())
        .collect::<std::collections::BTreeMap<_, _>>();
    // The same successful job is visible to both members. Only the owner can
    // run the current attempt again, and neither can retry a superseded one.
    for (actor, expected) in [(owner, json!({"icon":"retry"})), (reader, Value::Null)] {
        let response = api(
            actor,
            "POST",
            "/api/graphql",
            Some(json!({"query":r#"{
                project(fullPath: "owner/ci-access") { pipeline(iid: "1") {
                    current: jobs(retried: false) { nodes { name detailedStatus { action { icon } } } }
                    previous: jobs(retried: true) { nodes { name detailedStatus { action { icon } } } }
                } }
            }"#})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        let pipeline = &response["data"]["project"]["pipeline"];
        let success = pipeline["current"]["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .find(|job| job["name"] == "success")
            .unwrap();
        assert_eq!(success["detailedStatus"], json!({"action":expected}));
        assert_eq!(
            pipeline["previous"]["nodes"],
            json!([{"name":"success","detailedStatus":{"action":null}}])
        );
    }
    let trace = |target: &str, state: &str, actor: Option<&str>, expected| {
        let path = format!("{target}/jobs/{}/trace", jobs[state]);
        let options = actor.map(|actor| ["-H", actor]);
        let (status, body) = request(
            &base,
            &path,
            options.as_ref().map_or(&[], |args| args.as_slice()),
        );
        assert_eq!(status, expected, "{path}");
        if expected == 200 {
            assert_eq!(body, format!("synthetic trace {state}"));
        } else {
            assert!(!body.contains("synthetic trace"));
        }
    };
    let invalid = Some("PRIVATE-TOKEN: invalid-synthetic-trace-credential");
    for (settings, member, nonmember) in [
        (
            json!({"public_jobs":true,"builds_access_level":"enabled"}),
            200,
            200,
        ),
        (
            json!({"public_jobs":false,"builds_access_level":"enabled"}),
            200,
            403,
        ),
        (
            json!({"public_jobs":true,"builds_access_level":"private"}),
            200,
            403,
        ),
        (json!({"builds_access_level":"disabled"}), 403, 403),
    ] {
        api(owner, "PUT", &scope, Some(settings), 200);
        for state in ["success", "failed"] {
            trace(&scope, state, owner, member);
            trace(&scope, state, reader, member);
            trace(&scope, state, outsider, nonmember);
            trace(&scope, state, None, 401);
            trace(&scope, state, invalid, 401);
        }
    }
    api(
        owner,
        "PUT",
        &scope,
        Some(json!({"public_jobs":true,"builds_access_level":"enabled"})),
        200,
    );
    trace(&scope, "running", owner, 200);
    trace(&scope, "running", outsider, 404);
    let other = api(
        owner,
        "POST",
        "/api/v4/projects",
        Some(json!({"name":"other-ci-access","visibility":"public"})),
        201,
    );
    let other = format!("/api/v4/projects/{}", other["id"]);
    trace(&other, "success", outsider, 404);
    trace(&other, "failed", owner, 404);
    api(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"private"})),
        200,
    );
    for state in ["success", "failed"] {
        trace(&scope, state, owner, 200);
        trace(&scope, state, reader, 200);
        trace(&scope, state, outsider, 404);
    }
    api(
        owner,
        "PUT",
        &scope,
        Some(json!({"visibility":"public"})),
        200,
    );
    sql(&format!(
        "UPDATE public.forge_projects SET builds_access_level=NULL,public_jobs=NULL WHERE api_id={project_id}"
    ));
    assert_eq!(jobs_enabled(owner), None);
    for state in ["success", "failed"] {
        trace(&scope, state, owner, 200);
        trace(&scope, state, reader, 200);
        trace(&scope, state, outsider, 404);
        trace(&scope, state, None, 401);
    }
}
