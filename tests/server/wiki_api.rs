use super::{Api, GitAccount, Postgres, serve};
use serde_json::{Value, json};

fn wiki(check: impl FnOnce(Api<'_>, Api<'_>, Value)) {
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let member = GitAccount::create(&db, root.path(), &base, "member");
    let owner = Api::new(&base, &owner);
    let member = Api::new(&base, &member);
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"manual","initialize_with_readme":true}),
    );
    owner.post(
        &format!("/api/v4/projects/{}/members", project["id"]),
        json!({"user_id":member.get("/api/v4/user")["id"],"access_level":20}),
    );
    check(owner, member, project);
}

fn graphql(api: Api<'_>, query: &str, variables: Value) -> Value {
    let response: Value = serde_json::from_str(&api.expect(
        "POST",
        "/api/graphql",
        Some(json!({"query":query,"variables":variables})),
        200,
    ))
    .unwrap();
    assert!(response["errors"].is_null(), "{response}");
    response["data"].clone()
}

fn home(api: Api<'_>, project: &Value) -> Value {
    graphql(api,r#"query wikiPageQuery($projectId:ProjectID) {
        wikiPage(projectId:$projectId,slug:"Home"){id discussions {nodes {id resolvable resolved notes {nodes {id body author {username} lastEditedAt lastEditedBy {username}}}}}}
    }"#,json!({"projectId":format!("gid://gitlab/Project/{}",project["id"])}))["wikiPage"].clone()
}

fn comment(api: Api<'_>, page: &Value) -> Value {
    graphql(api,r#"mutation createWikiPageNote($input: CreateNoteInput!) {
        createNote(input:$input){note {id body author {username} lastEditedAt lastEditedBy {username}} errors}
    }"#,json!({"input":{"noteableId":page["id"],"body":"Wiki note"}}))["createNote"]["note"].clone()
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_page_rejects_both_container_ids_before_slug_lookup() {
    const VALID: &str = r#"query Single($project: ProjectID!, $group: NamespaceID!) {
        currentUser { username }
        namespaceOnly: wikiPage(namespaceId: $group) { id }
        existing: wikiPage(projectId: $project, slug: "Home") { id }
        nullable: wikiPage(projectId: $project, namespaceId: null, slug: "Home") { id }
        noContainer: wikiPage(slug: "Home") { id }
        noSlug: wikiPage(projectId: $project) { id }
        noProject: wikiPage(projectId: null, namespaceId: $group) { id }
        absent: wikiPage(projectId: $project, slug: "Absent") { id }
    }"#;
    const BOTH: &str = r#"query Both($project: ProjectID!, $group: NamespaceID!, $slug: String) {
        currentUser { username }
        wikiPage(projectId: $project, namespaceId: $group, slug: $slug) { id }
    }"#;
    wiki(|owner, _, project| {
        let group = owner.post(
            "/api/v4/groups",
            json!({"name":"Manual team","path":"manual-team","visibility":"private"}),
        );
        let page = owner.post(
            &format!("/api/v4/projects/{}/wikis", project["id"]),
            json!({"title":"Home","content":"Text"}),
        );
        let id = format!("gid://gitlab/WikiPage::Meta/{}", page["wiki_page_meta_id"]);
        let mut variables = json!({
            "project": format!("gid://gitlab/Project/{}", project["id"]),
            "group": format!("gid://gitlab/Group/{}", group["id"])
        });
        let expected = json!({
            "currentUser":{"username":"owner"}, "namespaceOnly":null,
            "existing":{"id":id}, "nullable":{"id":id}, "noContainer":null,
            "noSlug":null, "noProject":null, "absent":null
        });
        assert_eq!(graphql(owner, VALID, variables.clone()), expected);
        for slug in [None, Some("Home")] {
            if let Some(slug) = slug {
                variables["slug"] = json!(slug);
            }
            let response: Value = serde_json::from_str(&owner.expect(
                "POST",
                "/api/graphql",
                Some(json!({"query":BOTH,"variables":variables})),
                200,
            ))
            .unwrap();
            let errors = response["errors"]
                .as_array()
                .expect("conflicting containers");
            assert_eq!(errors.len(), 1);
            assert_eq!(
                errors[0]["message"],
                "Only one of `namespace_id` or `project_id` are allowed."
            );
            assert_eq!(errors[0]["path"], json!(["wikiPage"]));
            assert_eq!(
                response["data"],
                json!({"currentUser":{"username":"owner"},"wikiPage":null})
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn rest_wiki_notes_share_threads_and_permissions_with_graphql() {
    wiki(|owner, member, project| {
        let p = format!("/api/v4/projects/{}", project["id"]);
        let page = owner.post(
            &format!("{p}/wikis"),
            json!({"title":"Home","content":"Text"}),
        );
        let meta = &page["wiki_page_meta_id"];
        let notes = format!("{p}/wiki_pages/{meta}/notes");
        assert_eq!(owner.get(&notes), json!([]));
        let other = owner.post("/api/v4/projects", json!({"name":"other"}));
        owner.expect(
            "GET",
            &format!("/api/v4/projects/{}/wiki_pages/{meta}/notes", other["id"]),
            None,
            404,
        );
        let rest = owner.post(&notes, json!({"body":"Wiki note"}));
        assert_eq!(rest["noteable_id"], *meta);
        assert!(rest["type"].is_null());
        assert_eq!(rest["resolvable"], false);
        assert_eq!(owner.get(&notes), json!([rest]));
        for from_graphql in [false, true] {
            let page = home(owner, &project);
            let id = if from_graphql {
                let note = comment(owner, &page);
                note["id"]
                    .as_str()
                    .unwrap()
                    .strip_prefix("gid://gitlab/Note/")
                    .unwrap()
                    .to_owned()
            } else {
                rest["id"].to_string()
            };
            let path = format!("{notes}/{id}");
            member.expect("PUT", &path, Some(json!({"body":"Denied"})), 403);
            member.expect("DELETE", &path, None, 403);
            assert_eq!(owner.get(&path)["body"], "Wiki note");
            owner.put(&path, json!({"body":"Revised note"}));
            assert_eq!(owner.get(&path)["body"], "Revised note");
            let page = home(owner, &project);
            let note = &page["discussions"]["nodes"][0]["notes"]["nodes"][0];
            assert_eq!(note["id"], format!("gid://gitlab/Note/{id}"));
            assert_eq!(note["body"], "Revised note");
            owner.expect("DELETE", &path, None, 204);
            owner.expect("GET", &path, None, 404);
            assert_eq!(owner.get(&notes), json!([]));
            assert_eq!(home(owner, &project)["discussions"]["nodes"], json!([]));
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn editing_a_wiki_comment_exposes_the_editor_and_preserves_the_author() {
    wiki(|owner, member, project| {
        let p = format!("/api/v4/projects/{}", project["id"]);
        owner.post(
            &format!("{p}/wikis"),
            json!({"title":"Home","content":"Text"}),
        );
        for (author, username) in [(owner, "owner"), (member, "member")] {
            let created = comment(author, &home(author, &project));
            assert!(created["lastEditedAt"].is_string());
            assert!(created["lastEditedBy"].is_null());
            let response = graphql(
                owner,
                r#"mutation updateWikiPageNote($input: UpdateNoteInput!) {
                updateNote(input:$input){note {id body author {username} lastEditedAt lastEditedBy {username}} errors}
            }"#,
                json!({"input":{"id":created["id"],"body":"Revised note"}}),
            );
            let edited = &response["updateNote"]["note"];
            assert_eq!(edited["body"], "Revised note");
            assert!(edited["lastEditedAt"].is_string());
            assert_eq!(edited["author"]["username"], username);
            assert_eq!(edited["lastEditedBy"]["username"], "owner");
            let page = home(owner, &project);
            assert!(
                page["discussions"]["nodes"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|d| &d["notes"]["nodes"][0] == edited)
            );
        }
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn project_wiki_pages_stop_at_the_last_nonempty_page() {
    wiki(|owner, _, project| {
        let pages = format!("/api/v4/projects/{}/wikis", project["id"]);
        let list = |first: i32, after: Value| {
            graphql(
                owner,
                r#"query listProjectWikiPages($fullPath: ID!, $first: Int, $after: String) {
            project(fullPath: $fullPath) { id wikiPages(first: $first, after: $after) {
                nodes { id title slug webUrl } pageInfo { endCursor }
            } }
        }"#,
                json!({"fullPath":project["path_with_namespace"],"first":first,"after":after}),
            )["project"]["wikiPages"]
                .clone()
        };
        assert_eq!(
            list(3, Value::Null),
            json!({"nodes":[],"pageInfo":{"endCursor":null}})
        );
        let create = |title: &str| {
            let row = owner.post(&pages, json!({"title":title,"content":"Text"}));
            json!({"title":title,"slug":title,"id":format!("gid://gitlab/WikiPage::Meta/{}",row["wiki_page_meta_id"]),
            "webUrl":format!("{}/-/wikis/{title}",project["web_url"].as_str().unwrap())})
        };
        let home = create("Home");
        assert_eq!(
            list(3, Value::Null),
            json!({"nodes":[home],"pageInfo":{"endCursor":null}})
        );
        let about = create("About");
        assert_eq!(
            list(1, Value::Null),
            json!({"nodes":[about],"pageInfo":{"endCursor":"MQ=="}})
        );
        assert_eq!(
            list(1, json!("MQ==")),
            json!({"nodes":[home],"pageInfo":{"endCursor":null}})
        );
        assert_eq!(list(0, Value::Null)["nodes"], json!([]));
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn git_wiki_paths_keep_spaces_until_an_api_edit_normalizes_them() {
    wiki(|owner, _, project| {
        let pages = format!("/api/v4/projects/{}/wikis", project["id"]);
        owner.post(&pages, json!({"title":"Home","content":"Text"}));
        let root = tempfile::tempdir().unwrap();
        let clone = root.path().join("wiki");
        super::checked(
            owner
                .user
                .git(root.path())
                .arg("clone")
                .arg(format!("{}/owner/manual.wiki.git", owner.base))
                .arg(&clone),
        );
        let git = |args: &[&str]| super::checked(owner.user.git(&clone).args(args));
        let slug = "a wiki page with spaces in the path";
        let file = clone.join(format!("{slug}.md"));
        let escaped = slug.replace(' ', "%20");
        let normalized = slug.replace(' ', "-");
        for text in ["Initial version", "Text on spaced wiki page"] {
            std::fs::write(&file, text).unwrap();
            git(&["add", "."]);
            git(&["commit", "-m", "Edit page with spaces"]);
            git(&["push", "origin", "HEAD:main"]);
            let rows = owner.get(&format!("{pages}?with_content=true"));
            assert!(
                rows.as_array()
                    .unwrap()
                    .iter()
                    .any(|row| row["slug"] == slug && row["content"] == text)
            );
            assert_eq!(owner.get(&format!("{pages}/{escaped}"))["content"], text);
            owner.expect("GET", &format!("{pages}/{normalized}"), None, 404);
            let html = owner.expect(
                "GET",
                &format!("/owner/manual/-/wikis/{escaped}"),
                None,
                200,
            );
            assert!(html.contains(text));
        }
        let original = format!("{pages}/{escaped}");
        let current = format!("{pages}/{normalized}");
        let sha = String::from_utf8(git(&["rev-parse", "HEAD"])).unwrap();
        let historical = format!("{original}?version={}", sha.trim());
        let before = owner.get(&original);
        let saved = owner.put(
            &original,
            json!({"content":"Rewritten","message":"Update spaced path"}),
        );
        assert_eq!(saved["slug"], normalized);
        assert_eq!(saved["wiki_page_meta_id"], before["wiki_page_meta_id"]);
        assert_eq!(owner.get(&current), saved);
        assert_eq!(owner.get(&original), saved);
        assert_eq!(owner.get(&historical), before);
        git(&["pull", "--ff-only"]);
        assert!(!file.exists());
        assert_eq!(
            std::fs::read_to_string(clone.join(format!("{normalized}.md"))).unwrap(),
            "Rewritten"
        );
        owner.expect("DELETE", &current, None, 204);
        owner.expect("GET", &original, None, 404);
        owner.post(
            &pages,
            json!({"title":normalized,"content":"Unrelated page"}),
        );
        owner.expect("GET", &original, None, 404);
        assert_eq!(owner.get(&historical), before);
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn wiki_discussions_can_be_resolved_only_after_a_reply() {
    wiki(|owner, member, project| {
        let saved = owner.post(
            &format!("/api/v4/projects/{}/wikis", project["id"]),
            json!({"title":"Home","content":"Sample"}),
        );
        let notes = format!(
            "/api/v4/projects/{}/wiki_pages/{}/notes",
            project["id"], saved["wiki_page_meta_id"]
        );
        let page = home(owner, &project);
        let create = |client, discussion: &Value| {
            graphql(client,r#"mutation createWikiPageNote($input: CreateNoteInput!) {
                createNote(input:$input){note {discussion {id resolvable resolved userPermissions {resolveNote}}}}
            }"#,json!({"input":{"noteableId":page["id"],"body":"Wiki note","discussionId":discussion}}))
                ["createNote"]["note"]["discussion"].clone()
        };
        let single = create(owner, &Value::Null);
        let id = &single["id"];
        let current = || home(owner, &project)["discussions"]["nodes"][0].clone();
        assert_eq!(single["resolvable"], false);
        assert_eq!(single["userPermissions"]["resolveNote"], false);
        assert_eq!(current()["resolvable"], false);
        let toggle = |resolve: bool| {
            let query = "mutation ($id:DiscussionID!,$resolve:Boolean!) {
                discussionToggleResolve(input:{id:$id, resolve:$resolve}) { discussion { id resolved } }
            }";
            serde_json::from_str::<Value>(&owner.expect(
                "POST",
                "/api/graphql",
                Some(json!({"query":query,"variables":{"id":id,"resolve":resolve}})),
                200,
            ))
            .unwrap()
        };
        assert_eq!(toggle(true)["errors"].as_array().unwrap().len(), 1);
        assert_eq!(current()["resolved"], false);
        assert_eq!(owner.get(&notes)[0]["resolvable"], false);

        let reply = create(member, id);
        assert_eq!(reply["id"], *id);
        assert_eq!(reply["resolvable"], true);
        assert_eq!(current()["resolvable"], true);
        assert_eq!(owner.get(&notes)[0]["resolvable"], true);
        for resolve in [true, false] {
            let result = toggle(resolve);
            assert!(result["errors"].is_null(), "{result}");
            assert_eq!(
                result["data"]["discussionToggleResolve"]["discussion"]["resolved"],
                resolve
            );
            assert_eq!(current()["resolved"], resolve);
            assert_eq!(owner.get(&notes)[0]["resolved"], resolve);
        }
    });
}
