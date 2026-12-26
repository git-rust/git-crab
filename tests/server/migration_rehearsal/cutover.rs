use super::{
    Postgres, TestProcess, account, checked, expect_failure, fs, json, post, request, serve, sql,
    wait_for,
};
use serde_json::Value;
use std::{path::Path, process::Command};

const ORIGIN: &str = "https://rehearsal.example.invalid";

fn cutover(db: &Postgres, root: &Path) -> Command {
    let mut command = db.forge();
    command.args(["cutover", "--repos"]).arg(root.join("repos"));
    command
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn cutover_survives_restart_and_opens_only_the_approved_copy() {
    let live = tempfile::tempdir().unwrap();
    let root = live.path();
    let db = Postgres::start(root);
    let owner = account(&db, root, "owner");
    let revoked = account(&db, root, "revoked");
    let outsider = account(&db, root, "outsider");
    checked(db.forge().args(["grant-instance-admin", "owner"]));
    checked(db.forge().args(["rotate-token", "revoked"]));
    let (app, base) = serve(db.forge(), root);
    let project = post(
        &base,
        "/api/v4/projects",
        &owner,
        json!({"name":"hold","initialize_with_readme":true}),
    );
    let project_path = format!("/api/v4/projects/{}", project["id"]);
    let freeze = || {
        let mut command = cutover(&db, root);
        command.args([
            "freeze",
            "--public-url",
            ORIGIN,
            "--external-fences-confirmed",
        ]);
        command
    };
    expect_failure(&mut freeze(), "database is busy");
    drop(app);
    expect_failure(
        cutover(&db, root).args(["freeze", "--public-url", ORIGIN]),
        "external fences",
    );
    sql(&db, "WITH project AS (SELECT id FROM projects WHERE name='hold'),
        pipeline AS (INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 99,id,repeat('a',40),'main','owner','running','api',gen_random_uuid() FROM project RETURNING id),
        job AS (INSERT INTO ci_jobs(pipeline_id,name,stage,stage_index,script,after_script,tags,status,started_at)
            SELECT id,'probe','test',0,ARRAY['echo fixture'],'{}','{}','running',now() FROM pipeline)
        INSERT INTO ci_pipeline_schedules(project_id,owner,description,reference,cron,next_run_at)
            SELECT id,'owner','due','main','0 0 * * *',now()-interval '1 minute' FROM project;
        WITH hook AS (INSERT INTO system_webhooks(url) VALUES ('http://127.0.0.1:1/test') RETURNING id)
        INSERT INTO system_webhook_deliveries(hook_id,payload,available_at)
        SELECT id,'{}',now()+interval '1 day' FROM hook");
    let hold: Value = serde_json::from_slice(&checked(&mut freeze())).unwrap();
    let id = hold["checkpoint"].as_str().unwrap();
    assert_eq!(hold["queues"]["running_jobs"], 1);
    assert_eq!(hold["queues"]["system_hooks"], 1);
    assert_eq!(hold["queues"]["due_schedules"], 1);
    let verify = || {
        let mut command = cutover(&db, root);
        command.args(["verify", "--checkpoint", id]);
        command
    };
    let stopped = || {
        expect_failure(
            db.forge()
                .args(["serve", "--repos"])
                .arg(root.join("repos")),
            "cutover is frozen",
        );
        expect_failure(
            db.forge().args(["create-user", "intruder"]),
            "cutover is frozen",
        );
    };
    stopped();
    let file = root.join("repos").join("unexpected");
    fs::write(&file, b"drift").unwrap();
    expect_failure(&mut verify(), "watermarks changed");
    fs::remove_file(file).unwrap();
    for _ in 0..2 {
        let log = root.join("validate.log");
        let mut listener = TestProcess::start(
            cutover(&db, root).args(["validate", "--checkpoint", id, "--listen", "127.0.0.1:0"]),
            &log,
        );
        let base = wait_for(20, "the isolated validation listener", || {
            assert!(
                listener.0.try_wait().unwrap().is_none(),
                "{}",
                fs::read_to_string(&log).unwrap()
            );
            fs::read_to_string(&log).unwrap().lines().find_map(|line| {
                line.strip_prefix("Listening on ")
                    .map(|address| format!("http://{address}"))
            })
        });
        let (status, body) = request(&base, &project_path, &["-H", &owner]);
        assert_eq!(status, 200);
        assert!(body.contains("https://rehearsal.example.invalid/owner/hold.git"));
        assert_eq!(request(&base, &project_path, &["-H", &outsider]).0, 404);
        assert_eq!(request(&base, "/api/v4/user", &["-H", &revoked]).0, 401);
        std::thread::scope(|scope| {
            for path in [
                "/users/sign_in",
                "/api/v4/projects",
                "/api/graphql",
                "/owner/hold.git/git-receive-pack",
                "/owner/hold.git/info/lfs/objects/batch",
                "/api/v4/jobs/request",
                "/api/v4/jobs/1",
                "/v2/hold/blobs/uploads/",
                "/api/v4/projects/1/uploads",
                "/api/v4/projects/1/export",
                "/api/v4/projects/1/packages/generic/demo/1/file",
            ] {
                let base = &base;
                let owner = &owner;
                scope.spawn(move || {
                    assert!(request(base, path, &["-H", owner, "--json", "{}"]).0 >= 400)
                });
            }
        });
        let write = Command::new("psql")
            .args([
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                db.dsn.as_str(),
                "-c",
                "UPDATE projects SET name='changed'",
            ])
            .output()
            .unwrap();
        assert!(!write.status.success());
        assert!(String::from_utf8_lossy(&write.stderr).contains("cutover is frozen"));
        drop(listener);
        let check: Value = serde_json::from_slice(&checked(&mut verify())).unwrap();
        assert_eq!(check["watermarks"], hold["watermarks"]);
    }
    let backup = root.join("snapshot");
    checked(
        db.forge()
            .args(["backup", "--repos"])
            .arg(root.join("repos"))
            .arg("--destination")
            .arg(&backup),
    );
    let restored = tempfile::tempdir().unwrap();
    let target = Postgres::start(restored.path());
    checked(
        target
            .forge()
            .args(["restore", "--source"])
            .arg(backup)
            .arg("--repos")
            .arg(restored.path().join("repos")),
    );
    let resume = |user: &str| {
        let mut command = cutover(&target, restored.path());
        command.args([
            "resume",
            "--checkpoint",
            id,
            "--owner",
            user,
            "--public-url",
            ORIGIN,
            "--edge-verified",
        ]);
        command
    };
    expect_failure(&mut resume("owner"), "source isolation");
    expect_failure(
        resume("outsider").arg("--source-isolated"),
        "active instance administrator",
    );
    checked(resume("owner").arg("--source-isolated"));
    expect_failure(
        resume("owner").arg("--source-isolated"),
        "no frozen checkpoint",
    );
    checked(target.forge().args(["create-user", "target-only"]));
    stopped();
    assert_eq!(
        sql(
            &db,
            "SELECT count(*) FROM accounts WHERE username='target-only'"
        ),
        "0"
    );
    checked(&mut verify());
}
