use super::{Postgres, checked, request, serve, wait_for};
use serde_json::{Value, json};
use std::{io::Write, process::Command};

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn environment_stop_preserves_errors_retries_finished_manual_cleanup_and_stops_stale_rows() {
    let root = tempfile::Builder::new()
        .prefix("forge-stop-environment-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let token =
        String::from_utf8(checked(postgres.forge().args(["create-user", "owner"]))).unwrap();
    let mut headers = tempfile::NamedTempFile::new_in(root.path()).unwrap();
    writeln!(headers, "PRIVATE-TOKEN: {}", token.trim()).unwrap();
    let header = format!("@{}", headers.path().display());
    let (_app, base) = serve(postgres.forge(), root.path());
    let call = |path: &str, body: Option<Value>, expected| {
        let payload = body.map(|body| body.to_string());
        let mut options = vec!["-H", &header, "-X", "POST"];
        if let Some(payload) = payload.as_deref() {
            options.extend(["--json", payload]);
        }
        let (status, body) = request(&base, path, &options);
        assert_eq!(status, expected, "POST {path}: {body}");
        serde_json::from_str::<Value>(&body).unwrap()
    };
    let project = call(
        "/api/v4/projects",
        Some(json!({"name":"environment-stop", "initialize_with_readme":true})),
        201,
    );
    let project_id = project["id"].as_i64().unwrap();
    let scope = format!("/api/v4/projects/{project_id}");
    let create = |name| {
        call(
            &format!("{scope}/environments"),
            Some(json!({"name":name, "auto_stop_setting":"with_action"})),
            201,
        )["id"]
            .as_i64()
            .unwrap()
    };
    let no_action = create("review/no-action");
    let stop = format!("{scope}/environments/{no_action}/stop");
    let error = "Attempted to stop the environment but failed to change the status";
    assert_eq!(
        call(
            &format!("{stop}?force=true"),
            Some(json!({"force":false})),
            400
        )["message"],
        format!("400 Bad request - {error}")
    );
    let graph = call(
        "/api/graphql",
        Some(json!({
            "query":"mutation($id: EnvironmentID!) { environmentStop(input:{id:$id}) { errors environment { state } } }",
            "variables":{"id":format!("gid://gitlab/Environment/{no_action}")}
        })),
        200,
    );
    assert_eq!(
        graph["data"]["environmentStop"],
        json!({"errors":[error], "environment":{"state":"available"}})
    );
    let (status, body) = request(
        &base,
        &format!("{stop}?force=false"),
        &["-H", &header, "--data", "force=true"],
    );
    assert_eq!(status, 200, "{body}");
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["state"],
        "stopped"
    );

    // A redeploy made an available environment with a terminal manual action in its own pipeline.
    let redeployed = create("review/redeployed");
    let sql = |statement: &str| {
        let rows = checked(Command::new("psql").args([
            "-XAtq",
            "-d",
            postgres.dsn.as_str(),
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]));
        String::from_utf8(rows).unwrap()
    };
    let fixture = sql(&format!(
        "WITH pipeline AS (
            INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 1,id,repeat('a',40),'main','owner','success','api',gen_random_uuid()
            FROM public.forge_projects WHERE api_id={project_id} RETURNING id,project_id
        ), jobs AS (
            INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,finished_at,
                                 environment_id,environment,manual_job)
            SELECT pipeline.id,fixture.name,fixture.name,fixture.stage,ARRAY['echo fixture'],'{{}}','{{}}',
                   'success',now(),{redeployed},fixture.environment,fixture.manual
            FROM pipeline CROSS JOIN (VALUES
                ('deploy',0,'{{\"name\":\"review/redeployed\",\"action\":\"start\",\"on_stop\":\"cleanup\"}}'::jsonb,false),
                ('cleanup',1,'{{\"name\":\"review/redeployed\",\"action\":\"stop\"}}'::jsonb,true)
            ) AS fixture(name,stage,environment,manual) RETURNING id,pipeline_id,name
        ), deployment AS (
            INSERT INTO ci_deployments (iid,project_id,environment_id,job_id)
            SELECT 1,pipeline.project_id,{redeployed},jobs.id
            FROM pipeline JOIN jobs ON jobs.pipeline_id=pipeline.id WHERE jobs.name='deploy'
        )
        SELECT id FROM jobs WHERE name='cleanup'"
    ));
    let original = fixture.trim();
    let stop = format!("{scope}/environments/{redeployed}/stop");
    assert_eq!(call(&stop, None, 200)["state"], "stopping");
    assert_eq!(call(&stop, None, 200)["state"], "stopping");
    let attempts = sql(&format!(
        "SELECT status,retried,retry_actor FROM ci_jobs
         WHERE name='cleanup' AND pipeline_id=(SELECT pipeline_id FROM ci_jobs WHERE id={original})
         ORDER BY id"
    ));
    assert_eq!(attempts, "success|t|\npending|f|owner\n");

    let stale = create("review/stale");
    let updated = create("review/recent-update");
    let deployed = create("review/recent-deploy");
    let no_cleanup = create("review/stale-without-cleanup");
    sql(&format!(
        "UPDATE ci_environments SET auto_stop_setting='always' WHERE id IN ({stale},{updated},{deployed});
         UPDATE ci_environments SET updated_at=now()-interval '4 weeks' WHERE id IN ({stale},{deployed},{no_cleanup});
         INSERT INTO ci_deployments (iid,project_id,environment_id,api_ref,api_sha,api_tag,api_actor,
                                     api_status,api_updated_at,api_finished_at)
         SELECT 2,id,{deployed},'main',repeat('a',40),false,'owner','success',now(),now()
         FROM public.forge_projects WHERE api_id={project_id}"
    ));
    let stop_stale = format!("{scope}/environments/stop_stale");
    assert_eq!(call(&stop_stale, None, 400)["error"], "before is missing");
    assert_eq!(
        call(&stop_stale, Some(json!({"before":"invalid"})), 400)["error"],
        "before is invalid"
    );
    assert_eq!(
        call(&stop_stale, Some(json!({"before":"2001-01-01"})), 400)["message"],
        "400 Bad request - Invalid Date"
    );
    let before = chrono::Utc::now() - chrono::TimeDelta::weeks(2);
    assert_eq!(
        call(
            &format!("{stop_stale}?before={}", before.date_naive()),
            None,
            200
        )["message"],
        "Successfully requested stop for all stale environments"
    );
    let states = format!(
        "SELECT state FROM ci_environments WHERE id IN ({stale},{updated},{deployed},{no_cleanup}) ORDER BY id"
    );
    wait_for(45, "the stale environment worker", || {
        (sql(&states) == "stopped\navailable\navailable\navailable\n"
            && sql("SELECT count(*) FROM ci_environment_stop_requests") == "0\n")
            .then_some(())
    });
}
