#[path = "work_item_widgets/design_annotations.rs"]
mod design_annotations;

use super::{paired::with_project, request};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

const DENIED: &str = "The resource that you are attempting to access does not exist or you don't have permission to perform this action";

const FEATURES: &str = r#"
query resources($fullPath: ID!, $iid: String!) {
  namespace(fullPath: $fullPath) {
    workItem(iid: $iid) {
      id
      features {
        emailParticipants { type emailParticipants { nodes { email } } }
        linkedResources { type linkedResources { nodes { url } } }
      }
    }
  }
}
"#;

const DESIGNS: &str = r#"
query getWorkItemDesignList($id: WorkItemID!, $atVersion: DesignManagementVersionID) {
  workItem(id: $id) {
    features {
      designs {
        type
        designCollection {
          copyState
          designs(atVersion: $atVersion) {
            nodes {
              id event filename notesCount image imageV432x230 description descriptionHtml fullPath
              currentUserTodos(state: pending) { nodes { id } }
              diffRefs { ... on DiffRefs { baseSha startSha headSha } }
            }
          }
          versions { nodes { ... on DesignVersion { id sha createdAt author { id name avatarUrl } } } }
        }
      }
    }
  }
}
"#;

const WIDGETS: &str = r#"
query resources($id: WorkItemID!) {
  workItem(id: $id) {
    widgets(onlyTypes: [LINKED_RESOURCES, EMAIL_PARTICIPANTS]) {
      type
      ... on WorkItemWidgetLinkedResources { linkedResources { nodes { url } } }
      ... on WorkItemWidgetEmailParticipants { emailParticipants { nodes { email } } }
    }
  }
}
"#;

const DEFINITIONS: &str = r#"
query definitions($id: WorkItemID!) {
  workItem(id: $id) {
    workItemType { widgetDefinitions { type } }
    widgets(onlyTypes: [DESIGNS, EMAIL_PARTICIPANTS, LINKED_ITEMS, LINKED_RESOURCES, TIME_TRACKING]) {
      type
    }
  }
}
"#;

const TREE: &str = r#"
query Tree($id: WorkItemID!) {
  workItem(id: $id) {
    userPermissions { createNote }
    workItemType {
      widgetDefinitions {
        type
        ... on WorkItemWidgetDefinitionHierarchy {
          allowedChildTypes { nodes { name } }
          allowedParentTypes { nodes { name } }
          autoExpandTreeOnMove propagatesMilestone
        }
      }
    }
    features {
      hierarchy {
        type hasChildren hasParent
        parent { iid }
        children(first: 50, after: "") { count nodes { iid } }
        depthLimitReachedByType { workItemType { name } depthLimitReached }
        rolledUpCountsByType { workItemType { name } countsByState { opened all closed } }
      }
      notifications { type subscribed }
      errorTracking { type identifier }
      notes { discussionLocked }
    }
  }
}
"#;

const SET_PARENT: &str = r#"
mutation($input: WorkItemUpdateInput!) {
  workItemUpdate(input: $input) { workItem { iid } errors }
}
"#;

#[derive(Clone, Copy)]
struct Client<'a> {
    base: &'a str,
    auth: Option<&'a NamedTempFile>,
}

impl Client<'_> {
    // Keep anonymous reads and validation error bodies in the same assertions as signed requests.
    fn call(self, method: &str, path: &str, payload: Value, expected: u16) -> Value {
        let header = self.auth.map(|file| format!("@{}", file.path().display()));
        let mut args = vec!["-X", method];
        if let Some(value) = &header {
            args.extend(["-H", value]);
        }
        let body = payload.to_string();
        if !payload.is_null() {
            args.extend(["--json", &body]);
        }
        let (status, result) = request(self.base, path, &args);
        assert_eq!(status, expected, "unexpected {method} status");
        if result.is_empty() || status > 400 {
            return Value::Null;
        }
        serde_json::from_str(&result).unwrap()
    }

    fn get(self, path: &str) -> Value {
        self.call("GET", path, Value::Null, 200)
    }
    fn post(self, path: &str, data: Value) -> Value {
        self.call("POST", path, data, 201)
    }
    fn put(self, path: &str, data: Value) -> Value {
        self.call("PUT", path, data, 200)
    }

    fn graphql(self, doc: &str, variables: Value) -> Value {
        self.call(
            "POST",
            "/api/graphql",
            json!({"query":doc,"variables":variables}),
            200,
        )
    }

    fn data(self, doc: &str, variables: Value) -> Value {
        let result = self.graphql(doc, variables);
        assert!(result.get("errors").is_none(), "{result}");
        result["data"].clone()
    }

    fn item(self, doc: &str, row: &Value) -> Value {
        self.data(doc, json!({"id":gid(row)}))["workItem"].clone()
    }

    fn features(self, row: &Value) -> Value {
        self.item(TREE, row)["features"].clone()
    }

    fn set_parent(self, row: &Value, parent: Option<&Value>, denied: bool) {
        let input = json!({"id":gid(row),"hierarchyWidget":{"parentId":parent.map(gid)}});
        let result = self.data(SET_PARENT, json!({"input":input}));
        let change = &result["workItemUpdate"];
        if denied {
            assert_eq!(change["workItem"], Value::Null);
            assert!(!change["errors"].as_array().unwrap().is_empty());
        } else {
            assert_eq!(
                *change,
                json!({"workItem":{"iid":row["iid"].to_string()},"errors":[]})
            );
        }
    }

    fn command(self, path: &str, body: &str) -> Value {
        self.call("POST", path, json!({"body":body}), 202)["summary"].clone()
    }
}

fn gid(row: &Value) -> String {
    format!("gid://gitlab/WorkItem/{}", row["id"])
}

struct Fixture<'a> {
    owner: Client<'a>,
    peer: Client<'a>,
    anonymous: Client<'a>,
    scope: String,
    full_path: &'a Value,
    user_id: Value,
}

impl Fixture<'_> {
    fn grant_guest(&self) {
        self.owner.post(
            &format!("{}/members", self.scope),
            json!({"user_id":self.user_id,"access_level":10}),
        );
    }

    fn role(&self, level: i32) {
        self.owner
            .put(&self.membership(), json!({"access_level":level}));
    }

    fn membership(&self) -> String {
        format!("{}/members/{}", self.scope, self.user_id)
    }

    fn revoke(&self) {
        self.owner
            .call("DELETE", &self.membership(), Value::Null, 204);
    }

    fn resources(&self) {
        let (owner, peer, anonymous) = (self.owner, self.peer, self.anonymous);
        let issues = format!("{}/issues", self.scope);
        let zoom = "https://zoom.us/j/55512345678";
        let email = "reporter@example.test";
        let masked = "re*****@e*****.t**";
        let description = format!("![upload](/uploads/example.png)\n{zoom}\n{email}");
        let row = owner.post(
            &issues,
            json!({"title":"Resources","description":description}),
        );
        let route = format!("{issues}/{}", row["iid"]);
        let notes = format!("{route}/notes");
        let read = |actor: Client<'_>, item: &Value| {
            let vars = json!({"fullPath":self.full_path,"iid":item["iid"].to_string()});
            actor.data(FEATURES, vars)["namespace"]["workItem"].clone()
        };
        let check = |actor, address: Option<&str>, meeting: Option<&str>| {
            let item = read(actor, &row);
            assert_eq!(item["id"], gid(&row));
            let emails: Vec<_> = address
                .into_iter()
                .map(|email| json!({"email":email}))
                .collect();
            let links: Vec<_> = meeting.into_iter().map(|url| json!({"url":url})).collect();
            assert_eq!(
                item["features"],
                json!({
                    "emailParticipants":{"type":"EMAIL_PARTICIPANTS","emailParticipants":{"nodes":emails}},
                    "linkedResources":{"type":"LINKED_RESOURCES","linkedResources":{"nodes":links}}
                })
            );
        };
        check(owner, None, None);
        assert_eq!(
            anonymous.item(DESIGNS, &row)["features"]["designs"],
            json!({
                "type":"DESIGNS","designCollection":{"copyState":"READY","designs":{"nodes":[]},"versions":{"nodes":[]}}
            })
        );
        self.definitions(&row, &issues);
        let design_permissions = |actor: Client<'_>, allowed: bool| {
            let data = actor.data(
                "query workspacePermissions($fullPath: ID!) {
                    namespace: project(fullPath: $fullPath) {
                        userPermissions { createDesign updateDesign moveDesign }
                    }
                }",
                json!({"fullPath":self.full_path}),
            );
            assert_eq!(
                data["namespace"]["userPermissions"],
                json!({
                    "createDesign":allowed,"updateDesign":allowed,"moveDesign":allowed
                })
            );
        };
        design_permissions(anonymous, false);
        design_permissions(owner, true);
        self.grant_guest();
        design_permissions(peer, false);
        let add_zoom = format!("/zoom {zoom}");
        assert_eq!(
            peer.command(&notes, &add_zoom),
            json!(["Could not apply zoom command."])
        );
        check(owner, None, None);
        self.role(15);
        design_permissions(peer, true);
        assert_eq!(
            peer.command(&notes, &add_zoom),
            json!(["Zoom meeting added"])
        );
        check(owner, None, Some(zoom));
        let note = owner.post(
            &notes,
            json!({"body":format!("See issue\n/ADD_EMAIL {email}")}),
        );
        assert_eq!(note["body"], "See issue");
        check(owner, Some(email), Some(zoom));
        for actor in [anonymous, peer] {
            check(actor, Some(masked), Some(zoom));
        }
        let item = anonymous.item(WIDGETS, &row);
        let widgets = item["widgets"].as_array().unwrap();
        let find = |kind: &str| {
            widgets
                .iter()
                .find(|widget| widget["type"] == kind)
                .unwrap()
        };
        assert_eq!(
            find("LINKED_RESOURCES")["linkedResources"]["nodes"],
            json!([{"url":zoom}])
        );
        assert_eq!(
            find("EMAIL_PARTICIPANTS")["emailParticipants"]["nodes"],
            json!([{"email":masked}])
        );
        self.role(20);
        check(peer, Some(email), Some(zoom));
        owner.put(&route, json!({"confidential":true}));
        check(peer, Some(email), Some(zoom));
        self.revoke();
        design_permissions(peer, false);
        for actor in [peer, anonymous] {
            let result = actor.graphql(DESIGNS, json!({"id":gid(&row)}));
            let errors = result["errors"].as_array().unwrap();
            assert_eq!(errors.len(), 1);
            assert_eq!(errors[0]["path"], json!(["workItem"]));
            assert_eq!(errors[0]["message"], DENIED);
            assert!(result["data"]["workItem"].is_null());
            assert!(read(actor, &row).is_null());
        }
        owner.command(&notes, &format!("/remove_email {email}"));
        assert_eq!(
            owner.command(&notes, "/remove_zoom"),
            json!(["Zoom meeting removed"])
        );
        check(owner, None, None);
        let history = owner.get(&notes);
        let comments: Vec<_> = history
            .as_array()
            .unwrap()
            .iter()
            .filter(|n| n["system"] == false)
            .map(|n| n["body"].as_str().unwrap())
            .collect();
        assert_eq!(comments, ["See issue"]);
        let sample =
            format!("<pre>\n/zoom {zoom}\n</pre>\n\n> /zoom {zoom}\n\n```\n/zoom {zoom}\n```");
        assert_eq!(owner.post(&notes, json!({"body":sample}))["body"], sample);
        check(owner, None, None);
        let updated = owner.put(
            &route,
            json!({"description":format!("Meeting\n/ZOOM {zoom}")}),
        );
        assert_eq!(updated["description"], "Meeting");
        check(owner, None, Some(zoom));
        let other = owner.post(
            &issues,
            json!({"title":"Call","description":format!("Join\n/zoom {zoom}")}),
        );
        assert_eq!(other["description"], "Join");
        assert_eq!(
            read(owner, &other)["features"]["linkedResources"]["linkedResources"]["nodes"],
            json!([{"url":zoom}])
        );
    }

    fn definitions(&self, issue: &Value, path: &str) {
        let expected = [
            (
                "issue",
                "ASSIGNEES AWARD_EMOJI CRM_CONTACTS CURRENT_USER_TODOS DESCRIPTION DESIGNS DEVELOPMENT \
            EMAIL_PARTICIPANTS ERROR_TRACKING HIERARCHY LABELS LINKED_ITEMS MILESTONE NOTES \
            NOTIFICATIONS PARTICIPANTS START_AND_DUE_DATE TIME_TRACKING LINKED_RESOURCES",
            ),
            (
                "task",
                "ASSIGNEES AWARD_EMOJI CRM_CONTACTS CURRENT_USER_TODOS DESCRIPTION DEVELOPMENT EMAIL_PARTICIPANTS \
            HIERARCHY LABELS LINKED_ITEMS LINKED_RESOURCES MILESTONE NOTES NOTIFICATIONS PARTICIPANTS \
            START_AND_DUE_DATE TIME_TRACKING",
            ),
            (
                "incident",
                "ASSIGNEES AWARD_EMOJI CRM_CONTACTS CURRENT_USER_TODOS DESCRIPTION DEVELOPMENT EMAIL_PARTICIPANTS \
            ESCALATION_STATUS HIERARCHY LABELS LINKED_ITEMS LINKED_RESOURCES MILESTONE NOTES \
            NOTIFICATIONS PARTICIPANTS SEVERITY TIME_TRACKING",
            ),
        ];
        let selected = [
            "DESIGNS",
            "EMAIL_PARTICIPANTS",
            "LINKED_ITEMS",
            "LINKED_RESOURCES",
            "TIME_TRACKING",
        ];
        for (kind, types) in expected {
            let item = if kind == "issue" {
                issue.clone()
            } else {
                let row = self
                    .owner
                    .post(path, json!({"title":kind,"issue_type":kind}));
                assert!(self.owner.item(DESIGNS, &row)["features"]["designs"].is_null());
                row
            };
            let data = self.owner.item(DEFINITIONS, &item);
            let definitions = &data["workItemType"]["widgetDefinitions"];
            let expected: Vec<_> = types
                .split_whitespace()
                .map(|name| json!({"type":name}))
                .collect();
            assert_eq!(definitions, &json!(expected));
            let filtered: Vec<_> = expected
                .iter()
                .filter(|row| selected.contains(&row["type"].as_str().unwrap()))
                .collect();
            assert_eq!(data["widgets"], json!(filtered));
        }
    }

    fn public_reports(&self, reports: &str, issue: &Value, hidden: &Value) -> String {
        let (owner, peer, anonymous) = (self.owner, self.peer, self.anonymous);
        anonymous.call("POST", reports, json!({"title":"Anonymous"}), 401);
        let report = peer.post(reports, json!({"title":"Report","description":"Steps"}));
        assert_eq!(report["author"]["id"], self.user_id);
        assert_eq!(report["description"], "Steps");
        assert_eq!(report["issue_type"], "issue");
        assert_eq!(report["confidential"], false);
        let route = format!("{reports}/{}", report["iid"]);
        let edited = peer.put(&route, json!({"title":"Updated","discussion_locked":true}));
        assert_eq!(edited["title"], "Updated");
        assert!(edited["discussion_locked"].is_null());
        let milestone = owner.post(
            &format!("{}/milestones", self.scope),
            json!({"title":"Future"}),
        );
        let restricted = peer.post(
            reports,
            json!({
                "title":"Private report","issue_type":"incident","confidential":true,
                "assignee_id":issue["author"]["id"],"labels":"unauthorized",
                "milestone_id":milestone["id"],"start_date":"2027-01-01","due_date":"2027-01-03","discussion_locked":true
            }),
        );
        assert_eq!(restricted["confidential"], true);
        assert_eq!(restricted["issue_type"], "issue");
        assert_eq!(restricted["labels"], json!([]));
        assert_eq!(restricted["assignees"], json!([]));
        for key in ["milestone", "start_date", "due_date", "discussion_locked"] {
            assert_eq!(restricted.get(key), Some(&Value::Null), "{key}");
        }
        let restricted_route = format!("{reports}/{}", restricted["iid"]);
        anonymous.call("GET", &restricted_route, Value::Null, 404);
        peer.call(
            "GET",
            &format!("{reports}/{}", hidden["iid"]),
            Value::Null,
            404,
        );
        assert_eq!(
            peer.post(reports, json!({"title":"Task","issue_type":"task"}))["issue_type"],
            "task"
        );
        restricted_route
    }

    fn hierarchy(&self) {
        let (owner, peer, anonymous) = (self.owner, self.peer, self.anonymous);
        let reports = format!("{}/issues", self.scope);
        let create = |kind: &str, hidden| {
            owner.post(
                &reports,
                json!({"title":kind,"issue_type":kind,"confidential":hidden}),
            )
        };
        let issue = create("issue", false);
        let incident = create("incident", false);
        let task = create("task", false);
        let hidden = create("task", true);
        let route = format!("{reports}/{}", issue["iid"]);
        let notes = format!("{route}/notes");
        let restricted = self.public_reports(&reports, &issue, &hidden);

        let check_description = |row: &Value, expected: Value| {
            assert_eq!(row.get("description"), Some(&expected));
            let item = owner.item(
                "query($id: WorkItemID!) {
                    workItem(id: $id) {
                        description
                        features { description { type description descriptionHtml } }
                        widgets(onlyTypes: [DESCRIPTION]) {
                            type
                            ... on WorkItemWidgetDescription { description descriptionHtml }
                        }
                    }
                }",
                row,
            );
            assert_eq!(item.get("description"), Some(&expected));
            assert_eq!(
                item["features"]["description"],
                json!({
                    "type":"DESCRIPTION", "description":expected, "descriptionHtml":""
                })
            );
            assert_eq!(item["widgets"], json!([item["features"]["description"]]));
        };
        check_description(&issue, Value::Null);
        check_description(&owner.put(&route, json!({"description":""})), json!(""));
        check_description(&owner.put(&route, json!({"description":null})), Value::Null);

        let features = owner.features(&issue);
        assert_eq!(features["notifications"]["subscribed"], true);
        for actor in [peer, anonymous] {
            assert_eq!(actor.features(&issue)["notifications"]["subscribed"], false);
        }
        assert_eq!(
            features["notes"].get("discussionLocked"),
            Some(&Value::Null)
        );
        assert_eq!(
            features["errorTracking"],
            json!({"type":"ERROR_TRACKING","identifier":null})
        );
        assert!(owner.features(&incident)["errorTracking"].is_null());
        let detached = owner.features(&task);
        assert_eq!(detached["hierarchy"]["depthLimitReachedByType"], json!([]));
        assert_eq!(detached["hierarchy"]["hasParent"], false);
        peer.post(&notes, json!({"body":"Comment"}));
        assert_eq!(peer.features(&issue)["notifications"]["subscribed"], true);

        peer.set_parent(&task, Some(&issue), true);
        self.grant_guest();
        peer.set_parent(&task, Some(&incident), true);
        peer.set_parent(&task, Some(&issue), false);
        let check_parent = |target: &Value| {
            assert_eq!(
                owner.features(&task)["hierarchy"]["parent"],
                json!({"iid":target["iid"].to_string()})
            );
        };
        check_parent(&issue);
        owner.set_parent(&hidden, Some(&issue), false);
        let visible = peer.features(&issue);
        assert_eq!(
            visible["hierarchy"]["children"],
            json!({"count":1,"nodes":[{"iid":task["iid"].to_string()}]})
        );
        let all = owner.features(&issue);
        assert_eq!(all["hierarchy"]["children"]["count"], 2);
        assert_eq!(
            all["hierarchy"]["rolledUpCountsByType"][0]["countsByState"],
            json!({"opened":2,"closed":0,"all":2})
        );
        owner.set_parent(&task, Some(&incident), false);
        assert_eq!(owner.features(&incident)["hierarchy"]["hasChildren"], true);
        peer.set_parent(&task, None, true);
        check_parent(&incident);
        owner.set_parent(&task, None, false);
        assert_eq!(owner.features(&task)["hierarchy"]["hasParent"], false);
        let hidden_only = peer.features(&issue);
        let hierarchy = &hidden_only["hierarchy"];
        assert_eq!(hierarchy["children"], json!({"count":0,"nodes":[]}));
        // CE counts even confidential children. Forge protects these aggregates too.
        let stock = std::env::var_os("FORGE_TEST_CE_URL").is_some();
        assert_eq!(hierarchy["hasChildren"], stock);
        assert_eq!(
            hierarchy["rolledUpCountsByType"][0]["countsByState"]["all"],
            u8::from(stock)
        );

        let lock = json!({"discussion_locked":true});
        let unlock = json!({"discussion_locked":false});
        peer.call("PUT", &route, lock.clone(), 403);
        self.role(15);
        assert_eq!(peer.put(&route, lock)["discussion_locked"], true);
        assert_eq!(peer.features(&issue)["notes"]["discussionLocked"], true);
        peer.post(&notes, json!({"body":"Member comment"}));
        peer.set_parent(&task, Some(&issue), false);
        self.revoke();
        peer.set_parent(&task, Some(&incident), true);
        peer.set_parent(&task, None, true);
        check_parent(&issue);
        assert_eq!(
            peer.item(TREE, &issue)["userPermissions"]["createNote"],
            false
        );
        for path in [&notes, &format!("{route}/discussions")] {
            peer.call("POST", path, json!({"body":"Blocked"}), 403);
        }
        peer.call("PUT", &route, unlock.clone(), 403);
        assert_eq!(owner.put(&route, unlock)["discussion_locked"], false);
        assert_eq!(peer.features(&issue)["notes"]["discussionLocked"], false);
        peer.post(&notes, json!({"body":"Allowed"}));

        let task_route = format!("{reports}/{}", task["iid"]);
        let denied = |path: &str, requested: bool, reason: &str| {
            let result = owner.call("PUT", path, json!({"confidential":requested}), 400);
            assert_eq!(result, json!({"message":{"base":[reason]}}));
            assert_eq!(owner.get(path)["confidential"], !requested);
        };
        denied(
            &route,
            true,
            "A confidential issue must have only confidential children. Make any child items confidential and try again.",
        );
        for path in [&task_route, &route] {
            assert_eq!(
                owner.put(path, json!({"confidential":true}))["confidential"],
                true
            );
        }
        denied(
            &task_route,
            false,
            "A non-confidential issue cannot have a confidential parent.",
        );
        owner.put(&self.scope, json!({"visibility":"private"}));
        peer.call("POST", &reports, json!({"title":"Blocked"}), 404);
        peer.call("GET", &restricted, Value::Null, 404);
    }
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with mail delivery disabled"]
fn work_item_dates_validate_both_endpoints_and_follow_metadata_permissions() {
    const CREATE: &str = r#"
        mutation($input: WorkItemCreateInput!) {
          workItemCreate(input: $input) {
            workItem { id iid features { startAndDueDate { startDate dueDate } } }
            errors
          }
        }
    "#;
    const UPDATE: &str = r#"
        mutation($input: WorkItemUpdateInput!) {
          workItemUpdate(input: $input) {
            workItem { features { startAndDueDate { startDate dueDate } } }
            errors
          }
        }
    "#;
    with_project(
        json!({"visibility":"private"}),
        |base, owner, peer, project| {
            let owner = Client {
                base,
                auth: Some(owner),
            };
            let peer = Client {
                base,
                auth: Some(peer),
            };
            let scope = format!("/api/v4/projects/{}", project["id"]);
            let create = |dates| {
                let input = json!({
                    "title":"Schedule", "namespacePath":project["path_with_namespace"],
                    "workItemTypeId":"gid://gitlab/WorkItems::Type/1","startAndDueDateWidget":dates
                });
                owner.data(CREATE, json!({"input":input}))["workItemCreate"].clone()
            };
            let reversed = json!({
                "workItem":null,
                "errors":["Due date must be greater than or equal to start date"]
            });
            assert_eq!(
                create(json!({"startDate":"2031-02-04","dueDate":"2031-02-03"})),
                reversed
            );
            let same_day = json!({"startDate":"2031-02-03","dueDate":"2031-02-03"});
            let created = create(same_day.clone());
            assert_eq!(created["errors"], json!([]));
            let item = &created["workItem"];
            assert_eq!(item["features"]["startAndDueDate"], same_day);
            let path = format!("{scope}/issues/{}", item["iid"].as_str().unwrap());
            let before = owner.get(&path);
            let invalid = json!({"input":{
                "id":item["id"],"title":"Rejected",
                "startAndDueDateWidget":{"startDate":"2031-02-04"}
            }});
            assert_eq!(
                peer.graphql(UPDATE, invalid.clone())["errors"][0]["message"],
                DENIED
            );
            assert_eq!(owner.data(UPDATE, invalid)["workItemUpdate"], reversed);
            assert_eq!(owner.get(&path), before);
            let update = |actor: Client<'_>, row: &Value, dates| {
                let response = actor.data(
                    UPDATE,
                    json!({"input":{"id":gid(row),"startAndDueDateWidget":dates}}),
                );
                let change = &response["workItemUpdate"];
                assert_eq!(change["errors"], json!([]));
                change["workItem"]["features"]["startAndDueDate"].clone()
            };
            assert_eq!(
                update(owner, &before, json!({"startDate":null})),
                json!({"startDate":null,"dueDate":"2031-02-03"})
            );
            let saved = owner.get(&path);
            assert!(saved["start_date"].is_null());
            assert_eq!(saved["due_date"], "2031-02-03");
            let user = peer.get("/api/v4/user");
            owner.post(
                &format!("{scope}/members"),
                json!({"user_id":user["id"],"access_level":10}),
            );
            let report = peer.post(
                &format!("{scope}/issues"),
                json!({
                    "title":"Guest report","start_date":"2031-02-01","due_date":"2031-02-03"
                }),
            );
            assert_eq!(report["start_date"], "2031-02-01");
            assert_eq!(
                update(peer, &report, json!({"dueDate":null})),
                json!({"startDate":"2031-02-01","dueDate":"2031-02-03"})
            );
            owner.put(
                &format!("{scope}/members/{}", user["id"]),
                json!({"access_level":15}),
            );
            assert_eq!(
                update(peer, &report, json!({"dueDate":null})),
                json!({"startDate":"2031-02-01","dueDate":null})
            );
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with mail delivery disabled"]
fn private_saved_view_denials_keep_the_mutation_field() {
    with_project(
        json!({"visibility":"private"}),
        |base, owner, peer, project| {
            let owner = Client {
                base,
                auth: Some(owner),
            };
            let peer = Client {
                base,
                auth: Some(peer),
            };
            let mutate = |action: &str, input: Value| {
                let field = format!("workItemSavedView{action}");
                let query = format!(
                    "mutation($input: WorkItemSavedView{action}Input!) {{
                        {field}(input:$input) {{ savedView {{ id }} }}
                    }}"
                );
                let variables = json!({"input":input});
                let denial = peer.graphql(&query, variables.clone());
                assert_eq!(denial["data"], json!({(field.as_str()):null}));
                assert_eq!(denial["errors"].as_array().unwrap().len(), 1);
                assert_eq!(denial["errors"][0]["path"], json!([field]));
                assert_eq!(denial["errors"][0]["message"], DENIED);
                let result = owner.data(&query, variables);
                result[&field]["savedView"]["id"]
                    .as_str()
                    .unwrap()
                    .to_owned()
            };
            let id = mutate(
                "Create",
                json!({
                    "name":"Plan","namespacePath":project["path_with_namespace"],"filters":{"state":"opened"},
                    "displaySettings":{"viewMode":"list"},"isPrivate":true,"sort":"TITLE_ASC"
                }),
            );
            assert_eq!(mutate("Update", json!({"id":id,"name":"Next"})), id);
            for action in ["Unsubscribe", "Subscribe", "Delete"] {
                assert_eq!(mutate(action, json!({"id":id})), id);
            }
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn work_item_description_edits_share_the_issue_transaction() {
    use super::{Postgres, deploy_keys::auth_for, serve};

    const UPDATE: &str = r#"
        mutation workItemUpdate($input: WorkItemUpdateInput!) {
          workItemUpdate(input: $input) {
            workItem { title state features { description { description } } }
            clientMutationId errors
          }
        }
    "#;
    const READ: &str = r#"
        query($id: WorkItemID!) {
          workItem(id: $id) {
            title state features { description { description } }
          }
        }
    "#;
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner_header = auth_for(&db, "owner");
    let guest_header = auth_for(&db, "guest");
    let (_app, base) = serve(db.forge(), dir.path());
    let owner = Client {
        base: &base,
        auth: Some(&owner_header),
    };
    let guest = Client {
        base: &base,
        auth: Some(&guest_header),
    };
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"edit","visibility":"private"}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let create = |options| owner.post(&format!("{scope}/issues"), options);
    let issue = create(json!({"title":"Initial title","description":"Original text"}));
    let path = format!("{scope}/issues/{}", issue["iid"]);
    let draft = |row: &Value| {
        json!({"input":{
            "id":gid(row),"descriptionWidget":{"description":"Updated issue description"}
        }})
    };
    let denied = |row: &Value| {
        let route = format!("{scope}/issues/{}", row["iid"]);
        let before = owner.get(&route);
        let response = guest.graphql(UPDATE, draft(row));
        assert_eq!(response["errors"][0]["message"], DENIED, "{response}");
        assert!(response["data"]["workItemUpdate"].is_null());
        assert_eq!(owner.get(&route), before);
    };
    denied(&issue);
    owner.post(
        &format!("{scope}/members"),
        json!({
            "user_id":guest.get("/api/v4/user")["id"], "access_level":10
        }),
    );
    assert_eq!(guest.get(&path)["description"], "Original text");
    denied(&issue);
    let hidden = create(json!({"title":"Hidden","description":"Private","confidential":true}));
    denied(&hidden);

    let save = |changes: Value, title: &str, text: &str, state: &str| {
        let response = owner.data(UPDATE, changes);
        let mutation = &response["workItemUpdate"];
        assert_eq!(mutation["errors"], json!([]));
        let result = &mutation["workItem"];
        assert_eq!(result["title"], title);
        assert_eq!(result["features"]["description"]["description"], text);
        assert_eq!(result["state"], state);
        assert_eq!(owner.item(READ, &issue), *result);
        let saved = owner.get(&path);
        assert_eq!(saved["title"], title);
        assert_eq!(saved["description"], text);
        mutation["clientMutationId"].clone()
    };
    // This is the exact description-only input from the CE edit form.
    save(
        draft(&issue),
        "Initial title",
        "Updated issue description",
        "OPEN",
    );

    let edited = owner.get(&path);
    assert_ne!(edited["updated_at"], issue["updated_at"]);
    owner.data(UPDATE, draft(&issue));
    assert_eq!(owner.get(&path), edited);

    for invalid in [
        json!({"title":" ", "descriptionWidget":{"description":"blocked"}}),
        json!({"title":"x".repeat(256),"descriptionWidget":{"description":"blocked"}}),
        json!({"title":null, "descriptionWidget":{"description":"blocked"}}),
        json!({"title":"blocked","descriptionWidget":{}}),
        json!({"title":"blocked","descriptionWidget":{"description":null}}),
        json!({"title":"blocked","descriptionWidget":{"description":"bad\0text"}}),
        json!({"title":"blocked","descriptionWidget":{"description":"x".repeat(65537)}}),
    ] {
        let mut input = invalid;
        input["id"] = json!(gid(&issue));
        input["stateEvent"] = json!("CLOSE");
        let reply = owner.graphql(UPDATE, json!({"input":input}));
        let change = &reply["data"]["workItemUpdate"];
        assert!(change["workItem"].is_null());
        assert!(
            reply["errors"][0]["message"].is_string() || change["errors"][0].is_string(),
            "{reply}"
        );
        assert_eq!(owner.get(&path), edited);
    }
    let task = create(json!({"title":"Task","issue_type":"task","description":"Unlinked"}));
    let mut mixed = draft(&task);
    mixed["input"]["hierarchyWidget"] = json!({"parentId":gid(&issue)});
    let reply = owner.graphql(UPDATE, mixed);
    assert_eq!(
        reply["errors"][0]["message"],
        "Update hierarchyWidget separately"
    );
    assert_eq!(owner.features(&task)["hierarchy"]["hasParent"], false);
    assert_eq!(
        owner.item(READ, &task)["features"]["description"]["description"],
        "Unlinked"
    );

    let mut edit = draft(&issue);
    edit["input"]["title"] = json!("Changed");
    edit["input"]["descriptionWidget"]["description"] = json!("Second edit");
    edit["input"]["stateEvent"] = json!("CLOSE");
    edit["input"]["clientMutationId"] = json!("save");
    assert_eq!(save(edit, "Changed", "Second edit", "CLOSED"), "save");
    let events = owner.get(&format!("{path}/resource_state_events"));
    assert_eq!(events.as_array().unwrap().len(), 1);
    assert_eq!(events[0]["state"], "closed");
    save(
        json!({"input":{"id":gid(&issue),"title":"Rename"}}),
        "Rename",
        "Second edit",
        "CLOSED",
    );
    save(
        json!({"input":{"id":gid(&issue),"descriptionWidget":{"description":""}}}),
        "Rename",
        "",
        "CLOSED",
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl. Set FORGE_STOCK_ASSETS_DIR to exercise the CE project sidebar"]
fn work_item_avatars_and_repository_links_follow_the_project() {
    use super::{
        Postgres,
        deploy_keys::auth_for,
        integration_commands::{field, login},
        serve,
    };
    const PEOPLE: &str = r#"
        query people($id: WorkItemID!, $iid: String!) {
          currentUser { __typename gitpodEnabled ...Person }
          project(fullPath: "owner/timeline") {
            issue(iid: $iid) {
              author { __typename ...Person }
              assignees { nodes { ...Person } }
            }
          }
          workItem(id: $id) {
            features { participants { participants { nodes { ...Person } } } }
          }
        }
        fragment Person on User { username avatarUrl }
    "#;
    let root = tempfile::tempdir().unwrap();
    let db = Postgres::start(root.path());
    let auth = auth_for(&db, "owner");
    let (_server, base) = serve(db.forge(), root.path());
    let owner = Client {
        base: &base,
        auth: Some(&auth),
    };
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"timeline", "visibility":"private"}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let issue = owner.post(
        &format!("{scope}/issues"),
        json!({"title":"Release","assignee_id":owner.get("/api/v4/user")["id"]}),
    );
    let path = format!("/owner/timeline/-/work_items/{}", issue["iid"]);
    let jar = root.path().join("cookies");
    let jar = jar.to_str().unwrap();
    login(&db, &base, "owner", jar);
    let parse_sidebar = |html: &str| -> Value {
        serde_json::from_str(&field(html, r#"data-sidebar=""#).replace("&quot;", "\"")).unwrap()
    };
    let check = |has_branch: bool, avatar: Option<&str>| {
        let data = owner.data(
            PEOPLE,
            json!({"id":gid(&issue),"iid":issue["iid"].to_string()}),
        );
        let person =
            json!({"username":"owner","avatarUrl":avatar.map(|url| format!("{base}{url}"))});
        let mut current = person.clone();
        current["__typename"] = json!("CurrentUser");
        current["gitpodEnabled"] = json!(false);
        assert_eq!(data["currentUser"], current);
        let mut author = person.clone();
        author["__typename"] = json!("UserCore");
        assert_eq!(data["project"]["issue"]["author"], author);
        assert_eq!(
            data["project"]["issue"]["assignees"]["nodes"],
            json!([person])
        );
        assert_eq!(
            data["workItem"]["features"]["participants"]["participants"]["nodes"],
            json!([person])
        );
        if std::env::var_os("FORGE_STOCK_ASSETS_DIR").is_none() {
            return;
        }
        let (status, html) = request(&base, &path, &["--cookie", jar, "-H", "Accept: text/html"]);
        assert_eq!(status, 200);
        assert!(html.contains("ui-neutral"));
        assert!(
            html.contains(
                "panel-header-inner-actions-portal-target js-panel-actions-portal-target"
            )
        );
        let sidebar = parse_sidebar(&html);
        assert_eq!(sidebar["avatar_url"], json!(avatar));
        let groups = sidebar["create_new_menu_groups"].as_array().unwrap();
        assert_eq!(groups.len(), 2);
        let items: Vec<_> = groups
            .iter()
            .flat_map(|group| group["items"].as_array().unwrap())
            .map(|link| {
                let id = link["extraAttrs"]["data-qa-create-menu-item"]
                    .as_str()
                    .unwrap();
                let href = link["href"].as_str().unwrap();
                if has_branch && avatar.is_none() {
                    let (status, _) =
                        request(&base, href, &["--cookie", jar, "-H", "Accept: text/html"]);
                    assert_eq!(status, 200, "{id} {href}");
                }
                id
            })
            .collect();
        let mut expected = vec![
            "new_work_item",
            "new_wiki_page",
            "new_snippet",
            "invite",
            "general_new_project",
            "general_new_group",
            "general_new_snippet",
        ];
        if has_branch {
            expected.insert(1, "new_mr");
        }
        assert_eq!(items, expected);
        let menu = sidebar["current_menu_items"].as_array().unwrap();
        let monitor = menu.iter().find(|item| item["id"] == "monitor_menu");
        let has_filter =
            std::path::PathBuf::from(std::env::var_os("FORGE_STOCK_ASSETS_DIR").unwrap())
                .join("assets/webpack/86719.05c9886f.chunk.js")
                .is_file();
        assert_eq!(monitor.is_some(), has_filter);
        if let Some(monitor) = monitor {
            assert_eq!(monitor["items"][0]["link"], "/owner/timeline/-/incidents");
            let (status, headers) = request(
                &base,
                "/owner/timeline/-/incidents?type=1&state=opened&type%5B%5D=5",
                &["--cookie", jar, "--include"],
            );
            assert_eq!(status, 302);
            let expected = "/owner/timeline/-/work_items?state=opened&type%5B%5D=2";
            assert!(
                headers
                    .lines()
                    .any(|line| line.strip_prefix("location: ") == Some(expected))
            );
            let (status, html) = request(&base, expected, &["--cookie", jar]);
            assert_eq!(status, 200);
            let filtered = parse_sidebar(&html);
            assert!(
                filtered["current_menu_items"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|item| item["id"] == "monitor_menu" && item["is_active"] == true)
            );
        }
        let overview = menu
            .iter()
            .find(|item| item["id"] == "project_overview")
            .unwrap();
        assert_eq!(overview["entity_id"], project["id"]);
        let code = menu.iter().find(|item| item["id"] == "code_menu").unwrap();
        let links = code["items"].as_array().unwrap();
        assert!(
            links
                .iter()
                .any(|link| link["id"] == "project_merge_request_list")
        );
        for id in ["files", "branches", "commits", "tags"] {
            assert_eq!(
                links.iter().any(|link| link["id"] == id),
                has_branch,
                "{id}"
            );
        }
    };
    check(false, None);
    owner.post(
        &format!("{scope}/repository/files/README.md"),
        json!({"branch":"main","content":"Project","commit_message":"Initial commit"}),
    );
    check(true, None);
    let (status, body) = request(
        &base,
        "/-/user_settings/profile",
        &[
            "--cookie",
            jar,
            "-X",
            "PUT",
            "-H",
            &format!("Origin: {base}"),
            "-H",
            "Accept: application/json",
            "-F",
            "user[avatar]=@web/ci_favicons/favicon_status_success.png",
        ],
    );
    assert_eq!(status, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["avatar_changed"],
        true
    );
    let id = owner.get("/api/v4/user")["id"].clone();
    check(true, Some(&format!("/api/v4/users/{id}/avatar")));

    // Keep the same browser session while the owner downgrades a Developer.
    if std::env::var_os("FORGE_STOCK_ASSETS_DIR").is_some() {
        let auth = auth_for(&db, "peer");
        let peer = Client {
            base: &base,
            auth: Some(&auth),
        };
        let peer_id = peer.get("/api/v4/user")["id"].clone();
        let peer_jar = root.path().join("peer-cookies");
        let peer_jar = peer_jar.to_str().unwrap();
        login(&db, &base, "peer", peer_jar);
        let actions = || {
            let (status, html) = request(
                &base,
                &path,
                &["--cookie", peer_jar, "-H", "Accept: text/html"],
            );
            assert_eq!(status, 200);
            let sidebar = parse_sidebar(&html);
            sidebar["create_new_menu_groups"][0]["items"]
                .as_array()
                .unwrap()
                .iter()
                .map(|link| link["extraAttrs"]["data-qa-create-menu-item"].clone())
                .collect::<Vec<_>>()
        };
        let members = format!("{scope}/members");
        owner.post(&members, json!({"user_id":peer_id, "access_level":30}));
        assert_eq!(
            actions(),
            ["new_work_item", "new_mr", "new_wiki_page", "new_snippet"]
        );
        owner.put(&format!("{members}/{peer_id}"), json!({"access_level":20}));
        assert_eq!(actions(), ["new_work_item", "new_snippet"]);
    }
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with mail delivery disabled"]
fn work_item_state_events_follow_issue_permissions() {
    const ACTIVITY: &str = r#"
        query activity($id: WorkItemID!) {
          workItem(id: $id) {
            features {
              notes { discussions(first: 10, sort: CREATED_ASC) {
                nodes { notes { nodes { system systemNoteIconName } } }
              } }
            }
          }
        }
    "#;
    const UPDATE: &str = r#"
        mutation workItemUpdate($input: WorkItemUpdateInput!) {
          workItemUpdate(input: $input) { workItem { id state } clientMutationId errors }
        }
    "#;
    with_project(
        json!({"visibility":"private"}),
        |base, owner, peer, project| {
            let owner = Client {
                base,
                auth: Some(owner),
            };
            let peer = Client {
                base,
                auth: Some(peer),
            };
            let scope = format!("/api/v4/projects/{}", project["id"]);
            let issue = owner.post(&format!("{scope}/issues"), json!({"title":"Release"}));
            let path = format!("{scope}/issues/{}", issue["iid"]);
            let vars = |event: &str| {
                json!({"input":{
                    "id":gid(&issue),"stateEvent":event,"clientMutationId":"change"
                }})
            };
            let denied = || {
                let result = peer.graphql(UPDATE, vars("CLOSE"));
                assert_eq!(result["errors"][0]["message"], DENIED, "{result}");
                assert!(result["data"]["workItemUpdate"].is_null());
                assert_eq!(owner.get(&path)["state"], "opened");
            };
            denied();
            owner.post(
                &format!("{scope}/members"),
                json!({
                    "user_id":peer.get("/api/v4/user")["id"],"access_level":10
                }),
            );
            assert_eq!(peer.get(&path)["title"], "Release");
            denied();
            for (event, state) in [("CLOSE", "CLOSED"), ("CLOSE", "CLOSED"), ("REOPEN", "OPEN")] {
                let result = owner.data(UPDATE, vars(event));
                assert_eq!(
                    result["workItemUpdate"],
                    json!({
                        "workItem":{"id":gid(&issue),"state":state},"clientMutationId":"change","errors":[]
                    })
                );
            }
            let saved = owner.get(&path);
            assert_eq!(saved["state"], "opened");
            assert!(saved["closed_at"].is_null() && saved["closed_by"].is_null());
            let events = owner.get(&format!("{path}/resource_state_events"));
            assert_eq!(events.as_array().unwrap().len(), 2);
            assert_eq!(events[0]["state"], "closed");
            assert_eq!(events[1]["state"], "reopened");
            // A comment with the same text must not acquire a system note icon.
            owner.post(&format!("{path}/notes"), json!({"body":"reopened"}));
            let activity = peer.item(ACTIVITY, &issue);
            assert_eq!(
                activity["features"]["notes"]["discussions"]["nodes"],
                json!([
                    {"notes":{"nodes":[{"system":true,"systemNoteIconName":"issue-close"}]}},
                    {"notes":{"nodes":[{"system":true,"systemNoteIconName":"work-item-issue"}]}},
                    {"notes":{"nodes":[{"system":false,"systemNoteIconName":null}]}}
                ])
            );
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn multipart_work_item_designs_persist_and_keep_prior_images_private() {
    use base64::{Engine as _, engine::general_purpose::STANDARD};
    // Include the CE design, discussion, note and version selections. A
    // mutation that only accepts a subset of the fragments cannot serve the UI.
    const UPLOAD: &str = r#"
      mutation uploadWorkItemDesign($files:[Upload!]!, $projectPath:ID!, $iid:ID!) {
        designManagementUpload(input:{projectPath:$projectPath,iid:$iid,files:$files}){
          designs {
            ...DesignItem
            versions { nodes { ...VersionListItem } }
          }
          skippedDesigns { id filename }
          errors
        }
      }
      fragment DesignItem on Design {
        ...DesignFile fullPath imported diffRefs { ...DesignDiffRefs }
        discussions { nodes {
          id replyId ...ResolvedStatus notes { nodes { ...DesignNote } }
        } }
      }
      fragment DesignFile on Design {
        id event filename notesCount image imageV432x230 description descriptionHtml fullPath
        currentUserTodos(state:pending) { nodes { id } }
        diffRefs { ...DesignDiffRefs }
      }
      fragment DesignDiffRefs on DiffRefs { baseSha startSha headSha }
      fragment ResolvedStatus on Discussion {
        id resolvable resolved resolvedAt resolvedBy { id name webUrl }
      }
      fragment DesignNote on Note {
        id author { ...Author } body bodyHtml createdAt resolved imported
        awardEmoji { nodes { name user { id name } } }
        position { diffRefs { ...DesignDiffRefs } x y height width }
        userPermissions { ...DesignNotePermissions }
        discussion { id notes { nodes { id } } }
      }
      fragment Author on User { id avatarUrl name username webUrl webPath }
      fragment DesignNotePermissions on NotePermissions { adminNote repositionNote awardEmoji }
      fragment VersionListItem on DesignVersion { id sha createdAt author { id name avatarUrl } }
    "#;
    let blue=STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgqP8PAAIBAX+15rfNAAAAAElFTkSuQmCC").unwrap();
    let red=STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP438EAAAQRAYhxoDirAAAAAElFTkSuQmCC").unwrap();
    with_project(
        json!({"visibility":"private","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let client = Client {
                base,
                auth: Some(owner),
            };
            let scope = format!("/api/v4/projects/{}", project["id"]);
            let issue = client.post(
                &format!("{scope}/issues"),
                json!({"title":"Synthetic design review"}),
            );
            let list =
                || client.item(DESIGNS, &issue)["features"]["designs"]["designCollection"].clone();
            assert_eq!(list()["designs"]["nodes"], json!([]));
            let file = NamedTempFile::new().unwrap();
            let send = |user: &NamedTempFile, image: &[u8], index: u8, expected: u16| {
                std::fs::write(file.path(), image).unwrap();
                let operations = json!({"query":UPLOAD,"variables":{
                    "projectPath":project["path_with_namespace"],"iid":issue["iid"].to_string(),"files":[null]
                }});
                let (status, result) = request(
                    base,
                    "/api/graphql",
                    &[
                        "-H",
                        &format!("@{}", user.path().display()),
                        "--form-string",
                        &format!("operations={operations}"),
                        "--form-string",
                        &format!(r#"map={{"0":["variables.files.{index}"]}}"#),
                        "--form",
                        &format!(
                            "0=@{};filename=testfile.png;type=image/png",
                            file.path().display()
                        ),
                    ],
                );
                assert_eq!(status, expected, "{result}");
                if status == 200 {
                    serde_json::from_str::<Value>(&result).unwrap()
                } else {
                    Value::Null
                }
            };
            let upload = |image: &[u8]| {
                let result = send(owner, image, 0, 200);
                assert!(result.get("errors").is_none(), "{result}");
                let payload = result["data"]["designManagementUpload"].clone();
                assert_eq!(payload["errors"], json!([]));
                payload
            };
            send(owner, &blue, 1, 400);
            assert!(send(peer, &blue, 0, 200).get("errors").is_some());
            assert_eq!(list()["designs"]["nodes"], json!([]));
            let first = upload(&blue);
            let design = &first["designs"][0];
            assert_eq!(design["filename"], "testfile.png");
            assert_eq!(design["event"], "CREATION");
            assert_eq!(design["imported"], false);
            assert_eq!(design["discussions"]["nodes"], json!([]));
            let version = &design["versions"]["nodes"][0];
            assert_eq!(version["sha"], design["diffRefs"]["headSha"]);
            for _ in 0..2 {
                let current = list();
                assert_eq!(current["designs"]["nodes"][0]["id"], design["id"]);
                assert_eq!(current["designs"]["nodes"][0]["filename"], "testfile.png");
                assert_eq!(current["versions"]["nodes"], json!([version]));
            }
            let skipped = upload(&blue);
            assert_eq!(skipped["designs"], json!([]));
            assert_eq!(skipped["skippedDesigns"][0]["id"], design["id"]);
            assert_eq!(list()["versions"]["nodes"].as_array().unwrap().len(), 1);
            let revision = upload(&red);
            let current = &revision["designs"][0];
            assert_eq!(current["event"], "MODIFICATION");
            assert_eq!(current["id"], design["id"]);
            assert_eq!(current["versions"]["nodes"].as_array().unwrap().len(), 2);
            for (row, image) in [(design, &blue), (current, &red)] {
                let path = row["image"].as_str().unwrap().strip_prefix(base).unwrap();
                let header = format!("@{}", owner.path().display());
                assert_eq!(
                    super::request_bytes(base, path, &["-H", &header]),
                    (200, image.clone())
                );
                assert_eq!(super::request_bytes(base, path, &[]).0, 404);
            }
            let old = client.data(DESIGNS, json!({"id":gid(&issue),"atVersion":version["id"]}));
            assert_eq!(
                old["workItem"]["features"]["designs"]["designCollection"]["designs"]["nodes"][0]["image"],
                design["image"]
            );
        },
    );
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl or a disposable CE with mail delivery disabled"]
fn widget_resources_hierarchy_and_discussion_locks_follow_access() {
    with_project(
        json!({"visibility":"public"}),
        |base, owner, peer, project| {
            let peer = Client {
                base,
                auth: Some(peer),
            };
            let fixture = Fixture {
                owner: Client {
                    base,
                    auth: Some(owner),
                },
                peer,
                anonymous: Client { base, auth: None },
                scope: format!("/api/v4/projects/{}", project["id"]),
                full_path: &project["path_with_namespace"],
                user_id: peer.get("/api/v4/user")["id"].clone(),
            };
            fixture.resources();
            fixture.hierarchy();
        },
    );
}

#[tokio::test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
async fn pending_note_rechecks_reporter_access_after_revocation() {
    use super::{
        Postgres,
        deploy_keys::{api, auth_for},
        serve,
    };
    use sqlx::{Connection, PgConnection};
    use tokio::{
        task::spawn_blocking,
        time::{Duration, sleep, timeout},
    };

    async fn waiting(db: &mut PgConnection, mode: &str) {
        timeout(Duration::from_secs(4), async {
            while !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory'
                 AND classid=734902 AND objid=1 AND mode=$1 AND NOT granted)",
            )
            .bind(mode)
            .fetch_one(&mut *db)
            .await
            .unwrap()
            {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("membership request never queued for {mode}"));
    }

    let root = tempfile::tempdir().unwrap();
    let postgres = Postgres::start(root.path());
    let owner_header = auth_for(&postgres, "owner");
    let reporter = auth_for(&postgres, "reporter");
    let (_server, base) = serve(postgres.forge(), root.path());
    let owner = Client {
        base: &base,
        auth: Some(&owner_header),
    };
    let project = owner.post(
        "/api/v4/projects",
        json!({"name":"note-roles","visibility":"public"}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"]);
    let user = api(&base, "/api/v4/user", &reporter, "GET", None, 200);
    let members = format!("{scope}/members");
    owner.post(&members, json!({"user_id":user["id"],"access_level":20}));
    let issue = owner.post(&format!("{scope}/issues"), json!({"title":"Report"}));
    let notes = format!("{scope}/issues/{}/notes", issue["iid"]);

    // Queue the membership change first. The note reads the original Reporter role
    // and reaches the read lock before either request can commit.
    let mut db = PgConnection::connect(postgres.dsn.as_str()).await.unwrap();
    let mut gate = db.begin().await.unwrap();
    sqlx::query("SELECT pg_advisory_xact_lock(734902,1)")
        .execute(&mut *gate)
        .await
        .unwrap();
    let url = base.clone();
    let revoke = spawn_blocking(move || {
        api(
            &url,
            &format!("{members}/{}", user["id"]),
            &owner_header,
            "DELETE",
            None,
            204,
        );
        owner_header
    });
    waiting(&mut gate, "ExclusiveLock").await;
    let url = base.clone();
    let note = spawn_blocking(move || {
        api(
            &url,
            &notes,
            &reporter,
            "POST",
            Some(json!({"body":"/zoom https://zoom.us/j/55512345678"})),
            404,
        );
    });
    waiting(&mut gate, "ShareLock").await;
    gate.commit().await.unwrap();
    let owner_header = revoke.await.unwrap();
    note.await.unwrap();
    let owner = Client {
        base: &base,
        auth: Some(&owner_header),
    };
    let result = owner.data(
        FEATURES,
        json!({"fullPath":project["path_with_namespace"],"iid":issue["iid"].to_string()}),
    );
    let links = &result["namespace"]["workItem"]["features"]["linkedResources"];
    assert_eq!(links["linkedResources"]["nodes"], json!([]));
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn work_item_template_content_accepts_omitted_namespace() {
    const EXPLICIT: &str = r#"query Explicit($project: BigInt!, $path: String!) {
        workItemDescriptionTemplateContent(
            templateContentInput: {name: "Guide", projectId: $project, fromNamespace: $path}
        ) { content }
    }"#;
    const OMITTED: &str = r#"query Omitted($project: BigInt!, $name: String!) {
        workItemDescriptionTemplateContent(
            templateContentInput: {name: $name, projectId: $project}
        ) { content }
    }"#;
    const NULL: &str = r#"query NullPath($project: BigInt!) {
        workItemDescriptionTemplateContent(
            templateContentInput: {name: "Guide", projectId: $project, fromNamespace: null}
        ) { content }
    }"#;
    const INVALID: &str = r#"query MissingId($path: String!) {
        workItemDescriptionTemplateContent(
            templateContentInput: {name: "Guide", fromNamespace: $path}
        ) { content }
    }"#;
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let client = Client {
                base,
                auth: Some(owner),
            };
            client.post(
                &format!("/api/v4/projects/{}/repository/commits",project["id"]),
                json!({"branch":"main","commit_message":"Add template","actions":[{
                    "action":"create","file_path":".gitlab/issue_templates/Guide.md","content":"Guide text"
                }]}),
            );
            let id = project["id"].to_string();
            let path = &project["path_with_namespace"];
            let found = json!({"workItemDescriptionTemplateContent":{"content":"Guide text"}});
            let missing = json!({"workItemDescriptionTemplateContent":null});
            assert_eq!(
                client.data(EXPLICIT, json!({"project":id,"path":path})),
                found
            );
            let input = json!({"project":id,"name":"Guide"});
            assert_eq!(client.data(OMITTED, input.clone()), found);
            assert_eq!(client.data(NULL, json!({"project":id})), found);
            assert_eq!(
                client.data(OMITTED, json!({"project":id,"name":"Missing"})),
                missing
            );
            assert_eq!(
                client.data(OMITTED, json!({"project":"9000000004833","name":"Guide"})),
                missing
            );
            let invalid = client.graphql(INVALID, json!({"path":path}));
            assert!(invalid["errors"].as_array().unwrap().iter().any(|e| {
                e["message"]
                    .as_str()
                    .is_some_and(|s| s.contains("projectId"))
            }));
            let other = Client {
                base,
                auth: Some(peer),
            }
            .graphql(OMITTED, input);
            assert!(other["data"]["workItemDescriptionTemplateContent"].is_null());
        },
    );
}

#[test]
#[ignore = "requires PostgreSQL, Git and curl"]
fn work_item_template_groups_follow_default_branch_commits() {
    const LIST: &str = r#"
        query workItemDescriptionTemplatesList($fullPath: ID!) {
          namespace(fullPath: $fullPath) {
            id
            workItemDescriptionTemplates {
              __typename
              nodes { __typename name projectId category }
            }
          }
        }
    "#;
    with_project(
        json!({"visibility":"private","default_branch":"main","initialize_with_readme":true}),
        |base, owner, _, project| {
            let client = Client {
                base,
                auth: Some(owner),
            };
            let scope = format!("/api/v4/projects/{}", project["id"]);
            let commit = |actions: Value| {
                client.post(
                    &format!("{scope}/repository/commits"),
                    json!({"branch":"main", "commit_message":"Issue templates", "actions":actions}),
                );
            };
            let check = |names: &[&str]| {
                let data = client.data(LIST, json!({"fullPath":project["path_with_namespace"]}));
                let nodes: Vec<_> = names
                    .iter()
                    .map(|name| {
                        json!({
                            "__typename":"WorkItemDescriptionTemplate","name":name,
                            "projectId":project["id"].to_string(),"category":"Project Templates"
                        })
                    })
                    .collect();
                assert_eq!(
                    data["namespace"]["workItemDescriptionTemplates"],
                    json!({
                        "__typename":"WorkItemDescriptionTemplateConnection","nodes":nodes
                    })
                );
            };
            let moon = ".gitlab/issue_templates/Moon.md";
            commit(json!([{"action":"create","file_path":moon,"content":"Moon issue fixture\n"}]));
            check(&["Moon"]);
            commit(json!([
                {"action":"update","file_path":moon,"content":"Updated Moon\n"},
                {"action":"create","file_path":".gitlab/issue_templates/April.md","content":"April\n"}
            ]));
            for _ in 0..2 {
                check(&["April", "Moon"]);
            }
            let templates = format!("{scope}/templates/issues");
            assert_eq!(client.get(&templates).as_array().unwrap().len(), 2);
            assert_eq!(
                client.get(&format!("{templates}/Moon"))["content"],
                "Updated Moon\n"
            );
        },
    );
}
