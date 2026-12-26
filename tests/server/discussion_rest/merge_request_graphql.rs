use super::{Api, discussion, merge_request, with_project};
use serde_json::{Value, json};

const PROJECT: &str = "owner/thread-fixture";
const WIDGET: &str = include_str!(
    "../../../frontend/vendor/gitlab/vue_merge_request_widget/queries/states/draft.query.graphql"
);

fn graphql(api: Api<'_>, query: &str, variables: Value) -> Value {
    serde_json::from_str(&api.expect(
        "POST",
        "/api/graphql",
        Some(json!({"query":query,"variables":variables})),
        200,
    ))
    .unwrap()
}

fn data(api: Api<'_>, query: &str, variables: Value) -> Value {
    let result = graphql(api, query, variables);
    assert!(result["errors"].is_null(), "{result}");
    result["data"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn widget_respects_the_project_discussion_policy() {
    with_project(|api, other, project| {
        let mr = merge_request(api, project, "");
        let row = api.get(&mr);
        let vars = json!({"projectPath":PROJECT,"iid":row["iid"].to_string()});
        assert!(data(other, WIDGET, vars.clone())["project"].is_null());
        let check = |mergeable: bool| {
            let result = data(api, WIDGET, vars.clone());
            let item = &result["project"]["mergeRequest"];
            assert_eq!(
                item["id"],
                format!("gid://gitlab/MergeRequest/{}", row["id"])
            );
            assert_eq!(item["title"], "Update guide");
            assert_eq!(item["draft"], false);
            assert_eq!(item["userPermissions"]["updateMergeRequest"], true);
            assert_eq!(item["mergeableDiscussionsState"], mergeable);
        };
        check(true);
        let thread = discussion(api, &mr);
        check(true);
        api.put(
            project,
            json!({"only_allow_merge_if_all_discussions_are_resolved":true}),
        );
        check(false);
        api.put(&thread, json!({"resolved":true}));
        check(true);
        api.put(&thread, json!({"resolved":false}));
        check(false);
    });
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables"]
async fn upgrade_preserves_rest_ids_and_disambiguates_legacy_notes() {
    use crate::Postgres;
    use sqlx::{Connection, PgConnection};

    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let mut conn = PgConnection::connect(db.dsn.as_str()).await.unwrap();
    let mut older = gitcrab_schema::migrator();
    older.migrations.to_mut().retain(|m| m.version < 323);
    older.run(&mut conn).await.unwrap();
    sqlx::raw_sql(
        "INSERT INTO accounts(username,token_digest) VALUES('owner',sha256('owner'::bytea));
         INSERT INTO projects(id,name,owner,ready) VALUES(gen_random_uuid(),'fixture','owner',true);
         INSERT INTO issues(project_id,iid,author,title) SELECT id,1,'owner','Issue' FROM projects;
         INSERT INTO issue_notes(issue_id,author,body) SELECT id,'owner','Original' FROM issues;
         INSERT INTO reviews(id,project_id,iid,author,title,source_branch,target_branch)
            SELECT gen_random_uuid(),id,1,'owner','Review','topic','main' FROM projects;
         INSERT INTO review_comments(review_id,author,body)
            SELECT id,'owner','Comment' FROM reviews CROSS JOIN generate_series(1,2);",
    )
    .execute(&mut conn)
    .await
    .unwrap();
    gitcrab_schema::migrator().run(&mut conn).await.unwrap();
    let ids: Vec<(i64, i64)> =
        sqlx::query_as("SELECT id,coalesce(legacy_graphql_id,id) FROM review_comments ORDER BY id")
            .fetch_all(&mut conn)
            .await
            .unwrap();
    assert_eq!(ids, [(1, 3), (2, 2)]);
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO review_comments(review_id,author,body)
         SELECT id,'owner','New' FROM reviews RETURNING id",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!(id, 4);
    let id: i64 = sqlx::query_scalar(
        "INSERT INTO issue_notes(issue_id,author,body)
         SELECT id,'owner','New' FROM issues RETURNING id",
    )
    .fetch_one(&mut conn)
    .await
    .unwrap();
    assert_eq!(id, 5);
}
