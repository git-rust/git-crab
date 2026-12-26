use super::{Postgres, checked, request, serve};
use serde_json::{Value, json};
use std::fs;

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn group_emoji_picker_resolves_visible_names_before_pagination() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "emowner");
    let stranger = auth_for(&db, "emstranger");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |body| api(&base, "/api/v4/groups", &owner, "POST", Some(body), 201);
    let parent = create(json!({"name":"icons","path":"icons","visibility":"private"}));
    create(json!({"name":"team","path":"team","parent_id":parent["id"],"visibility":"private"}));
    let picker = |actor, ancestors: bool, cursor: Value| {
        let body = json!({"query":"query getCustomEmoji($after:String,$parents:Boolean!){
            group(fullPath:\"icons/team\"){customEmoji(first:1 after:$after includeAncestorGroups:$parents){
              nodes{id name url external createdAt} pageInfo{endCursor hasNextPage}}}}",
            "variables":{"after":cursor,"parents":ancestors}});
        let reply = api(&base, "/api/graphql", actor, "POST", Some(body), 200);
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"]["group"].clone()
    };
    assert_eq!(
        picker(&owner, true, Value::Null),
        json!({"customEmoji":{"nodes":[],"pageInfo":{"hasNextPage":false,"endCursor":null}}})
    );
    checked(std::process::Command::new("psql").args([
        "-Xq","-v","ON_ERROR_STOP=1",db.dsn.as_str(),"-c",
        "INSERT INTO custom_emoji(namespace_id,name,file,creator)
         SELECT n.id,e.name,'https://cdn.example.org/'||e.icon,'emowner'
         FROM (VALUES ('icons','a','parent'),('icons/team','a','child'),('icons','b','other')) AS e(path,name,icon)
         JOIN namespaces n ON n.full_path=e.path",
    ]));
    assert_eq!(picker(&stranger, true, Value::Null), Value::Null);
    let local = picker(&owner, false, Value::Null);
    assert_eq!(
        local["customEmoji"]["nodes"][0]["url"],
        "https://cdn.example.org/child"
    );
    assert_eq!(local["customEmoji"]["pageInfo"]["hasNextPage"], false);
    assert_eq!(picker(&owner, false, json!("")), local);
    let first = picker(&owner, true, Value::Null);
    assert_eq!(first["customEmoji"]["nodes"], local["customEmoji"]["nodes"]);
    assert_eq!(first["customEmoji"]["pageInfo"]["hasNextPage"], true);
    let last = picker(
        &owner,
        true,
        first["customEmoji"]["pageInfo"]["endCursor"].clone(),
    );
    assert_eq!(last["customEmoji"]["nodes"][0]["name"], "b");
    assert_eq!(last["customEmoji"]["pageInfo"]["hasNextPage"], false);
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn project_boards_preserve_roles_pagination_and_saved_records() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let reporter = credential("reporter");
    let outsider = credential("outsider");
    let (app, base) = serve(postgres.forge(), root.path());

    let call = |path: &str, options: &[&str], expected: u16| {
        let (status, body) = request(&base, &format!("/api/v4{path}"), options);
        assert_eq!(status, expected, "{path}: {body}");
        if status == 204 {
            assert!(body.is_empty());
            Value::Null
        } else {
            serde_json::from_str::<Value>(&body).unwrap()
        }
    };
    let post = |path: &str, auth: &str, payload: Value, expected: u16| {
        call(
            path,
            &["--header", auth, "--json", &payload.to_string()],
            expected,
        )
    };
    let group = post("/groups", &owner, json!({"name":"team","path":"team"}), 201);
    let namespace = post(
        "/groups",
        &owner,
        json!({"name":"sub","path":"sub","parent_id":group["id"]}),
        201,
    );
    let group_id = &group["id"];
    post(
        &format!("/groups/{group_id}/members"),
        &owner,
        json!({"username":"reporter","access_level":20}),
        201,
    );
    let project = post(
        "/projects",
        &owner,
        json!({"name":"demo","namespace_id":namespace["id"],"visibility":"private"}),
        201,
    );
    let public = post(
        "/projects",
        &owner,
        json!({"name":"public","visibility":"public"}),
        201,
    );
    let project_path = format!("/projects/{}", project["id"]);
    let path = format!("{project_path}/boards");
    let public_path = format!("/projects/{}/boards", public["id"]);

    call(&path, &[], 401);
    call(&path, &["--header", &outsider], 404);
    assert_eq!(call(&path, &["--header", &reporter], 200), json!([]));
    assert_eq!(call(&public_path, &["--header", &outsider], 200), json!([]));
    post(&public_path, &outsider, json!({"name":"Outsider"}), 403);
    post(&path, &outsider, json!({"name":"Outsider"}), 404);
    post(&path, &owner, json!({"name":" \t "}), 400);
    post(&path, &owner, json!({"name":"é".repeat(256)}), 400);

    let name = format!(" {} ", "é".repeat(253));
    let first = post(
        &path,
        &reporter,
        json!({"name":name,"hide_backlog_list":true}),
        201,
    );
    let second = call(
        &path,
        &[
            "--header",
            &owner,
            "--data-urlencode",
            &format!("name={name}"),
        ],
        201,
    );
    assert_ne!(first["id"], second["id"]);
    assert_eq!(first["name"], name);
    assert_eq!(first["hide_backlog_list"], false);
    assert_eq!(first["hide_closed_list"], false);
    assert_eq!(first["lists"], json!([]));
    assert_eq!(first["project"]["id"], project["id"]);
    assert_eq!(first["project"]["path_with_namespace"], "team/sub/demo");
    assert_eq!(first["project"]["description"], Value::Null);
    assert!(first["project"].get("permissions").is_none());
    assert_eq!(
        call(
            "/projects/team%2Fsub%2Fdemo/boards?per_page=1&page=2",
            &["--header", &reporter],
            200
        ),
        json!([second]),
    );
    let detail = format!("{path}/{}", first["id"]);
    call(
        &format!("{public_path}/{}", first["id"]),
        &["--header", &owner],
        404,
    );
    let edit = |path: &str, auth: &str, payload: Value, expected: u16| {
        call(
            path,
            &[
                "--header",
                auth,
                "--request",
                "PUT",
                "--json",
                &payload.to_string(),
            ],
            expected,
        )
    };
    let changed = edit(
        &detail,
        &reporter,
        json!({"name":"Updated","hide_backlog_list":true,"hide_closed_list":true}),
        200,
    );
    assert_eq!(changed["id"], first["id"]);
    assert_eq!(changed["name"], "Updated");
    assert_eq!(changed["hide_backlog_list"], true);
    assert_eq!(changed["hide_closed_list"], true);
    assert_eq!(edit(&detail, &reporter, json!({}), 200), changed);
    edit(&detail, &reporter, json!({"name":" "}), 400);
    edit(&detail, &outsider, json!({"name":"Forbidden"}), 404);
    edit(
        &format!("{public_path}/{}", first["id"]),
        &owner,
        json!({"name":"Wrong project"}),
        404,
    );
    let graphql = |credential: &str, query: &str, variables: Value| {
        let input = json!({"query":query,"variables":variables}).to_string();
        let (status, response) = request(
            &base,
            "/api/graphql",
            &["--header", credential, "--json", &input],
        );
        assert_eq!(status, 200);
        let response: Value = serde_json::from_str(&response).unwrap();
        assert!(response.get("errors").is_none(), "{response}");
        response["data"].clone()
    };
    let picker = "query project_boards($fullPath: ID!) {
        project(fullPath: $fullPath) { id boards { nodes { id name } } }
    }";
    let select = "query ProjectBoard($fullPath: ID!, $boardId: BoardID!) {
        namespace: project(fullPath: $fullPath) { id board(id: $boardId) { ...BoardScopeFragment } }
    } fragment BoardScopeFragment on Board { id name hideBacklogList hideClosedList }";
    let full_path = json!({"fullPath":"team/sub/demo"});
    let first_gid = format!("gid://gitlab/Board/{}", first["id"]);
    let second_gid = format!("gid://gitlab/Board/{}", second["id"]);
    let picked = graphql(&reporter, picker, full_path.clone());
    assert_eq!(
        picked["project"]["boards"]["nodes"],
        json!([{"id":second_gid,"name":second["name"]},{"id":first_gid,"name":"Updated"}]),
    );
    let selected = graphql(
        &reporter,
        select,
        json!({"fullPath":"team/sub/demo","boardId":first_gid}),
    );
    assert_eq!(
        selected["namespace"]["board"],
        json!({"id":first_gid,"name":"Updated","hideBacklogList":true,"hideClosedList":true}),
    );
    let outside = post(&public_path, &owner, json!({"name":"Other project"}), 201);
    let outside_gid = format!("gid://gitlab/Board/{}", outside["id"]);
    let invalid = graphql(
        &reporter,
        select,
        json!({"fullPath":"team/sub/demo","boardId":outside_gid}),
    );
    assert!(invalid["namespace"]["board"].is_null());
    assert_eq!(
        graphql(&outsider, picker, full_path),
        json!({"project":null})
    );
    let second_detail = format!("{path}/{}", second["id"]);
    let lists = format!("{detail}/lists");
    let labels = format!("{project_path}/labels");
    let urgent = post(
        &labels,
        &owner,
        json!({"name":"Urgent","color":"#990000","description":"Ordinary queue"}),
        201,
    );
    let review = post(
        &labels,
        &owner,
        json!({"name":"Review","color":"#ffeecc","description":"<unsafe>"}),
        201,
    );
    let foreign = post(
        &format!("/projects/{}/labels", public["id"]),
        &owner,
        json!({"name":"Foreign","color":"#999999"}),
        201,
    );
    assert_eq!(call(&lists, &["--header", &reporter], 200), json!([]));
    call(&lists, &["--header", &outsider], 404);
    assert_eq!(
        post(&lists, &reporter, json!({"label_id":foreign["id"]}), 400),
        json!({"message":{"error":"Label not found"}}),
    );
    let first_list = post(&lists, &reporter, json!({"label_id":urgent["id"]}), 201);
    let second_list = post(&lists, &reporter, json!({"label_id":review["id"]}), 201);
    assert_eq!(first_list["position"], 0);
    assert_eq!(first_list["label"]["text_color"], "#FFFFFF");
    assert_eq!(second_list["position"], 1);
    assert_eq!(second_list["label"]["text_color"], "#1F1E24");
    assert_eq!(second_list["label"]["description_html"], "&lt;unsafe&gt;");
    assert_eq!(
        post(&lists, &reporter, json!({"label_id":urgent["id"]}), 400),
        json!({"message":{"error":"Label has already been taken"}}),
    );
    let list_id = &first_list["id"];
    assert_eq!(
        call(&format!("{lists}/{list_id}"), &["--header", &reporter], 200),
        first_list
    );
    call(
        &format!("{second_detail}/lists/{list_id}"),
        &["--header", &reporter],
        404,
    );
    assert_eq!(
        call(
            &format!("{lists}?per_page=1&page=2"),
            &["--header", &reporter],
            200
        ),
        json!([second_list]),
    );
    let embedded = json!([first_list, second_list]);
    assert_eq!(
        call(&detail, &["--header", &reporter], 200)["lists"],
        embedded
    );
    assert_eq!(edit(&detail, &reporter, json!({}), 200)["lists"], embedded);
    let label_query = "query ProjectBoardLabelLists($fullPath: ID!, $boardId: BoardID!, $listId: ListID) {
        project(fullPath: $fullPath) { id board(id: $boardId) { id hideBacklogList
            lists(id: $listId) { nodes { ...BoardListFragment } } } }
    } fragment BoardListFragment on BoardList {
        id title position listType collapsed label { id title color textColor description descriptionHtml }
    }";
    let args = json!({"fullPath":"team/sub/demo","boardId":first_gid});
    let listed = graphql(&reporter, label_query, args.clone());
    let nodes = listed["project"]["board"]["lists"]["nodes"]
        .as_array()
        .unwrap();
    assert_eq!(nodes.len(), 2);
    assert_eq!(
        nodes[0],
        json!({
            "id":format!("gid://gitlab/List/{}",first_list["id"]),
            "title":"Urgent","position":0,"listType":"label","collapsed":false,
            "label":{"id":format!("gid://gitlab/ProjectLabel/{}",urgent["id"]),
                "title":"Urgent","color":"#990000","textColor":"#FFFFFF",
                "description":"Ordinary queue","descriptionHtml":"Ordinary queue"}
        })
    );
    let mut selected = args.clone();
    selected["listId"] = nodes[0]["id"].clone();
    assert_eq!(
        graphql(&reporter, label_query, selected)["project"]["board"]["lists"]["nodes"],
        json!([nodes[0]])
    );
    let other_list = post(
        &format!("{second_detail}/lists"),
        &reporter,
        json!({"label_id":urgent["id"]}),
        201,
    );
    let mut foreign_scope = args.clone();
    foreign_scope["listId"] = json!(format!("gid://gitlab/List/{}", other_list["id"]));
    assert_eq!(
        graphql(&reporter, label_query, foreign_scope)["project"]["board"]["lists"]["nodes"],
        json!([])
    );
    assert_eq!(
        graphql(&outsider, label_query, args),
        json!({"project":null})
    );
    let sprint = post(
        &format!("{project_path}/milestones"),
        &owner,
        json!({"title":"Sprint Alpha"}),
        201,
    );
    let issue_path = format!("{project_path}/issues");
    let card = |title: &str, labels: &str, confidential: bool| {
        post(
            &issue_path,
            &owner,
            json!({
                "title":title,"labels":labels,"milestone_id":sprint["id"],"confidential":confidential,
            }),
            201,
        )
    };
    let normal = card("Visible card", "Urgent,Review", false);
    card("Missing secondary label", "Urgent", false);
    let matching_private = card("Confidential card", "Urgent,Review", true);
    let closed = card("Closed card", "Urgent,Review", false);
    edit(
        &format!("{issue_path}/{}", closed["iid"]),
        &owner,
        json!({"state_event":"close"}),
        200,
    );
    post(
        &issue_path,
        &owner,
        json!({"title":"Missing milestone","labels":"Urgent,Review"}),
        201,
    );
    let cards_query = "query ProjectBoardCards($fullPath: ID!, $boardId: BoardID!, $listId: ListID, $after: String) {
        project(fullPath: $fullPath) { board(id: $boardId) {
            lists(id: $listId) { nodes { issues(first: 1, after: $after,
                filters: {labelName: [\"Review\"], milestoneTitle: \"Sprint Alpha\"}) {
                nodes { id iid title confidential workItemType { id name iconName } } pageInfo { endCursor hasNextPage }
            } } } } }
    }";
    let card_args = json!({
        "fullPath":"team/sub/demo","boardId":first_gid,
        "listId":format!("gid://gitlab/List/{}",first_list["id"]),
    });
    let cards_at = |reply: &Value| reply["project"]["board"]["lists"]["nodes"][0]["issues"].clone();
    let issue_type =
        json!({"id":"gid://gitlab/WorkItems::Type/1","name":"Issue","iconName":"work-item-issue"});
    let first_page = cards_at(&graphql(&reporter, cards_query, card_args.clone()));
    assert_eq!(
        first_page["nodes"],
        json!([{"id":format!("gid://gitlab/Issue/{}",normal["id"]),
            "iid":normal["iid"].to_string(),"title":"Visible card","confidential":false,"workItemType":issue_type}]),
    );
    assert_eq!(first_page["pageInfo"]["hasNextPage"], true);
    let mut next_args = card_args.clone();
    next_args["after"] = first_page["pageInfo"]["endCursor"].clone();
    let next_page = cards_at(&graphql(&reporter, cards_query, next_args));
    assert_eq!(
        next_page["nodes"],
        json!([{"id":format!("gid://gitlab/Issue/{}",matching_private["id"]),
            "iid":matching_private["iid"].to_string(),"title":"Confidential card","confidential":true,"workItemType":issue_type}]),
    );
    assert_eq!(next_page["pageInfo"]["hasNextPage"], false);
    assert_eq!(
        graphql(&outsider, cards_query, card_args),
        json!({"project":null})
    );
    let third_label = post(
        &labels,
        &owner,
        json!({"name":"Done","color":"#000000"}),
        201,
    );
    let mut third_list = post(
        &lists,
        &reporter,
        json!({"label_id":third_label["id"]}),
        201,
    );
    let first_list_path = format!("{lists}/{}", first_list["id"]);
    let second_list_path = format!("{lists}/{}", second_list["id"]);
    let move_list = |target: &str, credential: &str, position: i64, expected: u16| {
        edit(target, credential, json!({"position":position}), expected)
    };
    let moved = move_list(&first_list_path, &reporter, 2, 200);
    assert_eq!(moved["position"], 2);
    let after_move = call(&lists, &["--header", &reporter], 200);
    let ids = after_move
        .as_array()
        .unwrap()
        .iter()
        .map(|list| &list["id"])
        .collect::<Vec<_>>();
    assert_eq!(
        ids,
        [&second_list["id"], &third_list["id"], &first_list["id"]]
    );
    let alias = format!(
        "/projects/team%2Fsub%2Fdemo/boards/{}/lists/{list_id}",
        first["id"]
    );
    assert_eq!(move_list(&alias, &reporter, 0, 200), first_list);
    for position in [-1, 0, 3] {
        assert_eq!(
            move_list(&first_list_path, &reporter, position, 400),
            json!({"message":{"error":"List could not be moved!"}}),
        );
    }
    move_list(&first_list_path, &outsider, 2, 404);
    move_list(
        &format!("{second_detail}/lists/{list_id}"),
        &reporter,
        1,
        404,
    );
    let foreign_item = format!("{public_path}/{}/lists/{list_id}", first["id"]);
    move_list(&foreign_item, &owner, 1, 404);
    let deletion = ["--header", &reporter, "--request", "DELETE"];
    call(
        &foreign_item,
        &["--header", &owner, "--request", "DELETE"],
        404,
    );
    call(
        &first_list_path,
        &["--header", &outsider, "--request", "DELETE"],
        404,
    );
    call(&second_list_path, &deletion, 204);
    call(&second_list_path, &deletion, 404);
    third_list["position"] = json!(1);
    let embedded = json!([first_list, third_list]);
    assert_eq!(call(&lists, &["--header", &reporter], 200), embedded);
    call(&second_detail, &deletion, 204);
    call(&second_detail, &deletion, 404);
    call(&second_detail, &["--header", &reporter], 404);
    call(
        &format!("{project_path}/archive"),
        &["--header", &owner, "-X", "POST"],
        201,
    );
    post(&path, &owner, json!({"name":"Archived"}), 403);
    edit(&detail, &reporter, json!({"name":"Archived"}), 403);
    call(&detail, &deletion, 403);
    post(&lists, &reporter, json!({"label_id":urgent["id"]}), 403);
    move_list(&first_list_path, &reporter, 1, 403);
    call(&first_list_path, &deletion, 403);

    drop(app);
    let (_app, restarted) = serve(postgres.forge(), root.path());
    let (status, body) = request(
        &restarted,
        &format!("/api/v4{detail}"),
        &["--header", &reporter],
    );
    assert_eq!(status, 200, "{body}");
    let saved: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(saved["id"], first["id"]);
    assert_eq!(saved["name"], changed["name"]);
    assert_eq!(saved["hide_backlog_list"], true);
    assert_eq!(saved["hide_closed_list"], true);
    assert_eq!(saved["lists"], embedded);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn nested_group_boards_keep_card_scope_filters_and_membership() {
    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let credential = |user: &str| {
        let token =
            String::from_utf8(checked(postgres.forge().args(["create-user", user]))).unwrap();
        let file = root.path().join(user);
        fs::write(&file, format!("Authorization: Bearer {}\n", token.trim())).unwrap();
        format!("@{}", file.display())
    };
    let owner = credential("owner");
    let planner = credential("planner");
    let guest = credential("guest");
    let (_app, base) = serve(postgres.forge(), root.path());
    let call = |method: &str, path: &str, actor: &str, body: Option<Value>, expected| {
        let data = body.map(|body| body.to_string());
        let mut args = vec!["--request", method, "--header", actor];
        if let Some(data) = data.as_deref() {
            args.extend(["--json", data]);
        }
        let (status, response) = request(&base, path, &args);
        assert_eq!(status, expected, "{method} {path}: {response}");
        if response.is_empty() {
            Value::Null
        } else {
            serde_json::from_str::<Value>(&response).unwrap()
        }
    };
    let post = |path: &str, body| call("POST", &format!("/api/v4{path}"), &owner, Some(body), 201);
    let get = |path: &str, actor: &str, status| {
        call("GET", &format!("/api/v4{path}"), actor, None, status)
    };
    let group = post(
        "/groups",
        json!({"name":"planning","path":"planning","visibility":"private"}),
    );
    let g = format!("/groups/{}", group["id"]);
    let nested = post(
        "/groups",
        json!({"name":"nested","path":"nested","visibility":"private","parent_id":group["id"]}),
    );
    for (name, level) in [("planner", 15), ("guest", 10)] {
        post(
            &format!("{g}/members"),
            json!({"username":name,"access_level":level}),
        );
    }
    let project = post(
        "/projects",
        json!({"name":"fixture","namespace_id":nested["id"],"visibility":"private","initialize_with_readme":true}),
    );
    let p = format!("/projects/{}", project["id"]);
    let unrelated = post(
        "/projects",
        json!({"name":"elsewhere","visibility":"public"}),
    );
    post(
        &format!("/projects/{}/issues", unrelated["id"]),
        json!({"title":"Target outside group","labels":"Triage"}),
    );
    let triage = post(
        &format!("{g}/labels"),
        json!({"name":"Triage","color":"#fbca04"}),
    );
    let review = post(
        &format!("{g}/labels"),
        json!({"name":"Review","color":"#1d76db"}),
    );
    let sprint = post(&format!("{g}/milestones"), json!({"title":"Parent Sprint"}));
    let first = post(
        &format!("{p}/issues"),
        json!({"title":"Target ordinary","labels":"Triage,Keep","milestone_id":sprint["id"]}),
    );
    let secret = post(
        &format!("{p}/issues"),
        json!({"title":"Target confidential","labels":"Triage,Keep","milestone_id":sprint["id"],"confidential":true}),
    );
    assert_eq!(
        get(
            &format!("{p}/milestones?include_ancestors=true"),
            &guest,
            200
        )[0]["id"],
        sprint["id"]
    );
    assert_eq!(
        get(&format!("{p}/labels?search=Triage"), &guest, 200)[0]["id"],
        triage["id"]
    );
    let graphql = |actor: &str, query: &str, variables| {
        let response = call(
            "POST",
            "/api/graphql",
            actor,
            Some(json!({"query":query,"variables":variables})),
            200,
        );
        assert!(response.get("errors").is_none(), "{response}");
        response["data"].clone()
    };
    let created = graphql(
        &planner,
        "mutation($input:CreateBoardInput!){createBoard(input:$input){board{id} errors}}",
        json!({"input":{"groupPath":"planning","name":"Board"}}),
    );
    assert_eq!(created["createBoard"]["errors"], json!([]));
    let board = created["createBoard"]["board"]["id"].as_str().unwrap();
    let gid = |value: &Value| format!("gid://gitlab/List/{value}");
    let route = format!("{g}/boards/{}/lists", board.rsplit('/').next().unwrap());
    let source = post(&route, json!({"label_id":triage["id"]}));
    let target = post(&route, json!({"label_id":review["id"]}));
    let list_view = "query($board:BoardID!,$list:ListID!,$after:String){
        group(fullPath:\"planning\"){board(id:$board){lists(id:$list,
          issueFilters:{search:\"Target\",milestoneTitle:\"Parent Sprint\",labelName:[\"Keep\"]}) {
           nodes{issues(first:1,after:$after){count nodes{iid title confidential}
             pageInfo{endCursor hasNextPage}}}}}}}";
    let page = |actor: &str, list: &Value, cursor: Value| {
        graphql(
            actor,
            list_view,
            json!({"board":board,"list":gid(list),"after":cursor}),
        )
    };
    let visible =
        |payload: &Value| payload["group"]["board"]["lists"]["nodes"][0]["issues"].clone();
    let guest_page = visible(&page(&guest, &source["id"], Value::Null));
    assert_eq!(guest_page["count"], 1);
    assert_eq!(guest_page["nodes"][0]["title"], first["title"]);
    let planner_page = visible(&page(&planner, &source["id"], Value::Null));
    assert_eq!(planner_page["count"], 2);
    assert_eq!(planner_page["pageInfo"]["hasNextPage"], true);
    let second = visible(&page(
        &planner,
        &source["id"],
        planner_page["pageInfo"]["endCursor"].clone(),
    ));
    assert_eq!(second["nodes"][0]["title"], secret["title"]);
    let counts = get(
        &format!("{g}/issues_statistics?labels=Triage&milestone=Parent%20Sprint&search=Target"),
        &guest,
        200,
    );
    assert_eq!(counts["statistics"]["counts"]["all"], 1);
    let moved = graphql(
        &planner,
        "mutation($input:IssueMoveListInput!){
        issueMoveList(input:$input){issue{title milestone{title} labels{nodes{title}}} errors}}",
        json!({"input":{"projectPath":"planning/nested/fixture","iid":first["iid"].to_string(),
           "boardId":board,"fromListId":gid(&source["id"]),"toListId":gid(&target["id"]),"positionInList":0}}),
    );
    assert_eq!(moved["issueMoveList"]["errors"], json!([]));
    assert_eq!(
        moved["issueMoveList"]["issue"]["milestone"]["title"],
        "Parent Sprint"
    );
    assert_eq!(
        moved["issueMoveList"]["issue"]["labels"]["nodes"],
        json!([{"title":"Keep"},{"title":"Review"}])
    );
    post(
        &format!("{p}/repository/files/review.txt"),
        json!({"branch":"proposal","start_branch":"main","content":"Planning fixture","commit_message":"Add review fixture"}),
    );
    let review = post(
        &format!("{p}/merge_requests"),
        json!({"source_branch":"proposal","target_branch":"main","title":"Target review"}),
    );
    call(
        "PUT",
        &format!("/api/v4{p}/merge_requests/{}", review["iid"]),
        &owner,
        Some(json!({"labels":"Review","milestone_id":sprint["id"]})),
        200,
    );
    let reviews = format!(
        "{g}/merge_requests?search=Target&labels=Review&milestone=Parent%20Sprint&order_by=created_at&per_page=1"
    );
    let matched = get(&reviews, &owner, 200);
    assert_eq!(matched[0]["id"], review["id"]);
    assert_eq!(matched[0]["milestone"]["id"], sprint["id"]);
    assert_eq!(get(&reviews, &guest, 200), json!([]));
    let board_path = format!(
        "/groups/planning/-/boards/{}",
        board.rsplit('/').next().unwrap()
    );
    assert_eq!(request(&base, &board_path, &["--header", &planner]).0, 200);
    let planner_id = get("/user", &planner, 200)["id"].clone();
    call(
        "DELETE",
        &format!("/api/v4{g}/members/{planner_id}"),
        &owner,
        None,
        204,
    );
    assert_eq!(
        page(&planner, &target["id"], Value::Null)["group"],
        Value::Null
    );
    assert_eq!(request(&base, &board_path, &["--header", &planner]).0, 404);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn planning_connections_filter_inherited_items_before_pagination() {
    use super::deploy_keys::{api, auth_for};
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let owner = auth_for(&db, "planner");
    let stranger = auth_for(&db, "observer");
    let (_app, base) = serve(db.forge(), root.path());
    let create = |path: &str, body| {
        api(
            &base,
            &format!("/api/v4/{path}"),
            &owner,
            "POST",
            Some(body),
            201,
        )
    };
    let parent = create(
        "groups",
        json!({"name":"sprints","path":"sprints","visibility":"public"}),
    );
    let child = create(
        "groups",
        json!({"name":"team","path":"team","visibility":"private","parent_id":parent["id"]}),
    );
    let project = create(
        "projects",
        json!({"name":"delivery","visibility":"private","namespace_id":child["id"]}),
    );
    let group = format!("groups/{}", parent["id"]);
    let nested = format!("groups/{}", child["id"]);
    let repo = format!("projects/{}", project["id"]);
    for (scope, name) in [(&group, "Parent"), (&nested, "Child"), (&repo, "Local")] {
        create(
            &format!("{scope}/labels"),
            json!({"name":name,"color":"#123456","description":"Common"}),
        );
    }
    let first = create(&format!("{group}/milestones"), json!({"title":"No date"}));
    create(
        &format!("{nested}/milestones"),
        json!({"title":"Expired","due_date":"2000-01-01"}),
    );
    let local = create(
        &format!("{repo}/milestones"),
        json!({"title":"Delivery","description":"Release cycle",
        "start_date":"2099-03-01","due_date":"2099-03-31"}),
    );
    let graph = |actor, query: &str, variables| {
        let body = json!({"query":query,"variables":variables});
        let reply = api(&base, "/api/graphql", actor, "POST", Some(body), 200);
        assert!(reply.get("errors").is_none(), "{reply}");
        reply["data"].clone()
    };
    let query = r#"query($after:String,$state:MilestoneStateEnum) {
        group(fullPath:"sprints") {
            labels(includeDescendantGroups:true) { nodes { title } }
            groupsOnly: labels(includeDescendantGroups:true,onlyGroupLabels:true) { nodes { title } }
            milestones(includeDescendants:true,sort:EXPIRED_LAST_DUE_DATE_ASC,state:$state,first:1,after:$after) {
                nodes { id title state projectMilestone }
                pageInfo { hasPreviousPage hasNextPage endCursor }
            }
        }
        private: group(fullPath:"sprints/team") { id }
        project(fullPath:"sprints/team/delivery") {
            labels(searchTerm:"common",searchIn:TITLE,includeAncestorGroups:true,fuzzySearch:true) { nodes { title } }
            inherited:labels(searchTerm:"common",searchIn:DESCRIPTION,includeAncestorGroups:true) { nodes { title } }
            milestones(searchTitle:"liv",includeAncestors:true,state:$state) {
                edges { node { iid title description startDate dueDate webPath } }
            }
        }
    }"#;
    let active = json!({"state":"active"});
    let hidden = graph(&stranger, query, active.clone());
    assert_eq!(hidden["private"], Value::Null);
    assert_eq!(hidden["project"], Value::Null);
    assert_eq!(
        hidden["group"]["labels"]["nodes"],
        json!([{"title":"Parent"}])
    );
    assert_eq!(
        hidden["group"]["milestones"]["nodes"],
        json!([{
            "id":format!("gid://gitlab/Milestone/{}",first["id"]),"title":"No date","state":"active","projectMilestone":false
        }])
    );
    assert_eq!(
        hidden["group"]["milestones"]["pageInfo"]["hasNextPage"],
        false
    );
    let visible = graph(&owner, query, active);
    let all = json!([{"title":"Child"},{"title":"Local"},{"title":"Parent"}]);
    assert_eq!(visible["group"]["labels"]["nodes"], all);
    assert_eq!(
        visible["group"]["groupsOnly"]["nodes"],
        json!([{"title":"Child"},{"title":"Parent"}])
    );
    assert_eq!(visible["project"]["labels"]["nodes"], json!([]));
    assert_eq!(visible["project"]["inherited"]["nodes"], all);
    assert_eq!(
        visible["project"]["milestones"]["edges"],
        json!([{"node":{
            "iid":local["iid"].to_string(),"title":"Delivery","description":"Release cycle",
            "startDate":"2099-03-01","dueDate":"2099-03-31",
            "webPath":format!("/sprints/team/delivery/-/milestones/{}",local["iid"])
        }}])
    );
    let page = &visible["group"]["milestones"];
    assert_eq!(page["nodes"][0]["title"], "Delivery");
    assert_eq!(page["pageInfo"]["hasNextPage"], true);
    let next = graph(
        &owner,
        query,
        json!({"after":page["pageInfo"]["endCursor"]}),
    );
    let page = &next["group"]["milestones"];
    assert_eq!(page["nodes"][0]["title"], "No date");
    assert_eq!(page["pageInfo"]["hasPreviousPage"], true);
    let last = graph(
        &owner,
        query,
        json!({"after":page["pageInfo"]["endCursor"]}),
    );
    assert_eq!(last["group"]["milestones"]["nodes"][0]["title"], "Expired");
    assert_eq!(
        last["group"]["milestones"]["pageInfo"]["hasNextPage"],
        false
    );
    let path = format!("/api/v4/{repo}/milestones/{}", local["id"]);
    api(
        &base,
        &path,
        &owner,
        "PUT",
        Some(json!({"state_event":"close"})),
        200,
    );
    let closed = graph(&owner, query, json!({"state":"closed"}));
    assert_eq!(closed["group"]["milestones"]["nodes"][0]["state"], "closed");
    assert_eq!(
        closed["group"]["milestones"]["pageInfo"]["hasNextPage"],
        false
    );
}
