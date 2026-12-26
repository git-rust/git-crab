use super::{
    Postgres, checked,
    deploy_keys::{api, auth_for},
    serve, wait_for,
};
use serde_json::json;
use std::process::Command;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn task_integrations_queue_only_pushes_and_drop_them_when_disabled() {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "task-owner");
    let (_app, base) = serve(db.forge(), root.path());
    let sql = |statement: &str| {
        checked(Command::new("psql").args([
            "-d",
            db.dsn.as_str(),
            "-Anqt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            statement,
        ]))
    };
    // Freeze deliveries in this temporary database before configuring any
    // service. No test request can reach the fixed external destinations.
    sql(
        "CREATE FUNCTION hold_task_event() RETURNS trigger LANGUAGE plpgsql AS $$
         BEGIN NEW.available_at := 'infinity'; RETURN NEW; END $$;
         CREATE TRIGGER hold_task_event BEFORE INSERT ON integration_deliveries
         FOR EACH ROW EXECUTE FUNCTION hold_task_event()",
    );
    let group = api(
        &base,
        "/api/v4/groups",
        &owner,
        "POST",
        Some(json!({"name":"Tasks","path":"tasks","visibility":"private"})),
        201,
    );
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"task-repo","namespace_id":group["id"],"initialize_with_readme":true})),
        201,
    );
    let path = format!("/api/v4/projects/{}", project["id"]);
    let settings: [(&str, &str, &str, &str); 3] =
        serde_json::from_str(include_str!("../fixtures/task-integrations.json")).unwrap();
    let route = |slug: &str| format!("{path}/integrations/{slug}");
    for (slug, secret, option, value) in settings {
        let endpoint = route(slug);
        for invalid in [json!({}), json!({(secret):null}), json!({(secret):" "})] {
            api(&base, &endpoint, &owner, "PUT", Some(invalid), 400);
        }
        let saved = api(
            &base,
            &endpoint,
            &owner,
            "PUT",
            Some(json!({
                (secret):"hidden-task-key",(option):value,"push_events":true
            })),
            200,
        );
        assert_eq!(saved["properties"], json!({(option):value}));
        assert_eq!(saved, api(&base, &endpoint, &owner, "GET", None, 200));
        assert!(!saved.to_string().contains("hidden-task-key"));
    }
    api(
        &base,
        &format!("{path}/repository/files/task.txt"),
        &owner,
        "POST",
        Some(json!({
            "branch":"main","content":"example","commit_message":"Track work\n\nFixes #123"
        })),
        201,
    );
    wait_for(15, "the three task push snapshots", || {
        let count = sql(
            "SELECT count(DISTINCT integration_id) FROM integration_deliveries
                       WHERE event_type='push' AND payload->>'object_kind'='push'
                         AND payload #>> '{commits,0,message}' LIKE '%Fixes #123%'
                         AND payload #>> '{commits,0,url}' IS NOT NULL
                         AND payload #>> '{commits,0,author,name}' IS NOT NULL
                         AND payload::text NOT LIKE '%hidden-task-key%'",
        );
        (count == b"3\n").then_some(())
    });
    assert_eq!(
        sql(
            "SELECT bool_and(properties IS NOT NULL AND position(convert_to('hidden-task-key','UTF8') IN properties)=0) FROM integrations"
        ),
        b"t\n"
    );
    for (slug, secret, option, _) in settings {
        let endpoint = route(slug);
        let parent = format!("/api/v4/groups/{}/integrations/{slug}", group["id"]);
        api(
            &base,
            &parent,
            &owner,
            "PUT",
            Some(json!({
                (secret):"parent-task-key",(option):"group","push_events":false
            })),
            200,
        );
        api(&base, &endpoint, &owner, "DELETE", None, 204);
        assert_eq!(
            api(&base, &endpoint, &owner, "GET", None, 200)["active"],
            false
        );
        // CE returns the disabled child's fields on PUT and the effective
        // group settings on the subsequent GET.
        let restored = api(
            &base,
            &endpoint,
            &owner,
            "PUT",
            Some(json!({
                (secret):"ignored-task-key","use_inherited_settings":true
            })),
            200,
        );
        assert_eq!(restored["active"], false);
        assert_eq!(restored["inherited"], true);
        assert_eq!(restored["push_events"], true);
        assert_eq!(restored["properties"], json!({(option):null}));
        let effective = api(&base, &endpoint, &owner, "GET", None, 200);
        assert_eq!(effective["active"], true);
        assert_eq!(effective["inherited"], true);
        assert_eq!(effective["push_events"], false);
        assert_eq!(effective["properties"], json!({(option):"group"}));
    }
    assert_eq!(sql("SELECT count(*) FROM integration_deliveries"), b"0\n");
}
