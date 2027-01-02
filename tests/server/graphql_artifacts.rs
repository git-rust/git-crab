use crate::{
    Api, GitAccount, Postgres, TestProcess, checked, request, request_bytes, serve, wait_for,
};
use flate2::{Compression, write::GzEncoder};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    io::{Cursor, Write},
    path::{Path, PathBuf},
    process::Command,
};
use zip::{ZipWriter, write::SimpleFileOptions};

const INVENTORY: &str = "query($path: ID!) { project(fullPath: $path) { jobs { nodes {
    name artifacts { nodes { id fileType } }
} } } }";
const DESTROY_ONE: &str = "mutation($input: ArtifactDestroyInput!) {
    result: artifactDestroy(input: $input) { errors }
}";
const DESTROY_JOB: &str = "mutation($input: JobArtifactsDestroyInput!) {
    result: jobArtifactsDestroy(input: $input) { destroyedArtifactsCount errors }
}";
const DESTROY_BULK: &str = "mutation($input: BulkDestroyJobArtifactsInput!) {
    result: bulkDestroyJobArtifacts(input: $input) { destroyedCount destroyedIds errors }
}";
const DENIED: &str = "The resource that you are attempting to access does not exist or \
                      you don't have permission to perform this action";
const UNAVAILABLE: &str = "One or more selected artifacts are unavailable";
const SELECTION_SIZE: &str = "Select between one and 100 job artifacts";

const REPORTER: i64 = 20;
const DEVELOPER: i64 = 30;
const MAINTAINER: i64 = 40;

const CONFIG: &str = "
default:
  tags: [artifacts]
build:
  script: echo build
  artifacts:
    paths: [proof.txt]
    expire_in: 1 week
    reports: {junit: report.xml, dotenv: report.env, codequality: quality.json}
test:
  script: echo test
  artifacts:
    paths: [proof.txt]
    expire_in: 1 week
    reports: {junit: report.xml}
";

/// Stored artifact rows by job and file type. A job that has an expiry adds an `expiry` row.
type Rows = BTreeMap<(i64, String), String>;

struct Job {
    number: i64,
    /// The uploaded bytes by file type.
    files: BTreeMap<&'static str, Vec<u8>>,
    /// The global artifact IDs by file type, as the maintainer sees them.
    ids: BTreeMap<String, String>,
}

impl Job {
    fn global_id(&self) -> String {
        format!("gid://gitlab/Ci::Build/{}", self.number)
    }
}

struct Project {
    number: i64,
    path: String,
    build: Job,
    test: Job,
}

impl Project {
    fn bulk(&self, ids: &[&String]) -> Value {
        json!({"projectId": format!("gid://gitlab/Project/{}", self.number), "ids": ids})
    }
}

/// Two projects with the same jobs. `maintainer` manages both of them.
struct Lab {
    main: Project,
    other: Project,
    owner: GitAccount,
    maintainer: GitAccount,
    base: String,
    root: PathBuf,
    _app: TestProcess,
    db: Postgres,
}

impl Lab {
    fn start(root: &Path) -> Self {
        let db = Postgres::start(root);
        let (app, base) = serve(db.forge(), root);
        let owner = GitAccount::create(&db, root, &base, "owner");
        let maintainer = GitAccount::create(&db, root, &base, "maintainer");
        let [main, other] = ["main", "other"]
            .map(|name| create_project(root, Api::new(&base, &owner), &maintainer, name));
        Self {
            main,
            other,
            owner,
            maintainer,
            base,
            root: root.to_owned(),
            _app: app,
            db,
        }
    }

    fn member(&self, name: &str, level: i64) -> (GitAccount, i64) {
        let account = GitAccount::create(&self.db, &self.root, &self.base, name);
        let owner = Api::new(&self.base, &self.owner);
        let number = add_member(owner, self.main.number, &account, level);
        (account, number)
    }

    fn mutate(&self, account: &GitAccount, mutation: &str, input: Value) -> Value {
        graphql(&self.base, account, mutation, json!({"input": input}))
    }

    /// Run a mutation as the maintainer and return its payload.
    fn destroy(&self, mutation: &str, input: Value) -> Value {
        let mut reply = self.mutate(&self.maintainer, mutation, input);
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["result"].take()
    }

    fn rows(&self) -> Rows {
        let query = "SELECT json_agg(json_build_array(job,kind,content)) FROM (
            SELECT job_id AS job,file_type AS kind,concat_ws(' ',filename,md5(data),expires_at) AS content
            FROM ci_job_artifacts
            UNION ALL SELECT job_id,'dotenv',concat_ws(' ',filename,md5(encrypted_variables),expires_at)
            FROM ci_job_dotenv_reports
            UNION ALL SELECT id,'expiry',artifacts_expire_at::text
            FROM ci_jobs WHERE artifacts_expire_at IS NOT NULL
        ) stored";
        let output = checked(Command::new("psql").args([
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            self.db.dsn.as_str(),
            "-c",
            query,
        ]));
        let rows: Vec<(i64, String, String)> = serde_json::from_slice(&output).unwrap();
        rows.into_iter()
            .map(|(job, kind, content)| ((job, kind), content))
            .collect()
    }

    /// Check that the rows, the maintainer's inventory and the downloads all match `expected`.
    fn assert_stored(&self, expected: &Rows) {
        assert_eq!(&self.rows(), expected);
        for project in [&self.main, &self.other] {
            let visible = inventory(&self.base, &self.maintainer, &project.path);
            for (name, job) in [("build", &project.build), ("test", &project.test)] {
                let is_stored = |kind: &str| expected.contains_key(&(job.number, kind.to_owned()));
                let mut ids = job.ids.clone();
                ids.retain(|kind, _| is_stored(kind));
                assert_eq!(visible[name], ids, "{} {name}", project.path);
                for (kind, file) in &job.files {
                    let (status, body) = request_bytes(
                        &self.base,
                        &format!(
                            "/api/v4/projects/{}/jobs/{}/artifacts?file_type={kind}",
                            project.number, job.number
                        ),
                        &["--header", &self.maintainer.private],
                    );
                    // A stored dotenv report is never downloadable.
                    let wanted = match (is_stored(kind), *kind) {
                        (false, _) => 404,
                        (true, "dotenv") => 403,
                        (true, _) => 200,
                    };
                    assert_eq!(status, wanted, "{} {name} {kind}", project.path);
                    assert!(status != 200 || &body == file, "{name} {kind} changed");
                }
            }
        }
    }
}

fn graphql(base: &str, account: &GitAccount, query: &str, variables: Value) -> Value {
    let payload = json!({"query": query, "variables": variables}).to_string();
    let options = ["--header", &account.private, "--json", &payload];
    let (status, body) = request(base, "/api/graphql", &options);
    assert_eq!(status, 200, "unexpected GraphQL status");
    serde_json::from_str(&body).unwrap()
}

/// The artifact IDs that an account sees, by job name and file type.
fn inventory(
    base: &str,
    account: &GitAccount,
    path: &str,
) -> BTreeMap<String, BTreeMap<String, String>> {
    let text = |value: &Value| value.as_str().unwrap().to_owned();
    let reply = graphql(base, account, INVENTORY, json!({"path": path}));
    assert!(reply.get("errors").is_none(), "{reply}");
    let jobs = reply["data"]["project"]["jobs"]["nodes"]
        .as_array()
        .unwrap();
    jobs.iter()
        .map(|job| {
            let files = job["artifacts"]["nodes"].as_array().unwrap();
            let ids = files
                .iter()
                .map(|file| (text(&file["fileType"]).to_lowercase(), text(&file["id"])))
                .collect();
            (text(&job["name"]), ids)
        })
        .collect()
}

fn add_member(owner: Api, project: i64, account: &GitAccount, level: i64) -> i64 {
    let user = Api::new(owner.base, account).get("/api/v4/user")["id"]
        .as_i64()
        .unwrap();
    owner.post(
        &format!("/api/v4/projects/{project}/members"),
        json!({"user_id": user, "access_level": level}),
    );
    user
}

fn create_project(root: &Path, owner: Api, maintainer: &GitAccount, name: &str) -> Project {
    let project = owner.post(
        "/api/v4/projects",
        json!({"name": name, "visibility": "private", "default_branch": "main",
               "initialize_with_readme": true}),
    );
    let number = project["id"].as_i64().unwrap();
    let scope = format!("/api/v4/projects/{number}");
    add_member(owner, number, maintainer, MAINTAINER);
    owner.post(
        &format!("{scope}/repository/commits"),
        json!({"branch": "main", "commit_message": "Artifact fixture [skip ci]", "actions": [
            {"action": "create", "file_path": ".gitlab-ci.yml", "content": CONFIG},
        ]}),
    );
    owner.post(&format!("{scope}/pipeline"), json!({"ref": "main"}));
    let runner = owner.post(
        "/api/v4/user/runners",
        json!({"runner_type": "project_type", "project_id": number, "tag_list": ["artifacts"]}),
    );
    let mut jobs: BTreeMap<String, Job> = (0..2)
        .map(|_| run_job(root, owner, &runner["token"], name))
        .collect();
    let path = project["path_with_namespace"].as_str().unwrap().to_owned();
    for (job, ids) in inventory(owner.base, maintainer, &path) {
        jobs.get_mut(&job).unwrap().ids = ids;
    }
    let mut take = |job| {
        let job: Job = jobs.remove(job).unwrap();
        assert!(job.files.keys().eq(job.ids.keys()), "{:?}", job.ids);
        job
    };
    Project {
        number,
        path,
        build: take("build"),
        test: take("test"),
    }
}

/// Request a job as a Runner does. The server answers 204 while something else locks the pipeline.
fn claim(owner: Api, runner: &Value) -> Value {
    let payload = json!({"token": runner, "system_id": "s_artifact_fixture", "info": {
        "name": "gitlab-runner", "version": "19.6.0", "platform": "linux", "architecture": "amd64",
    }});
    wait_for(10, "a pending job", || {
        let (status, body) = owner.send("POST", "/api/v4/jobs/request", Some(payload.clone()));
        if status == 204 {
            return None;
        }
        assert_eq!(status, 201, "unexpected job request status");
        Some(serde_json::from_str(&body).unwrap())
    })
}

/// Take the next job, upload the artifacts it declares and finish it.
fn run_job(root: &Path, owner: Api, runner: &Value, project: &str) -> (String, Job) {
    let claimed = claim(owner, runner);
    let name = claimed["job_info"]["name"].as_str().unwrap().to_owned();
    let number = claimed["id"].as_i64().unwrap();
    let header = root.join("job-header");
    let token = claimed["token"].as_str().unwrap();
    fs::write(&header, format!("JOB-TOKEN: {token}\n")).unwrap();
    let files: BTreeMap<_, _> = [
        ("archive", "zip"),
        ("codequality", "raw"),
        ("dotenv", "gzip"),
        ("junit", "gzip"),
    ]
    .into_iter()
    .filter(|(kind, _)| name == "build" || ["archive", "junit"].contains(kind))
    .map(|(kind, format)| {
        let content = artifact(kind, &format!("{project}-{name}"));
        let file = root.join(format!("{kind}.{format}"));
        fs::write(&file, &content).unwrap();
        let (status, _) = request(
            owner.base,
            &format!(
                "/api/v4/jobs/{number}/artifacts?artifact_type={kind}&artifact_format={format}"
            ),
            &[
                "--header",
                &format!("@{}", header.display()),
                "--form",
                &format!("file=@{}", file.display()),
            ],
        );
        assert_eq!(status, 201, "unexpected {kind} upload status");
        (kind, content)
    })
    .collect();
    owner.expect(
        "PUT",
        &format!("/api/v4/jobs/{number}"),
        Some(json!({"token": token, "state": "success"})),
        200,
    );
    let ids = BTreeMap::new();
    (name, Job { number, files, ids })
}

fn artifact(kind: &str, label: &str) -> Vec<u8> {
    let gzip = |text: String| {
        let mut file = GzEncoder::new(Vec::new(), Compression::default());
        file.write_all(text.as_bytes()).unwrap();
        file.finish().unwrap()
    };
    match kind {
        "archive" => {
            let mut file = ZipWriter::new(Cursor::new(Vec::new()));
            file.start_file("proof.txt", SimpleFileOptions::default())
                .unwrap();
            file.write_all(label.as_bytes()).unwrap();
            file.finish().unwrap().into_inner()
        }
        "codequality" => json!([{"description": label}]).to_string().into_bytes(),
        "dotenv" => gzip(format!("LABEL={label}\n")),
        "junit" => gzip(format!("<testsuite name=\"{label}\"/>")),
        _ => unreachable!("{kind}"),
    }
}

fn scratch() -> tempfile::TempDir {
    tempfile::Builder::new()
        .prefix("forge-artifacts-")
        .tempdir()
        .unwrap()
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn each_mutation_deletes_only_its_selection_and_a_repeat_deletes_nothing() {
    let root = scratch();
    let lab = Lab::start(root.path());
    let (build, test) = (&lab.main.build, &lab.main.test);
    let mut rows = lab.rows();
    // Two projects with six artifacts and two job expiries each.
    assert_eq!(rows.len(), 16);
    lab.assert_stored(&rows);

    let one = json!({"id": build.ids["junit"]});
    assert_eq!(lab.destroy(DESTROY_ONE, one.clone()), json!({"errors": []}));
    rows.remove(&(build.number, "junit".to_owned()));
    lab.assert_stored(&rows);
    assert_eq!(
        lab.destroy(DESTROY_ONE, one),
        json!({"errors": ["Selected artifact is unavailable"]})
    );
    lab.assert_stored(&rows);

    // One selection may span several jobs of the project.
    let selected = [&build.ids["dotenv"], &test.ids["junit"]];
    let bulk = lab.main.bulk(&selected);
    assert_eq!(
        lab.destroy(DESTROY_BULK, bulk.clone()),
        json!({"destroyedCount": 2, "destroyedIds": selected, "errors": []})
    );
    rows.remove(&(build.number, "dotenv".to_owned()));
    rows.remove(&(test.number, "junit".to_owned()));
    lab.assert_stored(&rows);
    assert_eq!(
        lab.destroy(DESTROY_BULK, bulk),
        json!({"destroyedCount": null, "destroyedIds": null, "errors": [UNAVAILABLE]})
    );
    lab.assert_stored(&rows);

    // The archive and the code quality report are left. The deleted reports no longer count.
    let job = json!({"id": build.global_id()});
    for count in [2, 0] {
        assert_eq!(
            lab.destroy(DESTROY_JOB, job.clone()),
            json!({"destroyedArtifactsCount": count, "errors": []})
        );
        rows.retain(|(number, _), _| *number != build.number);
        lab.assert_stored(&rows);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn deleting_an_archive_clears_the_job_expiry_and_keeps_its_reports() {
    let root = scratch();
    let lab = Lab::start(root.path());
    let (build, test) = (&lab.main.build, &lab.main.test);
    let mut rows = lab.rows();
    let expiry = |job: &Job| {
        let path = format!("/api/v4/projects/{}/jobs/{}", lab.main.number, job.number);
        Api::new(&lab.base, &lab.maintainer).get(&path)["artifacts_expire_at"].clone()
    };

    // A report alone leaves the expiry of its job in place.
    let report = json!({"id": build.ids["codequality"]});
    assert_eq!(lab.destroy(DESTROY_ONE, report), json!({"errors": []}));
    rows.remove(&(build.number, "codequality".to_owned()));
    lab.assert_stored(&rows);
    assert!(expiry(build).is_string());

    let archive = json!({"id": build.ids["archive"]});
    assert_eq!(lab.destroy(DESTROY_ONE, archive), json!({"errors": []}));
    let bulk = lab.main.bulk(&[&test.ids["archive"]]);
    assert_eq!(lab.destroy(DESTROY_BULK, bulk)["destroyedCount"], 1);
    for job in [build, test] {
        for kind in ["archive", "expiry"] {
            assert!(rows.remove(&(job.number, kind.to_owned())).is_some());
        }
        assert!(expiry(job).is_null());
    }
    lab.assert_stored(&rows);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn a_rejected_selection_keeps_every_artifact() {
    let root = scratch();
    let lab = Lab::start(root.path());
    let (build, test, foreign) = (&lab.main.build, &lab.main.test, &lab.other.build);
    let deleted = &test.ids["junit"];
    assert_eq!(
        lab.destroy(DESTROY_BULK, lab.main.bulk(&[deleted]))["destroyedCount"],
        1
    );
    let rows = lab.rows();
    let (archive, report) = (&build.ids["archive"], &build.ids["dotenv"]);
    let unknown_job = "gid://gitlab/Ci::JobArtifact/forge-8000000".to_owned();
    // The valid items come first so that a missing rollback would lose them.
    let mut largest = vec![archive, report];
    largest.resize(100, deleted);
    let mut oversized = largest.clone();
    oversized.push(deleted);
    for (case, project, ids, error) in [
        (
            "missing",
            &lab.main,
            vec![archive, report, deleted],
            UNAVAILABLE,
        ),
        (
            "unknown job",
            &lab.main,
            vec![archive, &unknown_job],
            UNAVAILABLE,
        ),
        ("duplicate", &lab.main, vec![archive, archive], UNAVAILABLE),
        (
            "mixed",
            &lab.main,
            vec![archive, &foreign.ids["archive"]],
            UNAVAILABLE,
        ),
        ("foreign", &lab.other, vec![archive], UNAVAILABLE),
        ("empty", &lab.main, vec![], SELECTION_SIZE),
        ("largest", &lab.main, largest, UNAVAILABLE),
        ("oversized", &lab.main, oversized, SELECTION_SIZE),
    ] {
        assert_eq!(
            lab.destroy(DESTROY_BULK, project.bulk(&ids)),
            json!({"destroyedCount": null, "destroyedIds": null, "errors": [error]}),
            "{case}"
        );
        assert_eq!(lab.rows(), rows, "{case}");
    }
    lab.assert_stored(&rows);

    // The rejected items are still valid on their own.
    let retry = lab.destroy(DESTROY_BULK, lab.main.bulk(&[archive, report]));
    assert_eq!(retry["destroyedCount"], 2);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn deletion_requires_a_current_maintainer_role() {
    let root = scratch();
    let lab = Lab::start(root.path());
    let (build, test) = (&lab.main.build, &lab.main.test);
    let (reader, _) = lab.member("reader", REPORTER);
    let (former, former_id) = lab.member("former", MAINTAINER);
    let mut rows = lab.rows();
    let assert_denied = |account: &GitAccount, role: &str, rows: &Rows| {
        for (mutation, input) in [
            (DESTROY_ONE, json!({"id": build.ids["archive"]})),
            (DESTROY_JOB, json!({"id": build.global_id()})),
            (
                DESTROY_BULK,
                lab.main
                    .bulk(&[&build.ids["archive"], &test.ids["archive"]]),
            ),
        ] {
            let reply = lab.mutate(account, mutation, input);
            assert_eq!(reply["errors"][0]["message"], DENIED, "{role}: {reply}");
            assert!(reply["data"]["result"].is_null(), "{role}: {reply}");
            assert_eq!(&lab.rows(), rows, "{role}: {mutation}");
        }
        lab.assert_stored(rows);
    };

    // The reader sees the artifacts, so only the role stops the deletion.
    let visible = inventory(&lab.base, &reader, &lab.main.path);
    assert_eq!(visible["build"], build.ids);
    assert_denied(&reader, "reader", &rows);

    let used = lab.mutate(&former, DESTROY_ONE, json!({"id": test.ids["junit"]}));
    assert_eq!(used, json!({"data": {"result": {"errors": []}}}));
    rows.remove(&(test.number, "junit".to_owned()));
    let owner = Api::new(&lab.base, &lab.owner);
    let member = format!("/api/v4/projects/{}/members/{former_id}", lab.main.number);
    for (level, role) in [(DEVELOPER, "developer"), (REPORTER, "reporter")] {
        owner.put(&member, json!({"access_level": level}));
        assert_denied(&former, role, &rows);
    }
    owner.expect("DELETE", &member, None, 204);
    assert_denied(&former, "removed member", &rows);
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables and curl"]
async fn bulk_deletion_rechecks_a_demotion_while_waiting_for_the_account() {
    use sqlx::{Connection, PgConnection};
    use tokio::time::{Duration, sleep, timeout};

    let root = scratch();
    let lab = Lab::start(root.path());
    let (editor, _) = lab.member("editor", MAINTAINER);
    let initial = lab.rows();
    let selection = lab
        .main
        .bulk(&[&lab.main.build.ids["archive"], &lab.main.test.ids["junit"]]);

    // Keep the new role uncommitted. The request initially sees a maintainer,
    // but must wait for the account lock before it can delete any artifact.
    let mut db = PgConnection::connect(lab.db.dsn.as_str()).await.unwrap();
    let mut demotion = db.begin().await.unwrap();
    sqlx::query("SELECT username FROM accounts WHERE username='editor' FOR UPDATE")
        .fetch_one(&mut *demotion)
        .await
        .unwrap();
    let changed = sqlx::query(
        "UPDATE members SET role='reader' WHERE username='editor' AND role='maintainer'
         AND project_id=(SELECT id FROM public.forge_projects WHERE api_id=$1)",
    )
    .bind(lab.main.number)
    .execute(&mut *demotion)
    .await
    .unwrap();
    assert_eq!(changed.rows_affected(), 1);

    let base = lab.base.clone();
    let pending = tokio::task::spawn_blocking(move || {
        graphql(&base, &editor, DESTROY_BULK, json!({"input":selection}))
    });
    timeout(Duration::from_secs(4), async {
        while !sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted
             AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))",
        )
        .fetch_one(&mut *demotion)
        .await
        .unwrap()
        {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("deletion did not wait for the demotion");
    demotion.commit().await.unwrap();

    let denied = pending.await.unwrap();
    assert_eq!(denied["errors"][0]["message"], DENIED, "{denied}");
    assert!(denied["data"]["result"].is_null());
    lab.assert_stored(&initial);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn deleting_the_last_artifacts_removes_only_that_job_from_filtered_pages() {
    let root = scratch();
    let lab = Lab::start(root.path());
    let page = |before: Value| {
        let reply = graphql(
            &lab.base,
            &lab.maintainer,
            "query($path: ID!, $before: String) {
                project(fullPath: $path) {
                    jobs(withArtifacts: true, statuses: [SUCCESS], sources: [API], last: 1, before: $before) {
                        count pageInfo { startCursor hasPreviousPage }
                        nodes { name artifacts { nodes { id fileType } } }
                    }
                    empty: jobs(withArtifacts: false) { count }
                }
            }",
            json!({"path":lab.main.path, "before":before}),
        );
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["project"].clone()
    };
    let (oldest, newest) = if lab.main.build.number < lab.main.test.number {
        (&lab.main.build, &lab.main.test)
    } else {
        (&lab.main.test, &lab.main.build)
    };
    let mut expected = lab.rows();
    expected.retain(|(id, _), _| *id != oldest.number);
    let first = page(Value::Null);
    assert_eq!(first["jobs"]["count"], 2);
    assert_eq!(first["empty"]["count"], 0);
    assert_eq!(first["jobs"]["pageInfo"]["hasPreviousPage"], true);
    let cursor = first["jobs"]["pageInfo"]["startCursor"].clone();
    assert!(cursor.is_string());
    let previous = page(cursor.clone());
    assert_eq!(previous["jobs"]["pageInfo"]["hasPreviousPage"], false);
    let selection: Vec<_> = oldest.ids.values().collect();
    let listed = &first["jobs"]["nodes"][0]["artifacts"]["nodes"];
    let ids: Vec<_> = listed
        .as_array()
        .unwrap()
        .iter()
        .map(|file| file["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, selection);
    let deleted = lab.destroy(DESTROY_BULK, lab.main.bulk(&selection));
    assert_eq!(
        deleted,
        json!({"destroyedIds":selection,"destroyedCount":selection.len(),"errors":[]})
    );

    let after = page(Value::Null);
    assert_eq!(after["jobs"]["count"], 1);
    assert_eq!(after["empty"]["count"], 1);
    assert_eq!(after["jobs"]["nodes"], previous["jobs"]["nodes"]);
    assert_eq!(
        after["jobs"]["pageInfo"]["startCursor"],
        newest.number.to_string()
    );
    assert_eq!(page(cursor)["jobs"]["nodes"], after["jobs"]["nodes"]);
    lab.assert_stored(&expected);
}
