use super::{Api, GitAccount, Postgres, serve, wait_for};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

const PARENT: &str = r#"
workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "api"'
      variables:
        FLOW: from-workflow
variables:
  KEEP: global-kept
  DROP: global-dropped
  SHARED: global
defaults:
  variables: {BRIDGE: default-job, SHARED: bridge}
  trigger:
    include: child.yml
allowlist:
  inherit:
    variables: [KEEP]
  variables:
    BRIDGE: selected-job
    SHARED: bridge
    ALIAS: '${API}-$CI_PIPELINE_ID'
  trigger:
    include: child.yml
no-yaml:
  variables: {BRIDGE: omitted-job, SHARED: bridge}
  trigger:
    include: child.yml
    forward: {yaml_variables: false}
with-pipeline:
  variables: {BRIDGE: explicit-job, SHARED: bridge}
  trigger:
    include: child.yml
    forward: {pipeline_variables: true}
only-pipeline:
  variables: {BRIDGE: omitted-job, SHARED: bridge}
  trigger:
    include: child.yml
    forward: {yaml_variables: false, pipeline_variables: true}
"#;

const CHILD: &str = r#"
workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "parent_pipeline"'
verify:
  when: manual
  allow_failure: false
  script: echo verified
"#;

fn expected(parent: i64) -> BTreeMap<&'static str, Value> {
    BTreeMap::from([
        (
            "defaults",
            json!({
                "KEEP":"global-kept","DROP":"global-dropped","FLOW":"from-workflow",
                "BRIDGE":"default-job","SHARED":"bridge"
            }),
        ),
        (
            "allowlist",
            json!({
                "KEEP":"global-kept","BRIDGE":"selected-job","SHARED":"bridge",
                "ALIAS":format!("explicit-{parent}")
            }),
        ),
        ("no-yaml", json!({})),
        (
            "with-pipeline",
            json!({
                "KEEP":"global-kept","DROP":"global-dropped","FLOW":"from-workflow",
                "BRIDGE":"explicit-job","SHARED":"pipeline","API":"explicit","LITERAL":"$API"
            }),
        ),
        (
            "only-pipeline",
            json!({"SHARED":"pipeline","API":"explicit","LITERAL":"$API"}),
        ),
    ])
}

fn links(api: Api<'_>, path: &str, parent: i64) -> BTreeMap<String, (i64, i64)> {
    let count = expected(parent).len();
    wait_for(30, "all local bridges to publish their children", || {
        let rows = api.get(&format!("{path}/pipelines/{parent}/bridges"));
        let rows = rows.as_array().unwrap();
        assert_eq!(rows.len(), count);
        let mut result = BTreeMap::new();
        for row in rows {
            assert_eq!(row["pipeline"]["id"], parent);
            match row["status"].as_str().unwrap() {
                "created" | "pending" | "running" => return None,
                "success" => (),
                status => panic!(
                    "{} bridge ended with {status}: {}",
                    row["name"], row["failure_reason"]
                ),
            }
            let name = row["name"].as_str().unwrap().to_owned();
            let id = row["id"].as_i64().unwrap();
            let child = row["downstream_pipeline"]["id"].as_i64().unwrap();
            assert!(result.insert(name, (id, child)).is_none());
        }
        Some(result)
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn local_bridges_forward_exact_inputs_once_across_worker_passes() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_server, base) = serve(db.forge(), root.path());
    let user = GitAccount::create(&db, root.path(), &base, "owner");
    let api = Api::new(&base, &user);
    let project = api.post(
        "/api/v4/projects",
        json!({
            "name":"child-forward","visibility":"private","initialize_with_readme":true
        }),
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let commit = api.post(
        &format!("{path}/repository/commits"),
        json!({
            "branch":"main","commit_message":"Add local child forwarding cases","actions":[
                {"action":"create","file_path":".gitlab-ci.yml","content":PARENT},
                {"action":"create","file_path":"child.yml","content":CHILD}
            ]
        }),
    );
    let mut runs = BTreeMap::new();
    let mut children = BTreeSet::new();
    // Start the second parent after all first-pass links are visible. Its
    // children prove a later worker pass ran without relying on a delay.
    for _ in 0..2 {
        let pipeline = api.post(
            &format!("{path}/pipeline"),
            json!({
                "ref":"main","variables":[
                    {"key":"API","value":"explicit"},
                    {"key":"SHARED","value":"pipeline"},
                    {"key":"LITERAL","value":"$API","raw":true}
                ]
            }),
        );
        let parent = pipeline["id"].as_i64().unwrap();
        assert_eq!(pipeline["source"], "api");
        assert_eq!(pipeline["sha"], commit["id"]);
        let bridges = links(api, &path, parent);
        for (case, values) in expected(parent) {
            let (_, child) = bridges[case];
            assert!(children.insert(child), "{case} reused a child");
            let detail = format!("{path}/pipelines/{child}");
            let row = api.get(&detail);
            assert_eq!(row["id"], child);
            assert_eq!(row["project_id"], project["id"]);
            assert_eq!(row["source"], "parent_pipeline");
            assert_eq!(row["sha"], commit["id"]);
            assert_eq!(row["ref"], "main");
            let entries = api.get(&format!("{detail}/variables"));
            let mut actual = json!({});
            for variable in entries.as_array().unwrap() {
                let key = variable["key"].as_str().unwrap();
                assert_eq!(variable["variable_type"], "env_var");
                assert_eq!(variable["raw"], key == "LITERAL");
                assert!(actual.get(key).is_none());
                actual[key] = variable["value"].clone();
            }
            assert_eq!(actual, values, "forwarded values for {case}");
        }
        assert!(runs.insert(parent, bridges).is_none());
        for (&id, original) in &runs {
            assert_eq!(&links(api, &path, id), original, "bridge or child changed");
        }
        let stored = api.get(&format!(
            "{path}/pipelines?source=parent_pipeline&per_page=100"
        ));
        let ids = stored
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["id"].as_i64().unwrap())
            .collect::<BTreeSet<_>>();
        assert_eq!(ids, children, "unexpected child pipelines");
    }
}
