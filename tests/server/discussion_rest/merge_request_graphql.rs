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
            assert_eq!(item["id"], format!("gid://gitlab/MergeRequest/{}", row["id"]));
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
