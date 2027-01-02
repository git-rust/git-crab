use super::{
    Postgres,
    deploy_keys::{api, auth_for},
    serve,
};
use serde_json::{Value, json};
use tempfile::NamedTempFile;

struct Project<'a> {
    base: &'a str,
    scope: String,
    owner: &'a NamedTempFile,
    other: &'a NamedTempFile,
}

impl Project<'_> {
    fn call(&self, path: &str, method: &str, data: Option<Value>, status: u16) -> Value {
        api(
            self.base,
            &format!("{}{path}", self.scope),
            self.owner,
            method,
            data,
            status,
        )
    }
    fn get(&self, path: &str) -> Value {
        self.call(path, "GET", None, 200)
    }
    fn create(&self, path: &str, data: Value) -> Value {
        self.call(path, "POST", Some(data), 201)
    }
    fn change(&self, branch: &str, start: Option<&str>, message: &str, action: Value) -> String {
        let mut data = json!({"branch":branch,"commit_message":message,"actions":[action]});
        if let Some(start) = start {
            data["start_branch"] = json!(start);
        }
        self.create("/repository/commits", data)["id"]
            .as_str()
            .unwrap()
            .to_owned()
    }
}

fn fixture(check: impl FnOnce(&Project<'_>, &str)) {
    let dir = tempfile::tempdir().unwrap();
    let db = Postgres::start(dir.path());
    let owner = auth_for(&db, "owner");
    let other = auth_for(&db, "outsider");
    let (_app, base) = serve(db.forge(), dir.path());
    let project = api(
        &base,
        "/api/v4/projects",
        &owner,
        "POST",
        Some(json!({"name":"repository-ops","visibility":"private","default_branch":"main"})),
        201,
    );
    let p = Project {
        base: &base,
        scope: format!("/api/v4/projects/{}", project["id"]),
        owner: &owner,
        other: &other,
    };
    let first = p.change(
        "main",
        None,
        "Add guide",
        json!({"action":"create","file_path":"docs/qa scenario.txt","content":"one\n"}),
    );
    check(&p, &first);
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn branch_from_unborn_default_seeds_one_readme_commit() -> anyhow::Result<()> {
    use super::{Api, GitAccount, request};

    let root = tempfile::tempdir()?;
    let db = Postgres::start(root.path());
    let (_app, base) = serve(db.forge(), root.path());
    let owner = GitAccount::create(&db, root.path(), &base, "owner");
    let reporter = GitAccount::create(&db, root.path(), &base, "reporter");
    let api = Api::new(&base, &owner);
    let group = api.post(
        "/api/v4/groups",
        json!({"name":"Team","path":"team","visibility":"public"}),
    );
    let project = |name: &str, readme: bool| {
        api.post(
            "/api/v4/projects",
            json!({
                "name":name, "namespace_id":group["id"], "visibility":"public",
                "initialize_with_readme":readme, "default_branch":"main"
            }),
        );
        format!("/api/v4/projects/team%2F{name}")
    };
    let create = |scope: &str, actor: &GitAccount| {
        request(
            &base,
            &format!("{scope}/repository/branches"),
            &[
                "--header",
                &actor.private,
                "--data",
                "branch=brand-new-branch&ref=main",
            ],
        )
    };
    let initialized = project("initialized", true);
    let existing = api.get(&format!("{initialized}/repository/branches/main"));
    assert_eq!(create(&initialized, &owner).0, 201);
    let copy = api.get(&format!(
        "{initialized}/repository/branches/brand-new-branch"
    ));
    assert_eq!(copy["commit"]["id"], existing["commit"]["id"]);

    let scope = project("empty", false);
    let branches = format!("{scope}/repository/branches");
    let main = format!("{branches}/main");
    let target = format!("{branches}/brand-new-branch");
    let user = Api::new(&base, &reporter).get("/api/v4/user");
    api.post(
        &format!("{scope}/members"),
        json!({"user_id":user["id"], "access_level":20}),
    );
    assert_eq!(create(&scope, &reporter).0, 403);
    api.expect("GET", &main, None, 404);
    api.expect("GET", &target, None, 404);

    api.expect(
        "POST",
        &branches,
        Some(json!({"branch":"brand-new-branch","ref":"missing"})),
        400,
    );
    assert_eq!(api.get(&branches), json!([]));
    let rules = format!("{scope}/protected_branches");
    api.post(
        &rules,
        json!({"name":"brand-new-branch","push_access_level":0,"merge_access_level":0}),
    );
    assert_eq!(create(&scope, &owner).0, 400);
    api.expect("GET", &main, None, 404);
    api.expect("GET", &target, None, 404);
    api.expect("DELETE", &format!("{rules}/brand-new-branch"), None, 204);

    // Both names are valid alone, but Git cannot store both in one ref transaction.
    api.expect(
        "POST",
        &branches,
        Some(json!({"branch":"main/child","ref":"main"})),
        400,
    );
    assert_eq!(api.get(&branches), json!([]));

    let (status, body) = create(&scope, &owner);
    assert_eq!(status, 201);
    let created: Value = serde_json::from_str(&body)?;
    assert_eq!(created["name"], "brand-new-branch");
    let commit = &created["commit"];
    assert_eq!(commit["parent_ids"], json!([]));
    assert_eq!(commit["message"], "Add README.md");
    assert_eq!(commit["author_name"], "owner");
    assert_eq!(commit["committer_name"], commit["author_name"]);
    let tree = api.get(&format!("{scope}/repository/tree?ref=main"));
    assert_eq!(tree.as_array().map(Vec::len), Some(1));
    assert_eq!(tree[0]["path"], "README.md");
    let file = api.get(&format!("{scope}/repository/files/README.md?ref=main"));
    assert_eq!(file["size"], 0);
    let check_refs = || {
        assert_eq!(api.get(&branches).as_array().map(Vec::len), Some(2));
        for (path, default) in [(&main, true), (&target, false)] {
            let branch = api.get(path);
            assert_eq!(branch["default"], default);
            assert_eq!(branch["commit"]["id"], commit["id"]);
        }
    };
    check_refs();
    assert_eq!(create(&scope, &owner).0, 400);
    check_refs();
    Ok(())
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn languages_use_default_branch_and_exclude_plain_text() {
    fixture(|p, _| {
        assert_eq!(p.get("/languages"), json!({}));
        api(
            p.base,
            &format!("{}/languages", p.scope),
            p.other,
            "GET",
            None,
            404,
        );
        let source =
            json!({"action":"create","file_path":"src/lib.rs","content":"pub fn main() {}\n"});
        p.change("topic", Some("main"), "Add Rust", source.clone());
        assert_eq!(p.get("/languages"), json!({}));
        p.change("main", None, "Add Rust", source);
        assert_eq!(p.get("/languages"), json!({"Rust":100.0}));
    })
}

fn feature(p: &Project<'_>) -> String {
    p.change(
        "feature",
        Some("main"),
        "Update guide\n\nChangelog: added",
        json!({"action":"update","file_path":"docs/qa scenario.txt","content":"one\ntwo\n"}),
    )
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn repository_graph_uses_visible_refs_and_follows_the_selected_revision() {
    fixture(|p, root| {
        let tip = feature(p);
        let get = |user: &NamedTempFile, path: &str| {
            super::request(
                p.base,
                &format!("/owner/repository-ops/-/{path}"),
                &["-H", &format!("@{}", user.path().display())],
            )
        };
        for path in [
            "network/main",
            "network/main.json",
            "graphs/main.json",
            "files/main",
            "files/main.json",
        ] {
            assert_eq!(get(p.other, path).0, 404);
        }
        let (status, page) = get(p.owner, "network/feature");
        assert_eq!(status, 200);
        assert!(page.contains("pages.projects.network.show"));
        assert!(page.contains(&format!("data-commit-id=\"{tip}\"")));
        let read = |path: &str| {
            api(
                p.base,
                &format!("/owner/repository-ops/-/{path}"),
                p.owner,
                "GET",
                None,
                200,
            )
        };
        assert_eq!(read("files/main"), json!(["docs/qa scenario.txt"]));
        assert_eq!(read("files/main.json"), read("files/main"));
        let graph = read("network/main.json");
        assert_eq!(graph["commits"][0]["id"], tip);
        assert_eq!(graph["commits"][0]["parents"][0][0], root);
        assert_eq!(graph["commits"][1]["refs"], "main");
        assert_eq!(graph["days"].as_array().map(Vec::len), Some(2));
        let subset = read("network/feature?extended_sha1=main&filter_ref=1&format=json");
        let same_second = graph["commits"][0]["date"] == graph["commits"][1]["date"];
        let count = if same_second { 2 } else { 1 };
        assert_eq!(subset["commits"].as_array().map(Vec::len), Some(count));
        assert_eq!(subset["commits"][count - 1]["id"], root);
        assert_eq!(
            read("graphs/feature.json").as_array().map(Vec::len),
            Some(2)
        );
        assert_eq!(
            get(p.owner, "network/main.json?extended_sha1=missing").0,
            404
        );
    });
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn changelog_preview_matches_committed_range() {
    use base64::{Engine, engine::general_purpose::STANDARD};
    fixture(|p, a| {
        let b = feature(p);
        let path = "/repository/changelog";
        let preview = p.get(&format!(
            "{path}?version=1.0.0&from={a}&to={b}&date=2024-01-01T10:00:00Z"
        ));
        let notes = preview["notes"].as_str().unwrap();
        assert!(
            notes.starts_with("## 1.0.0 (2024-01-01)\n\n### added (1 change)\n\n- [Update guide](")
        );
        assert!(notes.ends_with(&format!("/-/commit/{b})\n")));
        let body = json!({"branch":"feature","from":a,"to":b,"version":"1.0.0","date":"2024-01-01T10:00:00Z"});
        api(
            p.base,
            &format!("{}{path}", p.scope),
            p.other,
            "POST",
            Some(body.clone()),
            404,
        );
        p.call(path, "POST", Some(body), 200);
        let file = p.get("/repository/files/CHANGELOG.md?ref=feature");
        assert_eq!(
            STANDARD.decode(file["content"].as_str().unwrap()).unwrap(),
            notes.as_bytes()
        );
        assert_eq!(p.get("/repository/branches/main")["commit"]["id"], a);
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn cherry_pick_preview_checks_the_actual_merge_without_moving_the_target() {
    fixture(|p, a| {
        let b = feature(p);
        p.create(
            "/repository/branches",
            json!({"branch":"copy","ref":"main"}),
        );
        let path = format!("/repository/commits/{b}/cherry_pick");
        let body = json!({"branch":"copy","dry_run":true});
        api(
            p.base,
            &format!("{}{path}", p.scope),
            p.other,
            "POST",
            Some(body.clone()),
            404,
        );
        assert_eq!(
            p.call(&path, "POST", Some(body), 200),
            json!({"dry_run":"success"})
        );
        assert_eq!(p.get("/repository/branches/copy")["commit"]["id"], a);
        p.call(
            &path,
            "POST",
            Some(json!({"branch":"feature","dry_run":true})),
            400,
        );
        let c = p.change(
            "copy",
            None,
            "Diverge",
            json!({"action":"update","file_path":"docs/qa scenario.txt","content":"three\n"}),
        );
        p.call(
            &path,
            "POST",
            Some(json!({"branch":"copy","dry_run":true})),
            400,
        );
        assert_eq!(p.get("/repository/branches/copy")["commit"]["id"], c);
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn revert_preview_applies_the_inverse_change_only_in_staging() {
    fixture(|p, _| {
        let b = feature(p);
        let path = format!("/repository/commits/{b}/revert");
        let body = json!({"branch":"feature","dry_run":true});
        assert_eq!(
            p.call(&path, "POST", Some(body), 200),
            json!({"dry_run":"success"})
        );
        assert_eq!(p.get("/repository/branches/feature")["commit"]["id"], b);
        p.call(
            &path,
            "POST",
            Some(json!({"branch":"main","dry_run":true})),
            400,
        );
        p.call(
            &path,
            "POST",
            Some(json!({"branch":"feature","dry_run":false})),
            400,
        );
        assert_eq!(p.get("/repository/branches/feature")["commit"]["id"], b);
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn submodule_update_is_visible_in_a_fresh_git_fetch() {
    use std::{fs, process::Command};
    fixture(|p, a| {
        let b = feature(p);
        let work = tempfile::tempdir().unwrap();
        let header = fs::read_to_string(p.owner.path()).unwrap();
        let git = |args: &[&str]| {
            String::from_utf8(super::checked(
                Command::new("git")
                    .current_dir(work.path())
                    .env("GIT_CONFIG_GLOBAL", "/dev/null")
                    .env("GIT_CONFIG_NOSYSTEM", "1")
                    .env("GIT_TERMINAL_PROMPT", "0")
                    .env("GIT_CONFIG_COUNT", "1")
                    .env("GIT_CONFIG_KEY_0", "http.extraHeader")
                    .env("GIT_CONFIG_VALUE_0", header.trim())
                    .args([
                        "-c",
                        "user.name=Tester",
                        "-c",
                        "user.email=test@example.invalid",
                    ])
                    .args(args),
            ))
            .unwrap()
        };
        let url = format!("{}/owner/repository-ops.git", p.base);
        git(&["clone", &url, "."]);
        git(&["checkout", "-b", "component-test"]);
        fs::write(
            work.path().join(".gitmodules"),
            format!("[submodule \"library\"]\n\tpath = library\n\turl = {url}\n"),
        )
        .unwrap();
        git(&["add", ".gitmodules"]);
        git(&[
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            a,
            "library",
        ]);
        git(&["commit", "-m", "Add submodule"]);
        git(&["push", "origin", "component-test"]);
        let body =
            json!({"branch":"component-test","commit_sha":b,"commit_message":"Update library"});
        p.call(
            "/repository/submodules/docs%2Fqa%20scenario.txt",
            "PUT",
            Some(body.clone()),
            400,
        );
        let response = p.call("/repository/submodules/library", "PUT", Some(body), 200);
        assert_eq!(response["title"], "Update library");
        git(&[
            "fetch",
            "--no-recurse-submodules",
            "origin",
            "component-test",
        ]);
        assert_eq!(
            git(&["ls-tree", "FETCH_HEAD", "library"]),
            format!("160000 commit {b}\tlibrary\n")
        );
        let tree = p.get("/repository/tree?ref=component-test");
        assert!(
            tree.as_array()
                .unwrap()
                .iter()
                .any(|entry| entry["name"] == "library"
                    && entry["id"] == b
                    && entry["mode"] == "160000")
        );
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn merged_cleanup_preserves_protected_unmerged_and_default_branches() {
    fixture(|p, a| {
        let feature = feature(p);
        for name in ["copy", "keep", "busy"] {
            p.create("/repository/branches", json!({"branch":name,"ref":"main"}));
        }
        p.create(
            "/protected_branches",
            json!({"name":"keep","push_access_level":0,"merge_access_level":0}),
        );
        p.create(
            "/merge_requests",
            json!({
                "source_branch":"feature","target_branch":"busy","title":"Keep the target"
            }),
        );
        let path = "/repository/merged_branches";
        p.call(path, "DELETE", None, 202);
        assert_eq!(p.get("/repository/branches/copy")["commit"]["id"], a);
        let head = p.change(
            "main",
            None,
            "Add readme",
            json!({"action":"create","file_path":"README.md","content":"Hello\n"}),
        );
        api(
            p.base,
            &format!("{}{path}", p.scope),
            p.other,
            "DELETE",
            None,
            404,
        );
        let cleanup = |auth: &NamedTempFile, origin: &str, method: &str| {
            super::request(
                p.base,
                "/owner/repository-ops/-/merged_branches",
                &[
                    "-H",
                    &format!("@{}", auth.path().display()),
                    "-H",
                    &format!("Origin: {origin}"),
                    "--data",
                    &format!("_method={method}"),
                ],
            )
            .0
        };
        assert_eq!(cleanup(p.owner, "https://other.invalid", "delete"), 404);
        assert_eq!(cleanup(p.owner, p.base, "get"), 404);
        assert_eq!(cleanup(p.other, p.base, "delete"), 404);
        assert_eq!(p.get("/repository/branches/copy")["commit"]["id"], a);
        assert_eq!(cleanup(p.owner, p.base, "delete"), 303);
        p.call("/repository/branches/copy", "GET", None, 404);
        p.create("/repository/branches", json!({"branch":"copy","ref":a}));
        p.call(path, "DELETE", None, 202);
        p.call("/repository/branches/copy", "GET", None, 404);
        assert_eq!(p.get("/repository/branches/main")["commit"]["id"], head);
        assert_eq!(p.get("/repository/branches/busy")["commit"]["id"], a);
        assert_eq!(p.get("/repository/branches/keep")["commit"]["id"], a);
        assert_eq!(
            p.get("/repository/branches/feature")["commit"]["id"],
            feature
        );
    })
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn global_mr_search_filters_before_pagination_and_respects_visibility() {
    fixture(|p, _| {
        feature(p);
        let mr=p.create(
            "/merge_requests",
            json!({"source_branch":"feature","target_branch":"main","title":"Sample merge request"}),
        );
        let path = "/api/v4/merge_requests?scope=all&search=sample&per_page=1";
        let result = api(p.base, path, p.owner, "GET", None, 200);
        assert_eq!(result.as_array().unwrap().len(), 1);
        assert_eq!(result[0]["iid"], mr["iid"]);
        assert_eq!(result[0]["project_id"], mr["project_id"]);
        assert_eq!(api(p.base, path, p.other, "GET", None, 200), json!([]));
        for query in [
            "scope=all&search=absent",
            "scope=assigned_to_me",
            "scope=all&page=2&per_page=1",
        ] {
            assert_eq!(
                api(
                    p.base,
                    &format!("/api/v4/merge_requests?{query}"),
                    p.owner,
                    "GET",
                    None,
                    200
                ),
                json!([])
            );
        }
        assert_eq!(
            api(p.base, "/api/v4/merge_requests", p.owner, "GET", None, 200)[0]["id"],
            mr["id"]
        );

        // The server allows only eight simultaneous repository operations.
        // A serial search must also work across more than eight projects.
        for index in 0..8 {
            let item = api(
                p.base,
                "/api/v4/projects",
                p.owner,
                "POST",
                Some(json!({
                    "name":format!("extra-{index}"),"visibility":"private","default_branch":"main",
                    "initialize_with_readme":true
                })),
                201,
            );
            let extra = Project {
                scope: format!("/api/v4/projects/{}", item["id"]),
                ..*p
            };
            extra.change(
                "extra",
                Some("main"),
                "Extra",
                json!({
                    "action":"create","file_path":"extra.txt","content":"extra"
                }),
            );
            extra.create(
                "/merge_requests",
                json!({
                    "source_branch":"extra","target_branch":"main","title":"Other"
                }),
            );
        }
        let matches = api(p.base, path, p.owner, "GET", None, 200);
        assert_eq!(matches[0]["project_id"], mr["project_id"]);
    })
}
