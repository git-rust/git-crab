use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::{collections::BTreeMap, fs, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deployment_actions_follow_the_project_forward_deployment_settings() {
    let scratch = tempfile::tempdir().unwrap();
    let root = scratch.path();
    let postgres = Postgres::start(root);
    let token =
        String::from_utf8(checked(postgres.forge().args(["create-user", "owner"]))).unwrap();
    let header = root.join("owner-header");
    fs::write(&header, format!("PRIVATE-TOKEN: {}\n", token.trim())).unwrap();
    let auth = format!("@{}", header.display());
    let (_app, base) = serve(postgres.forge(), root);
    let api = |method: &str, path: &str, payload: Option<Value>, expected| {
        let mut options = vec!["-X", method, "-H", &auth];
        let body = payload.map(|value| value.to_string());
        if let Some(body) = body.as_deref() {
            options.extend(["--json", body]);
        }
        let (status, response) = request(&base, path, &options);
        assert_eq!(status, expected, "{method} {path}: {response}");
        serde_json::from_str::<Value>(&response).unwrap_or(Value::Null)
    };
    let project = api(
        "POST",
        "/api/v4/projects",
        Some(json!({"name":"forward","initialize_with_readme":true})),
        201,
    );
    assert_eq!(project["ci_forward_deployment_enabled"], true);
    assert_eq!(project["ci_forward_deployment_rollback_allowed"], true);
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let project_id = project["id"].as_i64().unwrap();
    let main = api(
        "GET",
        &format!("{scope}/repository/branches/main"),
        None,
        200,
    );
    let old_sha = main["commit"]["id"].as_str().unwrap();
    let commit = api(
        "POST",
        &format!("{scope}/repository/commits"),
        Some(json!({
            "branch":"main", "commit_message":"Second deployment fixture",
            "actions":[{"action":"create","file_path":"fixture.txt","content":"fixture"}]
        })),
        201,
    );
    let new_sha = commit["id"].as_str().unwrap();
    let fixture = format!(
        r#"WITH project AS (
            SELECT id FROM public.forge_projects WHERE api_id={project_id}
         ), environment AS (
            INSERT INTO ci_environments(project_id,name,slug,tier)
            SELECT id,'production','production','production' FROM project RETURNING id,project_id
         ), pipelines AS (
            INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT iid,p.id,sha,'main','owner',status,'api',gen_random_uuid()
            FROM project p CROSS JOIN (VALUES
                (1,'{old_sha}','manual'),(2,'{old_sha}','success'),
                (3,'{new_sha}','manual'),(4,'{new_sha}','success')
            ) AS fixture(iid,sha,status)
            RETURNING id,project_id,iid,status
         ), jobs AS (
            INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,
                status,manual_job,environment_id,environment,finished_at)
            SELECT p.id,'deploy','deploy',0,ARRAY['echo fixture'],'{{}}','{{}}',p.status,
                   p.status='manual',e.id,'{{"name":"production","action":"start"}}',
                   CASE WHEN p.status='success' THEN clock_timestamp() - (5-p.iid)*interval '1 minute' END
            FROM pipelines p CROSS JOIN environment e RETURNING id,pipeline_id,environment_id
         ), counter AS (
            INSERT INTO ci_deployment_counters(project_id,last_iid) SELECT id,4 FROM project
         ) INSERT INTO ci_deployments(iid,project_id,environment_id,job_id)
            SELECT p.iid,p.project_id,j.environment_id,j.id FROM jobs j JOIN pipelines p ON p.id=j.pipeline_id
            ORDER BY p.iid RETURNING iid || ':' || job_id"#
    );
    let rows =
        checked(Command::new("psql").args(["-d", postgres.dsn.as_str(), "-Atq", "-c", &fixture]));
    let jobs: BTreeMap<_, _> = std::str::from_utf8(&rows)
        .unwrap()
        .lines()
        .map(|line| line.split_once(':').unwrap())
        .collect();
    let play = |iid| format!("{scope}/jobs/{}/play", jobs[iid]);
    let retry = format!("{scope}/jobs/{}/retry", jobs["2"]);
    let query = format!(
        "{{ project(fullPath: \"owner/forward\") {{ job(id: \"gid://gitlab/Ci::Build/{}\") {{ playable canPlayJob }} }} }}",
        jobs["1"]
    );
    let actions = || api("POST", "/api/graphql", Some(json!({"query":query})), 200);
    assert_eq!(
        actions()["data"]["project"]["job"],
        json!({"playable":true,"canPlayJob":false})
    );
    api("POST", &play("1"), None, 403);
    let unchanged = api("GET", &format!("{scope}/jobs/{}", jobs["1"]), None, 200);
    assert_eq!(unchanged["status"], "manual");
    assert_eq!(api("POST", &play("3"), None, 200)["status"], "pending");

    api(
        "PUT",
        &scope,
        Some(json!({"ci_forward_deployment_rollback_allowed":false})),
        200,
    );
    api("POST", &retry, None, 403);
    api(
        "PUT",
        &scope,
        Some(json!({"ci_forward_deployment_rollback_allowed":true})),
        200,
    );
    assert_eq!(api("POST", &retry, None, 201)["status"], "pending");

    api(
        "PUT",
        &scope,
        Some(json!({"ci_forward_deployment_enabled":false})),
        200,
    );
    assert_eq!(
        actions()["data"]["project"]["job"],
        json!({"playable":true,"canPlayJob":true})
    );
    assert_eq!(api("POST", &play("1"), None, 200)["status"], "pending");
}
