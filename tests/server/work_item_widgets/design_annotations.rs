// CE pages.work_items design viewer and annotation inputs (chunks 61180 and 66881).
#[path = "design_transfer.rs"]
mod transfer;

use super::*;
use base64::{Engine as _, engine::general_purpose::STANDARD};

const NOTE: &str = r#"
fragment DesignNote on Note {
  id author { ...Author } body bodyHtml createdAt resolved imported
  awardEmoji { nodes { name user { id name } } }
  position { diffRefs { baseSha startSha headSha } x y height width }
  userPermissions { adminNote repositionNote awardEmoji }
  discussion { id notes { nodes { id } } }
}
fragment Author on User { id avatarUrl name username webUrl webPath }
"#;

const DETAIL: &str = r#"
query getDesignDetails($id: DesignManagementDesignAtVersionID!) {
  designManagement {
    designAtVersion(id: $id) {
      id event image imageV432x230
      design {
        id filename notesCount description descriptionHtml fullPath
        currentUserTodos(state: pending) { nodes { id } }
        diffRefs { baseSha startSha headSha }
        discussions {
          nodes {
            id replyId resolvable resolved resolvedAt resolvedBy { id name webUrl }
            notes { nodes { ...DesignNote } }
          }
        }
        issue {
          id title webPath webUrl participants { nodes { ...Author } }
          userPermissions { createDesign updateDesign }
        }
      }
      version { id sha createdAt author { id name avatarUrl } }
    }
  }
}
"#;
const CREATE: &str = r#"
mutation createImageWorkItemDiffNote($input: CreateImageDiffNoteInput!) {
  createImageDiffNote(input: $input) {
    note {
      ...DesignNote
      discussion {
        id replyId
        noteable { ... on Design { id image currentUserTodos(state: pending) { nodes { id } } } }
        notes { nodes { ...DesignNote } }
      }
    }
    errors
  }
}
"#;
const REPLY: &str = "mutation($input:CreateNoteInput!){ createNote(input:$input){ note {id body position{x} discussion{id}} errors } }";
const EDIT: &str =
    "mutation($input:UpdateNoteInput!){ updateNote(input:$input){ note {id body} errors } }";
const MOVE: &str = "mutation($input:RepositionImageDiffNoteInput!){ repositionImageDiffNote(input:$input){note{id position{x y}} errors} }";
const DELETE: &str =
    "mutation($input:DestroyNoteInput!){ destroyNote(input:$input){ errors note {id} } }";
const RESOLVE: &str = "mutation($input:DiscussionToggleResolveInput!){discussionToggleResolve(input:$input){ discussion {id resolved resolvedBy {id} noteable {... on Design {id}}} errors }}";

fn images() -> (Vec<u8>, Vec<u8>) {
    let blue=STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgqP8PAAIBAX+15rfNAAAAAElFTkSuQmCC").unwrap();
    let red=STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP438EAAAQRAYhxoDirAAAAAElFTkSuQmCC").unwrap();
    (blue, red)
}

fn upload(client: Client<'_>, project: &Value, issue: &Value, image: &[u8]) -> Value {
    let file = NamedTempFile::new().unwrap();
    std::fs::write(file.path(), image).unwrap();
    let operations = json!({"query":r#"mutation uploadWorkItemDesign($projectPath:ID!,$iid:ID!,$files:[Upload!]!) {
        designManagementUpload(input:{projectPath:$projectPath,iid:$iid,files:$files}){
            designs {id fullPath diffRefs {headSha startSha baseSha} versions {nodes {id}}} errors
        }}"#,"variables":{"projectPath":project["path_with_namespace"],"iid":issue["iid"].to_string(),"files":[null]}});
    let (status, raw) = request(
        client.base,
        "/api/graphql",
        &[
            "-H",
            &format!("@{}", client.auth.unwrap().path().display()),
            "--form-string",
            &format!("operations={operations}"),
            "--form-string",
            r#"map={"0":["variables.files.0"]}"#,
            "--form",
            &format!(
                "0=@{};filename=testfile.png;type=image/png",
                file.path().display()
            ),
        ],
    );
    assert_eq!(status, 200, "{raw}");
    let result: Value = serde_json::from_str(&raw).unwrap();
    assert!(result.get("errors").is_none(), "{result}");
    result["data"]["designManagementUpload"]["designs"][0].clone()
}

fn design_version(design: &Value, version: &Value) -> String {
    let id = design["id"].as_str().unwrap().rsplit('/').next().unwrap();
    let rev = version["versions"]["nodes"][0]["id"]
        .as_str()
        .unwrap()
        .rsplit('/')
        .next()
        .unwrap();
    format!("gid://gitlab/DesignManagement::DesignAtVersion/{id}.{rev}")
}

fn denied(client: Client<'_>, doc: &str, input: Value) {
    let result = client.graphql(doc, json!({"input":input}));
    assert_eq!(result["errors"][0]["message"], DENIED, "{result}");
}

#[test]
#[ignore = "requires local PostgreSQL, Git and curl"]
fn design_annotations_bind_the_image_and_recheck_permissions() {
    with_project(
        json!({"visibility":"private","initialize_with_readme":true}),
        |base, owner, peer, project| {
            let owner = Client {
                base,
                auth: Some(owner),
            };
            let peer = Client {
                base,
                auth: Some(peer),
            };
            let fixture = Fixture {
                owner,
                peer,
                anonymous: Client { base, auth: None },
                scope: format!("/api/v4/projects/{}", project["id"]),
                full_path: &project["path_with_namespace"],
                user_id: peer.get("/api/v4/user")["id"].clone(),
            };
            let issues = format!("{}/issues", fixture.scope);
            let issue = owner.post(&issues, json!({"title":"Synthetic design review"}));
            let other = owner.post(&issues, json!({"title":"Separate review"}));
            let comments = format!("{issues}/{}/notes", issue["iid"]);
            let plain = owner.post(&comments, json!({"body":"Ordinary issue note"}));
            let (blue, red) = images();
            let first = upload(owner, project, &issue, &blue);
            let sibling = upload(owner, project, &other, &blue);
            let design = upload(owner, project, &issue, &red);
            let link = format!(
                "/{}/-/work_items/{}/designs/testfile.png",
                project["path_with_namespace"].as_str().unwrap(),
                issue["iid"]
            );
            let open = |client: Client<'_>, path: &str| {
                let header = format!("@{}", client.auth.unwrap().path().display());
                request(base, path, &["-H", &header])
            };
            let (status, html) = open(owner, &link);
            assert_eq!(status, 200);
            assert!(html.contains(r#"data-page="projects:work_items:show""#));
            assert_eq!(open(peer, &link).0, 404);
            for (source, status) in [(&first, 200), (&sibling, 404)] {
                let version = source["versions"]["nodes"][0]["id"]
                    .as_str()
                    .unwrap()
                    .rsplit('/')
                    .next()
                    .unwrap();
                assert_eq!(open(owner, &format!("{link}?version={version}")).0, status);
            }
            for bad in [
                format!("{link}/extra"),
                format!("{link}?version=bad"),
                link.replace("testfile.png", "unknown.png"),
                link.replace("/work_items/", "/issues/"),
            ] {
                assert_eq!(open(owner, &bad).0, 404);
            }
            let id = &design["id"];
            let detail = format!("{DETAIL}{NOTE}");
            let create = format!("{CREATE}{NOTE}");
            let at = json!({"id":design_version(&design,&design)});
            let fetch = |client: Client<'_>| {
                client.data(&detail, at.clone())["designManagement"]["designAtVersion"]["design"]
                    .clone()
            };
            assert_eq!(fetch(owner)["notesCount"], 0);
            let cross = owner.graphql(&detail, json!({"id":design_version(&design,&sibling)}));
            assert_eq!(cross["errors"][0]["message"], DENIED, "{cross}");
            let position = json!({"x":20,"y":30,"width":200,"height":120,
            "paths":{"newPath":design["fullPath"]},"headSha":design["diffRefs"]["headSha"],
            "baseSha":design["diffRefs"]["baseSha"],"startSha":design["diffRefs"]["startSha"]});
            let input = json!({"noteableId":id,"body":"**Review**","position":position});
            denied(peer, &create, input.clone());
            let mut wrong = input.clone();
            wrong["position"]["paths"]["newPath"] = sibling["fullPath"].clone();
            denied(owner, &create, wrong);
            let mut invalid = input.clone();
            invalid["position"]["x"] = json!(201);
            let bad = owner.graphql(&create, json!({"input":invalid}));
            assert_eq!(bad["errors"][0]["message"], "Invalid image position");
            assert_eq!(fetch(owner)["discussions"]["nodes"], json!([]));
            let added = owner.data(&create, json!({"input":input}));
            let root = &added["createImageDiffNote"]["note"];
            let discussion = &root["discussion"]["id"];
            assert_ne!(root["id"], format!("gid://gitlab/Note/{}", plain["id"]));
            assert_eq!(root["discussion"]["noteable"]["id"], *id);
            assert_eq!(
                root["discussion"]["notes"]["nodes"][0]["discussion"]["id"],
                *discussion
            );
            assert_eq!(root["position"]["diffRefs"], design["diffRefs"]);
            assert_eq!(root["position"]["x"], 20);
            assert_eq!(root["userPermissions"]["repositionNote"], true);
            assert!(
                root["bodyHtml"]
                    .as_str()
                    .unwrap()
                    .contains("<strong>Review</strong>")
            );
            let list = || {
                owner.item(DESIGNS,&issue)["features"]["designs"]["designCollection"]["designs"]["nodes"][0].clone()
            };
            assert_eq!(list()["notesCount"], 1);
            let old = owner.data(&detail, json!({"id":design_version(&design,&first)}));
            assert_eq!(
                old["designManagement"]["designAtVersion"]["design"]["notesCount"],
                0
            );
            let mv = json!({"id":root["id"],"position":{"x":45,"y":67,"width":200,"height":120}});
            let update = json!({"id":root["id"],"body":"Revised"});
            let reply = json!({"noteableId":id,"discussionId":discussion,"body":"Reply"});
            let resolve = json!({"id":discussion,"resolve":true});
            let remove = json!({"id":root["id"]});
            fixture.grant_guest();
            assert_eq!(open(peer, &link).0, 200);
            let seen = fetch(peer);
            assert_eq!(
                seen["discussions"]["nodes"][0]["notes"]["nodes"][0]["userPermissions"]["adminNote"],
                false
            );
            denied(peer, MOVE, mv.clone());
            denied(peer, EDIT, update.clone());
            denied(peer, DELETE, remove.clone());
            denied(peer, RESOLVE, resolve.clone());
            let mut mismatch = reply.clone();
            mismatch["noteableId"] = sibling["id"].clone();
            denied(owner, REPLY, mismatch);
            owner.data(MOVE, json!({"input":mv}));
            owner.data(EDIT, json!({"input":update}));
            fixture.role(20);
            let response = peer.data(REPLY, json!({"input":reply}));
            let second = &response["createNote"]["note"];
            assert!(second["position"].is_null());
            assert_eq!(second["discussion"]["id"], *discussion);
            assert_eq!(list()["notesCount"], 2);
            let result = owner.data(RESOLVE, json!({"input":resolve}));
            assert_eq!(
                result["discussionToggleResolve"]["discussion"]["resolved"],
                true
            );
            let row = fetch(peer);
            let saved = &row["discussions"]["nodes"][0]["notes"]["nodes"][0];
            assert_eq!(saved["body"], "Revised");
            assert_eq!(saved["position"]["x"], 45);
            assert_eq!(saved["position"]["diffRefs"], design["diffRefs"]);
            assert_eq!(
                saved["discussion"]["notes"]["nodes"]
                    .as_array()
                    .unwrap()
                    .len(),
                2
            );
            fixture.revoke();
            assert_eq!(open(peer, &link).0, 404);
            assert_eq!(
                peer.graphql(&detail, at.clone())["errors"][0]["message"],
                DENIED
            );
            denied(peer, REPLY, reply);
            denied(peer, EDIT, json!({"id":second["id"],"body":"Revoked"}));
            denied(peer, DELETE, json!({"id":second["id"]}));
            owner.data(DELETE, json!({"input":remove}));
            let remaining = fetch(owner);
            let last = &remaining["discussions"]["nodes"][0]["notes"]["nodes"][0];
            assert_eq!(last["id"], second["id"]);
            assert_eq!(last["body"], "Reply");
            assert_eq!(last["position"]["x"], 45);
            owner.data(DELETE, json!({"input":{"id":second["id"]}}));
            assert_eq!(fetch(owner)["discussions"]["nodes"], json!([]));
            assert_eq!(list()["notesCount"], 0);
            assert_eq!(
                owner.get(&format!("{comments}/{}", plain["id"]))["body"],
                "Ordinary issue note"
            );
        },
    );
}
