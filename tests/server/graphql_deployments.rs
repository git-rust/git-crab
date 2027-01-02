use super::{Api, GitAccount, Postgres, TestProcess, checked, request, serve};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use serde_json::{Value, json};
use std::{collections::BTreeMap, process::Command};

const PRODUCTION: &str = "production";
const STAGING: &str = "staging";
/// Deployment IID, environment, job status and finish time.
/// Deployments 3 and 4 finished together, and 7 finished before the older ones.
const DEPLOYMENTS: [(i64, &str, &str, Option<&str>); 13] = [
    (1, PRODUCTION, "failed", Some("2026-01-05 10:00:00+00")),
    (2, STAGING, "success", Some("2026-01-05 10:30:00+00")),
    (
        3,
        PRODUCTION,
        "success",
        Some("2026-01-05 12:00:00.123456+00"),
    ),
    (
        4,
        PRODUCTION,
        "success",
        Some("2026-01-05 12:00:00.123456+00"),
    ),
    (5, STAGING, "success", Some("2026-01-05 12:00:00.123456+00")),
    (6, PRODUCTION, "canceled", Some("2026-01-05 11:00:00+00")),
    (7, PRODUCTION, "success", Some("2026-01-05 09:00:00+00")),
    (8, PRODUCTION, "running", None),
    (9, PRODUCTION, "running", None),
    (10, STAGING, "running", None),
    (11, PRODUCTION, "manual", None),
    (12, PRODUCTION, "pending", None),
    (13, PRODUCTION, "skipped", None),
];
const FINISHED: [&str; 3] = ["SUCCESS", "FAILED", "CANCELED"];
const HISTORY: &str = "query($path: ID!, $environment: String!, $statuses: [DeploymentStatus!],
    $orderBy: DeploymentsOrderByInput, $first: Int, $last: Int, $after: String, $before: String) {
    project(fullPath: $path) { environment(name: $environment) {
        deployments(statuses: $statuses, orderBy: $orderBy,
                    first: $first, last: $last, after: $after, before: $before) {
            nodes { id }
            edges { cursor node { id } }
            pageInfo { hasNextPage hasPreviousPage startCursor endCursor }
        }
    } }
}";

/// A private project with the deployments above. The processes stop before their directory goes.
struct History {
    _app: TestProcess,
    postgres: Postgres,
    base: String,
    owner: GitAccount,
    project: Value,
    sha: String,
    /// Global IDs by deployment IID.
    ids: BTreeMap<i64, String>,
    root: tempfile::TempDir,
}

impl History {
    fn start() -> Self {
        let root = tempfile::tempdir().unwrap();
        let postgres = Postgres::start(root.path());
        let (app, base) = serve(postgres.forge(), root.path());
        let owner = GitAccount::create(&postgres, root.path(), &base, "owner");
        let api = Api::new(&base, &owner);
        let project = api.post(
            "/api/v4/projects",
            json!({"name":"deployment-history", "visibility":"private", "default_branch":"main",
                   "initialize_with_readme":true}),
        );
        let main = api.get(&format!(
            "/api/v4/projects/{}/repository/branches/main",
            project["id"]
        ));
        let sha = main["commit"]["id"].as_str().unwrap().to_owned();
        let ids = deploy(&postgres, &project["id"], &sha);
        Self {
            _app: app,
            postgres,
            base,
            owner,
            project,
            sha,
            ids,
            root,
        }
    }

    fn account(&self, name: &str) -> GitAccount {
        GitAccount::create(&self.postgres, self.root.path(), &self.base, name)
    }

    fn gids(&self, iids: &[i64]) -> Vec<&str> {
        iids.iter().map(|iid| self.ids[iid].as_str()).collect()
    }

    fn graphql(&self, user: &GitAccount, query: &str, variables: &Value) -> Value {
        let mut variables = variables.clone();
        variables["path"] = self.project["path_with_namespace"].clone();
        let payload = json!({"query":query, "variables":variables}).to_string();
        let options = ["-H", &user.bearer, "--json", &payload];
        let (status, body) = request(&self.base, "/api/graphql", &options);
        assert_eq!(status, 200, "{body}");
        serde_json::from_str(&body).unwrap()
    }

    fn project(&self, user: &GitAccount, query: &str, variables: &Value) -> Value {
        let response = self.graphql(user, query, variables);
        assert!(response.get("errors").is_none(), "{variables}: {response}");
        response["data"]["project"].clone()
    }

    fn page(&self, variables: &Value) -> Value {
        self.project(&self.owner, HISTORY, variables)["environment"]["deployments"].clone()
    }

    /// Return the message of the only error, which must belong to the deployments field.
    fn rejection(&self, variables: &Value) -> String {
        let response = self.graphql(&self.owner, HISTORY, variables);
        let deployments = &response["data"]["project"]["environment"]["deployments"];
        assert!(deployments.is_null(), "{variables}: {response}");
        let errors = response["errors"].as_array().unwrap();
        assert_eq!(errors.len(), 1, "{variables}: {response}");
        assert_eq!(
            errors[0]["path"],
            json!(["project", "environment", "deployments"])
        );
        errors[0]["message"].as_str().unwrap().to_owned()
    }

    fn assert_page(&self, page: &Value, iids: &[i64], previous: bool, next: bool) {
        let ids = self.gids(iids);
        let nodes: Vec<_> = ids.iter().map(|id| json!({"id":id})).collect();
        assert_eq!(page["nodes"], json!(nodes), "{page}");
        let edges = page["edges"].as_array().unwrap();
        let edge_nodes: Vec<_> = edges.iter().map(|edge| edge["node"].clone()).collect();
        assert_eq!(edge_nodes, nodes, "{page}");
        let cursor = |edge: Option<&Value>| edge.map_or(Value::Null, |edge| edge["cursor"].clone());
        assert_eq!(
            page["pageInfo"],
            json!({"hasPreviousPage":previous, "hasNextPage":next,
                   "startCursor":cursor(edges.first()), "endCursor":cursor(edges.last())}),
            "{iids:?}"
        );
    }

    /// Follow the cursors from each end of the result set to the other.
    fn assert_walks(&self, filter: &Value, expected: &[i64]) {
        for size in [1, 2] {
            let mut variables = with(filter, json!({"first":size}));
            let pages: Vec<_> = expected.chunks(size).collect();
            for (index, iids) in pages.iter().enumerate() {
                let page = self.page(&variables);
                self.assert_page(&page, iids, index > 0, index + 1 < pages.len());
                variables["after"] = page["pageInfo"]["endCursor"].clone();
            }

            let mut variables = with(filter, json!({"last":size}));
            let pages: Vec<_> = expected.rchunks(size).collect();
            for (index, iids) in pages.iter().enumerate() {
                let page = self.page(&variables);
                self.assert_page(&page, iids, index + 1 < pages.len(), index > 0);
                variables["before"] = page["pageInfo"]["startCursor"].clone();
            }
        }
    }
}

/// Insert the fixture with exact finish times, which the deployments API does not accept.
fn deploy(postgres: &Postgres, project: &Value, sha: &str) -> BTreeMap<i64, String> {
    let fixture = DEPLOYMENTS
        .map(|(iid, environment, status, finished)| {
            let finished = finished.map_or("NULL".to_owned(), |time| format!("'{time}'"));
            format!("({iid},'{environment}','{status}',{finished}::timestamptz)")
        })
        .join(",");
    // A fresh table otherwise assigns the same numbers to the identity and
    // the project IID, hiding accidental use of the IID in global IDs and cursors.
    let statement = format!(
        "ALTER TABLE ci_deployments ALTER COLUMN id RESTART WITH 1001;
         WITH project AS (
            SELECT id FROM public.forge_projects WHERE api_id={project}
         ), environments AS (
            INSERT INTO ci_environments (project_id,name,slug,tier)
            SELECT id,name,name,name FROM project CROSS JOIN (VALUES ('{PRODUCTION}'),('{STAGING}')) AS e(name)
            RETURNING id,project_id,name
         ), pipeline AS (
            INSERT INTO ci_pipelines (iid,project_id,sha,branch,actor,status,source,checkout_id)
            SELECT 1,id,'{sha}','main','owner','running','api',gen_random_uuid() FROM project RETURNING id
         ), fixture(iid,environment,status,finished_at) AS (
            VALUES {fixture}
         ), jobs AS (
            INSERT INTO ci_jobs (pipeline_id,name,stage,stage_index,script,after_script,tags,status,
                                 manual_job,finished_at,environment_id)
            SELECT p.id,'deploy-' || f.iid,'deploy',0,ARRAY['echo fixture'],'{{}}','{{}}',f.status,
                   f.status='manual',f.finished_at,e.id
            FROM pipeline p CROSS JOIN fixture f JOIN environments e ON e.name=f.environment
            RETURNING id,name,environment_id
         )
         INSERT INTO ci_deployments (iid,project_id,environment_id,job_id)
         SELECT f.iid,p.id,j.environment_id,j.id
         FROM project p CROSS JOIN fixture f JOIN jobs j ON j.name='deploy-' || f.iid
         ORDER BY f.iid RETURNING iid,id"
    );
    let rows = checked(Command::new("psql").args([
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        postgres.dsn.as_str(),
        "-c",
        &statement,
    ]));
    let ids: BTreeMap<_, _> = std::str::from_utf8(&rows)
        .unwrap()
        .lines()
        .map(|row| {
            let (iid, id) = row.split_once('|').unwrap();
            assert_ne!(iid, id);
            (
                iid.parse().unwrap(),
                format!("gid://gitlab/Deployment/{id}"),
            )
        })
        .collect();
    assert_eq!(ids.len(), DEPLOYMENTS.len());
    ids
}

fn with(filter: &Value, arguments: Value) -> Value {
    let mut variables = filter.clone();
    let arguments = arguments.as_object().unwrap().clone();
    variables.as_object_mut().unwrap().extend(arguments);
    variables
}

fn cursor(key: Value) -> String {
    URL_SAFE_NO_PAD.encode(key.to_string())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn last_deployment_follows_the_status_within_one_environment() {
    let history = History::start();
    let query = "query($path: ID!, $environment: String!, $status: DeploymentStatus!) {
        project(fullPath: $path) { environment(name: $environment) {
            deploymentsDisplayCount
            lastDeployment(status: $status) { id iid status finishedAt job { name } }
        } }
    }";
    let tie = Some("2026-01-05T12:00:00Z");
    for (environment, count, status, expected) in [
        (PRODUCTION, "10", "SUCCESS", Some((4, tie))),
        (
            PRODUCTION,
            "10",
            "FAILED",
            Some((1, Some("2026-01-05T10:00:00Z"))),
        ),
        (
            PRODUCTION,
            "10",
            "CANCELED",
            Some((6, Some("2026-01-05T11:00:00Z"))),
        ),
        (PRODUCTION, "10", "RUNNING", Some((9, None))),
        (PRODUCTION, "10", "BLOCKED", Some((11, None))),
        (PRODUCTION, "10", "CREATED", Some((12, None))),
        (STAGING, "3", "SUCCESS", Some((5, tie))),
        (STAGING, "3", "RUNNING", Some((10, None))),
        (STAGING, "3", "FAILED", None),
    ] {
        let variables = json!({"environment":environment, "status":status});
        let deployment = expected.map(|(iid, finished)| {
            json!({"id":history.ids[&iid], "iid":iid.to_string(), "status":status,
                   "finishedAt":finished, "job":{"name":format!("deploy-{iid}")}})
        });
        assert_eq!(
            history.project(&history.owner, query, &variables)["environment"],
            json!({"deploymentsDisplayCount":count, "lastDeployment":deployment}),
            "{variables}"
        );
    }

    let skipped = json!({"environment":PRODUCTION, "status":"SKIPPED"});
    let response = history.graphql(&history.owner, query, &skipped);
    assert_eq!(
        response["errors"][0]["message"],
        "\"skipped\" status is not supported."
    );
    assert!(response["data"]["project"]["environment"]["lastDeployment"].is_null());
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn pages_keep_their_order_and_bounds_in_both_directions() {
    let history = History::start();
    let by_finish = |statuses: Value, direction| {
        let order = json!({"finishedAt":direction});
        json!({"environment":PRODUCTION, "statuses":statuses, "orderBy":order})
    };
    let newest = by_finish(json!(FINISHED), "DESC");
    history.assert_walks(&newest, &[4, 3, 6, 1, 7]);
    history.assert_walks(&by_finish(json!(FINISHED), "ASC"), &[7, 1, 6, 3, 4]);
    // A skipped deployment has no finish time and sorts as the most recent one.
    history.assert_walks(
        &by_finish(json!(["SUCCESS", "SKIPPED"]), "DESC"),
        &[13, 4, 3, 7],
    );
    history.assert_walks(
        &json!({"environment":PRODUCTION, "orderBy":{"createdAt":"DESC"}}),
        &[13, 12, 11, 9, 8, 7, 6, 4, 3, 1],
    );
    history.assert_walks(
        &json!({"environment":PRODUCTION, "statuses":["RUNNING", "BLOCKED", "CREATED"]}),
        &[8, 9, 11, 12],
    );
    history.assert_walks(&json!({"environment":STAGING}), &[2, 5, 10]);

    let all = history.page(&newest);
    history.assert_page(&all, &[4, 3, 6, 1, 7], false, false);
    let key = |index: usize| all["edges"][index]["cursor"].clone();
    let tied = history.ids[&3].rsplit('/').next().unwrap();
    let raw = URL_SAFE_NO_PAD.decode(key(1).as_str().unwrap()).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&raw).unwrap(),
        json!({"finished_at":"2026-01-05 12:00:00.123456000 +0000", "id":tied})
    );
    // Both cursors exclude their own row, including when the other row has the same finish time.
    let between = history.page(&with(&newest, json!({"after":key(0), "before":key(3)})));
    history.assert_page(&between, &[3, 6], true, true);
    let beyond = history.page(&with(&newest, json!({"after":key(4), "first":2})));
    history.assert_page(&beyond, &[], true, false);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rejected_cursors_filters_and_sorts_allow_a_valid_retry() {
    let history = History::start();
    let by_finish = json!({"environment":PRODUCTION, "statuses":["SUCCESS"],
                           "orderBy":{"finishedAt":"DESC"}, "first":2});
    let retry = |variables: &Value, iids: &[i64], next| {
        history.assert_page(&history.page(variables), iids, false, next);
    };

    // The decoder words these errors itself.
    for undecodable in ["not a cursor".to_owned(), cursor(json!({"iid":"4"}))] {
        for bound in ["after", "before"] {
            history.rejection(&with(&by_finish, json!({bound:undecodable})));
            retry(&by_finish, &[4, 3], true);
        }
    }
    for key in [
        json!({"id":"0"}),
        json!({"id":"-4"}),
        json!({"id":"four"}),
        json!({"id":"4", "finished_at":"yesterday"}),
    ] {
        for bound in ["after", "before"] {
            assert_eq!(
                history.rejection(&with(&by_finish, json!({bound:cursor(key.clone())}))),
                "Please provide a valid cursor",
                "{bound} {key}"
            );
            retry(&by_finish, &[4, 3], true);
        }
    }

    let mixed = json!({"environment":PRODUCTION, "statuses":["FAILED", "RUNNING"]});
    assert_eq!(
        history.rejection(&mixed),
        "finished statuses and upcoming statuses must be separately queried."
    );
    retry(&with(&mixed, json!({"statuses":["FAILED"]})), &[1], false);
    retry(
        &with(&mixed, json!({"statuses":["RUNNING"]})),
        &[8, 9],
        false,
    );

    for statuses in [Value::Null, json!([]), json!(["RUNNING"])] {
        assert_eq!(
            history.rejection(&with(&by_finish, json!({"statuses":statuses}))),
            "`finished_at` sort requires `finished_at` filter or a filter with at least one of the \
             finished statuses.",
            "{statuses}"
        );
        retry(&by_finish, &[4, 3], true);
    }
    for order in [json!({}), json!({"createdAt":"ASC", "finishedAt":"ASC"})] {
        assert_eq!(
            history.rejection(&with(&by_finish, json!({"orderBy":order}))),
            "orderBy parameter must contain one key-value pair."
        );
        retry(&by_finish, &[4, 3], true);
    }
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn private_history_is_hidden_after_the_membership_is_removed() {
    let history = History::start();
    let member = history.account("member");
    let api = Api::new(&history.base, &history.owner);
    let member_id = Api::new(&history.base, &member).get("/api/v4/user")["id"].clone();
    let members = format!("/api/v4/projects/{}/members", history.project["id"]);
    let query = "query($path: ID!) { project(fullPath: $path) {
        deployment(iid: \"4\") { ...details }
        environment(name: \"production\") {
            userPermissions { updateEnvironment destroyEnvironment }
            lastDeployment(status: SUCCESS) { ...details }
            deployments(statuses: [SUCCESS], orderBy: {finishedAt: DESC}, first: 1) { nodes { ...details } }
        }
    } }
    fragment details on Deployment {
        id sha job { name } commit { sha } triggerer { username } userPermissions { updateDeployment }
    }";
    let visible = |can_update: bool| {
        let details = json!({"id":history.ids[&4], "sha":history.sha, "job":{"name":"deploy-4"},
                             "commit":{"sha":history.sha}, "triggerer":{"username":"owner"},
                             "userPermissions":{"updateDeployment":can_update}});
        json!({"deployment":details, "environment":{
            "userPermissions":{"updateEnvironment":can_update,"destroyEnvironment":false},
            "lastDeployment":details, "deployments":{"nodes":[details]}
        }})
    };
    let read = |user| history.project(user, query, &json!({}));

    assert_eq!(read(&history.owner), visible(true));
    assert_eq!(read(&member), Value::Null);
    api.post(&members, json!({"user_id":member_id, "access_level":20}));
    assert_eq!(read(&member), visible(false));
    api.expect("DELETE", &format!("{members}/{member_id}"), None, 204);
    assert_eq!(read(&member), Value::Null);
    assert_eq!(read(&history.owner), visible(true));
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn deployment_lookup_uses_the_project_iid_and_preserves_the_deployed_revision() {
    let history = History::start();
    let api = Api::new(&history.base, &history.owner);
    let repo = format!("/api/v4/projects/{}/repository", history.project["id"]);
    api.post(
        &format!("{repo}/tags"),
        json!({"tag_name":"release/one","ref":history.sha}),
    );
    // Move the branch after deployment. The deployment must still point at
    // the original commit and must not pick up a tag on the new branch tip.
    api.post(
        &format!("{repo}/commits"),
        json!({"branch":"main","commit_message":"Next release [skip ci]","actions":[
            {"action":"create","file_path":"next.txt","content":"next"}
        ]}),
    );
    api.post(
        &format!("{repo}/tags"),
        json!({"tag_name":"release/two","ref":"main"}),
    );

    let query = r#"query($path: ID!, $number: ID!, $global: ID!) {
        project(fullPath: $path) {
            byRow: deployment(iid: $number) { id }
            byGlobal: deployment(iid: $global) { id }
            byIid: deployment(iid: "4") { ...revision }
            environment(name: "production") {
                lastDeployment(status: SUCCESS) { ...revision }
                deployments(statuses: [SUCCESS], orderBy: {finishedAt: DESC}, first: 1) {
                    nodes { ...revision }
                }
            }
        }
    }
    fragment revision on Deployment {
        id iid sha commit { sha } tags { name path webPath }
    }"#;
    let global = &history.ids[&4];
    let number = global.rsplit('/').next().unwrap();
    let result = history.project(
        &history.owner,
        query,
        &json!({"number":number,"global":global}),
    );
    let path = history.project["path_with_namespace"].as_str().unwrap();
    let expected = json!({
        "id":global, "iid":"4", "sha":history.sha, "commit":{"sha":history.sha},
        "tags":[{"name":"release/one","path":"tags/release/one",
                 "webPath":format!("/{path}/-/tags/release/one")}]
    });
    assert_eq!(
        result,
        json!({
            "byRow":null,"byGlobal":null,"byIid":expected,
            "environment":{"lastDeployment":expected,"deployments":{"nodes":[expected]}}
        })
    );
}
