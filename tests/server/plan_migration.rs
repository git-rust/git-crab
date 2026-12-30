use data_encoding::HEXLOWER;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs,
    path::{Path, PathBuf},
    process::{Command, Output},
};
use tempfile::TempDir;

const STORES: [&str; 12] = [
    "postgresql",
    "gitaly",
    "object_pools",
    "lfs",
    "uploads",
    "packages",
    "ci_artifacts",
    "ci_traces",
    "secure_files",
    "redis",
    "registry_metadata",
    "registry_blobs",
];
const FROZEN: &str = "2026-12-01T10:30:00Z";

fn sha256(content: &[u8]) -> String {
    HEXLOWER.encode(&Sha256::digest(content))
}

fn names(root: &Path) -> BTreeSet<PathBuf> {
    fs::read_dir(root)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .collect()
}

struct Snapshot {
    root: TempDir,
    capture: Value,
    inventory: Vec<Value>,
}

impl Snapshot {
    /// Up to five projects in a personal namespace and in nested groups, two of them forks.
    fn with_projects(count: usize) -> Self {
        let root = tempfile::tempdir().unwrap();
        let stores: Vec<_> = STORES
            .iter()
            .map(|kind| json!({"kind": kind, "location": format!("{kind}-1"), "state": "empty"}))
            .collect();
        let mut snapshot = Self {
            root,
            capture: json!({
                "format_version": 1, "source_instance": "ce-lab", "edition": "ce",
                "version": "19.6.2", "revision": "0123abcd", "schema_version": "20261112221109",
                "freeze": {"started_at": "2026-12-01T10:00:00Z", "ended_at": "2026-12-01T11:00:00Z"},
                "features": ["lfs", "container_registry"],
                "stores": stores,
                "keys": [{"name": "db_key_base", "reference": "vault:ce-lab/db_key_base"}],
            }),
            inventory: vec![
                json!({"kind": "namespace", "id": 1, "type": "user", "path": "alice", "owner_id": 9}),
                json!({"kind": "namespace", "id": 2, "type": "group", "path": "team"}),
                json!({"kind": "namespace", "id": 3, "type": "group", "path": "team/core", "parent_id": 2}),
            ],
        };
        snapshot.store("postgresql", b"database dump");
        snapshot.store("gitaly", b"repository archive");
        let projects = [
            ("alice/demo", 1, None),
            ("team/app", 2, None),
            ("team/core/lib", 3, None),
            ("alice/app", 1, Some(43)),
            ("team/core/app", 3, Some(45)),
        ];
        for (n, (path, namespace, parent)) in projects.into_iter().take(count).enumerate() {
            let mut project = json!({
                "kind": "project", "id": 42 + n, "path": path, "namespace_id": namespace,
                "repository_bytes": 1000 * (n + 1),
                "relations": {"issues": {"records": 1, "identities_sha256": sha256(b"40\n")}},
                "records": {"wiki": 1, "epics": 0},
            });
            if let Some(parent) = parent {
                project["forked_from"] = json!(parent);
            }
            snapshot.inventory.push(project);
        }
        snapshot
    }

    fn entry(&mut self, kind: &str) -> &mut Value {
        let index = STORES.iter().position(|store| *store == kind).unwrap();
        &mut self.capture["stores"][index]
    }

    fn store(&mut self, kind: &str, content: &[u8]) {
        let path = format!("{kind}.tar");
        fs::write(self.root.path().join(&path), content).unwrap();
        let entry = self.entry(kind);
        entry["state"] = json!("captured");
        entry["captured_at"] = json!(FROZEN);
        entry["files"] = json!([{"path": path, "size": content.len(), "sha256": sha256(content)}]);
    }

    /// Runs without a database URL, so opening a target would fail loudly.
    fn plan(&self, output: &str) -> Output {
        let root = self.root.path();
        fs::write(root.join("capture.json"), self.capture.to_string()).unwrap();
        let rows: String = self
            .inventory
            .iter()
            .map(|row| format!("{row}\n"))
            .collect();
        fs::write(root.join("inventory.ndjson"), rows).unwrap();
        let details = format!("{output}.details");
        Command::new(env!("CARGO_BIN_EXE_forge-server"))
            .current_dir(root)
            .env_remove("DATABASE_URL")
            .args(["plan-migration", "--capture", "capture.json"])
            .args(["--inventory", "inventory.ndjson", "--output", output])
            .args(["--details", details.as_str()])
            .output()
            .unwrap()
    }

    fn accepted(&self, output: &str) -> (Value, Vec<u8>) {
        let result = self.plan(output);
        let stderr = String::from_utf8_lossy(&result.stderr);
        let stdout = String::from_utf8_lossy(&result.stdout);
        assert!(result.status.success(), "{stderr}{stdout}");
        let manifest = fs::read(self.root.path().join(output)).unwrap();
        let summary: Value = serde_json::from_slice(&result.stdout).unwrap();
        assert_eq!(summary["manifest_sha256"], json!(sha256(&manifest)));
        (summary, manifest)
    }

    /// Require a refusal without a manifest and return the blocking codes.
    fn blocked(&self) -> Vec<String> {
        let details = self.root.path().join("blocked.json.details");
        let _ = fs::remove_file(&details);
        let result = self.plan("blocked.json");
        assert!(!result.status.success());
        let mut expected = names(self.root.path());
        assert!(expected.remove(&details));
        assert!(!expected.contains(&self.root.path().join("blocked.json")));
        assert!(!self.root.path().join("repositories").exists());
        let summary: Value = serde_json::from_slice(&result.stdout).unwrap();
        assert_eq!(summary["status"], json!("blocked"));
        let findings = summary["findings"].as_array().unwrap();
        assert!(
            findings
                .iter()
                .all(|finding| !finding["action"].as_str().unwrap().is_empty())
        );
        findings
            .iter()
            .filter(|finding| finding["severity"] == "blocked")
            .map(|finding| finding["code"].as_str().unwrap().to_owned())
            .collect()
    }
}

#[test]
fn plans_generated_instances_deterministically() {
    for count in [0, 1, 5] {
        let mut snapshot = Snapshot::with_projects(count);
        let (summary, first) = snapshot.accepted("first.json");
        assert_eq!(summary["totals"]["projects"], json!(count));
        assert_eq!(summary["totals"]["namespaces"], json!(3));
        let status = if count == 0 { "needs_action" } else { "ready" };
        assert_eq!(summary["status"], json!(status));
        // The order of records in the input carries no meaning.
        snapshot.inventory.reverse();
        snapshot.capture["stores"].as_array_mut().unwrap().reverse();
        let (_, second) = snapshot.accepted("second.json");
        assert_eq!(first, second);
        let manifest: Value = serde_json::from_slice(&first).unwrap();
        assert_eq!(manifest["projects"].as_array().unwrap().len(), count);
        if count == 5 {
            assert_eq!(manifest["projects"][4]["forked_from"], json!(45));
            assert_eq!(
                manifest["projects"][0]["support"],
                json!({"epics": "absent", "issues": "supported", "wiki": "supported"})
            );
            // 31 bytes of files, all repositories and a second copy of the largest one.
            assert_eq!(summary["totals"]["staging_bytes"], json!(31 + 15000 + 5000));
            let details = fs::read(snapshot.root.path().join("first.json.details")).unwrap();
            let details: Value = serde_json::from_slice(&details).unwrap();
            assert_eq!(
                details["largest"]["projects"][0],
                json!({"path": "team/core/app", "bytes": 5000})
            );
        }
        let result = snapshot.plan("first.json");
        assert!(!result.status.success(), "an existing plan was overwritten");
    }
}

#[test]
fn pipeline_counts_require_preflight_without_changing_import_support() -> anyhow::Result<()> {
    let mut snapshot = Snapshot::with_projects(3);
    snapshot.inventory[3]["records"]["pipelines"] = json!(2);
    snapshot.inventory[4]["records"]["pipelines"] = json!(3);
    snapshot.inventory[5]["records"]["pipelines"] = json!(0);
    let (summary, first) = snapshot.accepted("first.json");
    let manifest: Value = serde_json::from_slice(&first)?;
    assert_eq!(manifest["projects"][0]["support"]["pipelines"], "supported");
    assert_eq!(manifest["projects"][2]["support"]["pipelines"], "absent");
    assert_eq!(manifest["findings"], json!([]));
    assert!(manifest.get("required_preflights").is_none());
    assert_eq!(summary["findings"], json!([]));
    assert_eq!(summary["status"], "needs_action");
    let requirements = &summary["required_preflights"];
    let action = &requirements[0]["action"];
    assert!(
        action
            .as_str()
            .is_some_and(|s| s.contains("import-ci-history --preflight"))
    );
    assert_eq!(
        requirements,
        &json!([{"code":"ci_history_preflight_required", "projects":2, "records":5, "action":action}])
    );
    assert!(!summary.to_string().contains("alice/demo"));
    let details: Value =
        serde_json::from_slice(&fs::read(snapshot.root.path().join("first.json.details"))?)?;
    assert_eq!(
        details["required_preflights"],
        json!([
            {"code":"ci_history_preflight_required", "subject":"alice/demo:pipelines", "records":2, "action":action},
            {"code":"ci_history_preflight_required", "subject":"team/app:pipelines", "records":3, "action":action}
        ])
    );
    snapshot.inventory.reverse();
    let (retry, second) = snapshot.accepted("second.json");
    assert_eq!(first, second);
    assert_eq!(summary, retry);
    Ok(())
}

#[test]
fn pipeline_preflight_totals_do_not_mask_blockers_or_overflow() -> anyhow::Result<()> {
    #[derive(serde::Deserialize)]
    struct Summary {
        required_preflights: Vec<Total>,
    }

    #[derive(serde::Deserialize)]
    struct Total {
        records: u128,
    }

    let mut snapshot = Snapshot::with_projects(2);
    snapshot.inventory[3]["records"]["pipelines"] = json!(u64::MAX);
    snapshot.inventory[4]["records"]["pipelines"] = json!(u64::MAX);
    snapshot.inventory[4]["records"]["epics"] = json!(1);
    let result = snapshot.plan("blocked.json");
    assert!(!result.status.success());
    let summary: Value = serde_json::from_slice(&result.stdout)?;
    assert_eq!(summary["status"], "blocked");
    assert_eq!(summary["findings"][0]["code"], "unsupported_records");
    assert_eq!(summary["required_preflights"][0]["projects"], 2);
    let exact: Summary = serde_json::from_slice(&result.stdout)?;
    assert_eq!(
        exact.required_preflights[0].records,
        2 * u128::from(u64::MAX)
    );
    assert!(!snapshot.root.path().join("blocked.json").exists());
    Ok(())
}

#[test]
fn zero_or_missing_pipelines_need_no_preflight() -> anyhow::Result<()> {
    let mut snapshot = Snapshot::with_projects(2);
    snapshot.inventory[3]["records"]["pipelines"] = json!(0);
    let (summary, bytes) = snapshot.accepted("empty.json");
    let manifest: Value = serde_json::from_slice(&bytes)?;
    assert_eq!(manifest["projects"][0]["support"]["pipelines"], "absent");
    assert!(
        manifest["projects"][1]["support"]
            .get("pipelines")
            .is_none()
    );
    assert_eq!(summary["status"], "ready");
    assert_eq!(summary["required_preflights"], json!([]));
    let details: Value =
        serde_json::from_slice(&fs::read(snapshot.root.path().join("empty.json.details"))?)?;
    assert_eq!(details["required_preflights"], json!([]));
    Ok(())
}

#[test]
fn separates_empty_disabled_and_uncaptured_stores() {
    let mut snapshot = Snapshot::with_projects(1);
    // Nobody uses the external registry, so an uncaptured one only needs a decision.
    snapshot.entry("registry_blobs")["state"] = json!("not_captured");
    let (summary, _) = snapshot.accepted("optional.json");
    assert_eq!(summary["status"], json!("needs_action"));
    assert_eq!(summary["findings"][0]["code"], json!("store_not_captured"));

    let project = snapshot.inventory.last_mut().unwrap();
    project["records"]["container_repositories"] = json!(1);
    project["stores"] = json!({"registry_blobs": {"objects": 2, "bytes": 10}});
    assert_eq!(snapshot.blocked(), ["required_store_not_captured"]);
    for state in ["empty", "disabled"] {
        snapshot.entry("registry_blobs")["state"] = json!(state);
        assert_eq!(snapshot.blocked(), ["store_contradicts_inventory"]);
    }
    snapshot.store("registry_blobs", b"blobs");
    snapshot.accepted("captured.json");

    snapshot.entry("gitaly")["state"] = json!("not_captured");
    snapshot.entry("gitaly")["files"] = json!([]);
    assert_eq!(snapshot.blocked(), ["required_store_not_captured"]);
    snapshot.capture["stores"].as_array_mut().unwrap().remove(1);
    assert_eq!(snapshot.blocked(), ["store_not_declared"]);
}

#[test]
fn blocks_records_and_store_objects_that_do_not_match() {
    let mut snapshot = Snapshot::with_projects(1);
    let mut plan = |records: Value, stores: Value| {
        let project = snapshot.inventory.last_mut().unwrap();
        project["records"] = records;
        project["stores"] = stores;
        snapshot.blocked()
    };
    // The LFS store is declared empty in every case.
    let lfs = |objects: u64| json!({"lfs": {"objects": objects, "bytes": 10}});
    for (records, stores) in [
        (json!({"lfs_objects": 3}), json!({})),
        (json!({"lfs_objects": 3}), lfs(0)),
        (json!({"uploads": 1}), json!({})),
        (json!({"secure_files": 1}), json!({})),
        (json!({"container_repositories": 1}), json!({})),
    ] {
        assert_eq!(plan(records, stores), ["store_usage_mismatch"]);
    }
    let both = ["store_usage_mismatch", "store_contradicts_inventory"];
    assert_eq!(plan(json!({"lfs_objects": 3}), lfs(2)), both);
    assert_eq!(plan(json!({}), lfs(3)), both);
    let packages = json!({"packages": {"objects": 2, "bytes": 10}});
    let two_types = json!({"generic_packages": 2, "npm_packages": 1});
    assert_eq!(plan(two_types, packages), both);
    // Matching counts reach the check of the empty store itself.
    assert_eq!(
        plan(json!({"lfs_objects": 3}), lfs(3)),
        ["store_contradicts_inventory"]
    );
    snapshot.store("lfs", b"objects");
    snapshot.accepted("captured.json");
}

#[test]
fn accepts_only_losses_that_the_strict_audit_can_explain() {
    let mut snapshot = Snapshot::with_projects(1);
    let mut accept = |action: &str| {
        let project = snapshot.inventory.last_mut().unwrap();
        project["relations"]["issues"]["accepted"] =
            json!([{"action": action, "reason": "outside_source_project", "count": 1}]);
        snapshot.plan(&format!("{action}.json"))
    };
    for action in ["skipped", "unsupported"] {
        assert!(accept(action).status.success());
    }
    for action in ["absent", "changed", "locally_deleted", "verified"] {
        let result = accept(action);
        let stderr = String::from_utf8_lossy(&result.stderr);
        assert!(!result.status.success());
        assert!(stderr.contains("unknown variant"), "{stderr}");
    }
    assert!(!snapshot.root.path().join("absent.json").exists());
}

#[test]
fn requires_independent_diff_version_identities_when_declared() {
    let mut snapshot = Snapshot::with_projects(1);
    let key = "merge_request_diff_versions";
    snapshot.inventory.last_mut().unwrap()["records"][key] = json!(2);
    assert_eq!(snapshot.blocked(), ["relation_without_identities"]);

    let project = snapshot.inventory.last_mut().unwrap();
    project["records"].as_object_mut().unwrap().remove(key);
    project["relations"]["merge_requests"] =
        json!({"records":1, "identities_sha256":sha256(b"61\n")});
    let versions = json!({"records":2, "identities_sha256":sha256(b"61:84\n61:87\n")});
    project["relations"][key] = versions.clone();
    let (_, manifest) = snapshot.accepted("versions.json");
    let manifest: Value = serde_json::from_slice(&manifest).unwrap();
    assert_eq!(manifest["projects"][0]["relations"][key], versions);
    assert_eq!(manifest["projects"][0]["support"][key], "supported");
}

#[test]
fn requires_identities_for_merge_request_state_events() {
    let mut snapshot = Snapshot::with_projects(1);
    let key = "merge_request_state_events";
    snapshot.inventory.last_mut().unwrap()["records"][key] = json!(2);
    assert_eq!(snapshot.blocked(), ["relation_without_identities"]);

    // One enriched event and one omitted identity in the ordinary CE export.
    let project = snapshot.inventory.last_mut().unwrap();
    project["records"].as_object_mut().unwrap().remove(key);
    project["relations"]["merge_requests"] =
        json!({"records": 2, "identities_sha256": sha256(b"61\n62\n")});
    let events = json!({
        "records": 2,
        "identities_sha256": sha256(b"93\nnull\n"),
        "accepted": [{"action": "unsupported", "reason": "incomplete_provenance", "count": 1}]
    });
    project["relations"][key] = events.clone();
    let (_, manifest) = snapshot.accepted("events.json");
    let manifest: Value = serde_json::from_slice(&manifest).unwrap();
    assert_eq!(manifest["projects"][0]["relations"][key], events);
    assert_eq!(manifest["projects"][0]["support"][key], "supported");
}

#[test]
fn blocks_mixed_damaged_and_foreign_snapshots() {
    let snapshot = Snapshot::with_projects(1);
    fs::write(
        snapshot.root.path().join("gitaly.tar"),
        b"repository archivf",
    )
    .unwrap();
    assert_eq!(snapshot.blocked(), ["checksum_mismatch"]);
    fs::remove_file(snapshot.root.path().join("gitaly.tar")).unwrap();
    assert_eq!(snapshot.blocked(), ["missing_file"]);
    let outside = tempfile::NamedTempFile::new().unwrap();
    fs::write(outside.path(), b"repository archive").unwrap();
    std::os::unix::fs::symlink(outside.path(), snapshot.root.path().join("gitaly.tar")).unwrap();
    assert_eq!(snapshot.blocked(), ["missing_file"]);

    let mut snapshot = Snapshot::with_projects(1);
    snapshot.entry("gitaly")["captured_at"] = json!("2026-12-01T11:00:01Z");
    assert_eq!(snapshot.blocked(), ["mixed_snapshot"]);
    snapshot.entry("gitaly")["captured_at"] = json!(FROZEN);
    snapshot.entry("gitaly")["source_instance"] = json!("other-lab");
    assert_eq!(snapshot.blocked(), ["mixed_snapshot"]);

    let mut snapshot = Snapshot::with_projects(1);
    snapshot.capture["version"] = json!("19.6.1");
    assert_eq!(snapshot.blocked(), ["version_drift"]);
    snapshot.capture["version"] = json!("19.6.2");
    snapshot.capture["edition"] = json!("ee");
    assert_eq!(snapshot.blocked(), ["unsupported_edition"]);
}

#[test]
fn blocks_ambiguous_ownership_and_unsupported_records() {
    let mut snapshot = Snapshot::with_projects(2);
    snapshot.inventory.push(json!({
        "kind": "namespace", "id": 4, "type": "group", "path": "team",
    }));
    assert_eq!(snapshot.blocked(), ["duplicate_path"]);
    snapshot.inventory.pop();
    snapshot.inventory.remove(1);
    // The group is gone, which orphans its subgroup and its project.
    assert_eq!(
        snapshot.blocked(),
        ["ambiguous_owner", "ambiguous_namespace"]
    );

    let mut snapshot = Snapshot::with_projects(1);
    let project = snapshot.inventory.last_mut().unwrap();
    project["forked_from"] = json!(7);
    project["records"]["project_hooks"] = json!(2);
    let (summary, _) = snapshot.accepted("actions.json");
    let codes: Vec<_> = summary["findings"]
        .as_array()
        .unwrap()
        .iter()
        .map(|finding| finding["code"].as_str().unwrap())
        .collect();
    assert_eq!(codes, ["records_need_action", "fork_parent_outside_plan"]);
    let project = snapshot.inventory.last_mut().unwrap();
    project["records"]["epics"] = json!(1);
    assert_eq!(snapshot.blocked(), ["unsupported_records"]);
}

#[test]
fn blocks_fork_cycles_and_shared_personal_owners() {
    let mut snapshot = Snapshot::with_projects(5);
    // 42 and 43 fork each other. 45 forks 43 and is not part of the cycle.
    snapshot.inventory[3]["forked_from"] = json!(43);
    snapshot.inventory[4]["forked_from"] = json!(42);
    assert_eq!(snapshot.blocked(), ["invalid_fork"]);
    let details = fs::read(snapshot.root.path().join("blocked.json.details")).unwrap();
    let details: Value = serde_json::from_slice(&details).unwrap();
    let subjects: Vec<_> = details["findings"]
        .as_array()
        .unwrap()
        .iter()
        .map(|finding| finding["subject"].as_str().unwrap())
        .collect();
    assert_eq!(subjects, ["alice/demo", "team/app"]);
    snapshot.inventory[4]["forked_from"] = json!(43);
    assert_eq!(snapshot.blocked(), ["invalid_fork"]);
    snapshot.inventory[4]["forked_from"] = json!(7);
    snapshot.accepted("chain.json");

    let mut snapshot = Snapshot::with_projects(1);
    let bob = json!({"kind": "namespace", "id": 4, "type": "user", "path": "bob", "owner_id": 9});
    snapshot.inventory.insert(0, bob);
    assert_eq!(snapshot.blocked(), ["duplicate_namespace_owner"]);
    for owner in [0, -9] {
        snapshot.inventory[0]["owner_id"] = json!(owner);
        assert_eq!(snapshot.blocked(), ["ambiguous_namespace"]);
    }
    snapshot.inventory[0]["owner_id"] = json!(10);
    snapshot.accepted("owners.json");
}

#[test]
fn blocks_a_manifest_that_other_commands_would_reject() {
    let mut snapshot = Snapshot::with_projects(1);
    let project = snapshot.inventory.last().unwrap().clone();
    for id in 100..9100 {
        let mut project = project.clone();
        project["id"] = json!(id);
        project["path"] = json!(format!("alice/project-{id}"));
        snapshot.inventory.push(project);
    }
    assert_eq!(snapshot.blocked(), ["manifest_too_large"]);
}

#[test]
fn accepts_identity_digests_only_as_the_schema_writes_them() {
    let mut snapshot = Snapshot::with_projects(1);
    let digest = sha256(b"40\n");
    for invalid in [digest.to_uppercase(), digest[1..].to_owned()] {
        let project = snapshot.inventory.last_mut().unwrap();
        project["relations"]["issues"]["identities_sha256"] = json!(invalid);
        assert_eq!(snapshot.blocked(), ["relation_not_reconcilable"]);
    }
}

#[test]
fn resolves_target_paths_for_names_the_target_rejects() {
    let mut snapshot = Snapshot::with_projects(5);
    // Only the top group is renamed. Its subgroup and projects follow.
    snapshot.inventory[1]["target_path"] = json!("crew");
    snapshot.inventory[3]["path"] = json!("alice/Demo.js");
    assert_eq!(snapshot.blocked(), ["invalid_path"]);
    snapshot.inventory[3]["target_path"] = json!("alice/demo-js");
    let (_, manifest) = snapshot.accepted("renamed.json");
    let manifest: Value = serde_json::from_slice(&manifest).unwrap();
    let targets = |kind: &str| -> Vec<Value> {
        let rows = manifest[kind].as_array().unwrap();
        rows.iter().map(|row| row["target_path"].clone()).collect()
    };
    assert_eq!(targets("namespaces"), ["alice", "crew", "crew/core"]);
    assert_eq!(
        targets("projects"),
        [
            "alice/demo-js",
            "crew/app",
            "crew/core/lib",
            "alice/app",
            "crew/core/app"
        ]
    );
    snapshot.inventory[3]["target_path"] = json!("alice/app");
    assert_eq!(snapshot.blocked(), ["duplicate_path"]);
}

#[test]
fn blocks_targets_outside_the_resolved_namespace() {
    let mut snapshot = Snapshot::with_projects(5);
    snapshot.inventory[1]["target_path"] = json!("crew");
    // The old name of the renamed group, somebody else's namespace and a missing subgroup.
    for target in ["team/app", "alice/tool", "crew/tools/app"] {
        snapshot.inventory[4]["target_path"] = json!(target);
        assert_eq!(snapshot.blocked(), ["target_outside_namespace"]);
    }
    snapshot.inventory[4]["target_path"] = json!("crew/tool");
    snapshot.accepted("project.json");

    snapshot.inventory[2]["target_path"] = json!("team/core");
    assert_eq!(snapshot.blocked(), ["target_outside_namespace"]);
    // The importer renames only the top group.
    snapshot.inventory[2]["target_path"] = json!("crew/base");
    assert_eq!(snapshot.blocked(), ["target_outside_namespace"]);
    snapshot.inventory[2]["target_path"] = json!("crew/core");
    snapshot.accepted("subgroup.json");
    snapshot.inventory[1]["target_path"] = json!("company/crew");
    snapshot.inventory[2]["target_path"] = json!("company/crew/core");
    snapshot.inventory[4]["target_path"] = json!("company/crew/tool");
    let mut codes = snapshot.blocked();
    codes.sort_unstable();
    assert_eq!(codes, ["invalid_path", "target_outside_namespace"]);
}

#[test]
fn personal_targets_must_be_valid_local_usernames() {
    let mut snapshot = Snapshot::with_projects(1);
    snapshot.inventory[0]["path"] = json!("alice.dev");
    snapshot.inventory[3]["path"] = json!("alice.dev/demo");
    assert_eq!(snapshot.blocked(), ["invalid_path"]);

    snapshot.inventory[0]["target_path"] = json!("alice");
    let (_, bytes) = snapshot.accepted("mapped.json");
    let manifest: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(manifest["projects"][0]["target_path"], "alice/demo");
}

#[test]
fn blocks_groups_that_the_importer_would_reject() {
    let mut snapshot = Snapshot::with_projects(5);
    for reserved in ["api", "assets", "health", "123"] {
        snapshot.inventory[1]["target_path"] = json!(reserved);
        assert_eq!(snapshot.blocked(), ["invalid_path"], "{reserved}");
    }
    // The names are reserved only at the top level.
    snapshot.inventory[1]["target_path"] = json!("crew");
    snapshot.inventory[2]["path"] = json!("team/api");
    for project in &mut snapshot.inventory[3..] {
        let path = project["path"].as_str().unwrap();
        project["path"] = json!(path.replace("team/core/", "team/api/"));
    }
    snapshot.accepted("nested.json");

    let mut snapshot = Snapshot::with_projects(5);
    for group in [1, 2] {
        snapshot.inventory[group]["owner_id"] = json!(9);
        assert_eq!(snapshot.blocked(), ["ambiguous_namespace"]);
        snapshot.inventory[group]
            .as_object_mut()
            .unwrap()
            .remove("owner_id");
    }
    snapshot.accepted("groups.json");
}

#[test]
fn never_repeats_secrets_or_names_in_the_summary() {
    let mut snapshot = Snapshot::with_projects(5);
    let (summary, _) = snapshot.accepted("names.json");
    let text = summary.to_string();
    for private in ["alice", "team", "ce-lab", "vault"] {
        assert!(!text.contains(private), "{private} in {text}");
    }

    let secret = "f5a1c0ffee5ec4e7";
    snapshot.capture["keys"][0]["reference"] = json!(secret);
    assert_eq!(snapshot.blocked(), ["invalid_key_reference"]);
    let details = fs::read_to_string(snapshot.root.path().join("blocked.json.details")).unwrap();
    assert!(!details.contains(secret));
    snapshot.capture["keys"] = json!([]);
    assert_eq!(snapshot.blocked(), ["missing_key_reference"]);
    snapshot.capture["keys"] = json!([{"name": "db_key_base", "value": secret}]);
    let result = snapshot.plan("value.json");
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(
        !result.status.success() && !stderr.contains(secret),
        "{stderr}"
    );
}

/// Every field of a manifest appears in the published schema, and every required field is written.
fn check_schema(schema: &Value, root: &Value, value: &Value, path: &str) {
    let schema = match schema["$ref"].as_str() {
        Some(reference) => root.pointer(reference.strip_prefix('#').unwrap()).unwrap(),
        None => schema,
    };
    match value {
        Value::Object(fields) => {
            for name in schema["required"].as_array().into_iter().flatten() {
                assert!(
                    fields.contains_key(name.as_str().unwrap()),
                    "{path}: {name}"
                );
            }
            for (name, field) in fields {
                let known = schema["properties"]
                    .get(name)
                    .or_else(|| schema.get("additionalProperties"))
                    .unwrap_or_else(|| panic!("{path}.{name} is missing from the schema"));
                check_schema(known, root, field, &format!("{path}.{name}"));
            }
        }
        Value::Array(items) => {
            for item in items {
                check_schema(&schema["items"], root, item, path);
            }
        }
        _ => {
            if let Some(allowed) = schema["enum"].as_array() {
                assert!(allowed.contains(value), "{path}: {value}");
            }
            if schema["pattern"] == "^[0-9a-f]{64}$" {
                let digest = value.as_str().unwrap();
                let valid = |byte: u8| matches!(byte, b'0'..=b'9' | b'a'..=b'f');
                assert!(digest.len() == 64 && digest.bytes().all(valid), "{path}");
            }
        }
    }
}

#[test]
fn manifest_follows_the_published_schema() {
    let schema: Value = serde_json::from_str(include_str!(
        "../../docs/schemas/migration-manifest-v1.schema.json"
    ))
    .unwrap();
    let mut snapshot = Snapshot::with_projects(5);
    snapshot.store("lfs", b"objects");
    let project = snapshot.inventory.last_mut().unwrap();
    project["records"]["lfs_objects"] = json!(1);
    project["stores"] = json!({"lfs": {"objects": 1, "bytes": 7}});
    project["relations"]["issues"]["accepted"] =
        json!([{"action": "skipped", "reason": "outside_source_project", "count": 1}]);
    project["unread_export_files"] = json!({"boards": 1});
    let (_, manifest) = snapshot.accepted("manifest.json");
    let manifest: Value = serde_json::from_slice(&manifest).unwrap();
    assert_eq!(manifest["findings"][0]["code"], json!("unread_export_file"));
    check_schema(&schema, &schema, &manifest, "manifest");

    // Readers tell "nothing to decide" from a manifest that does not say.
    let (summary, manifest) = Snapshot::with_projects(1).accepted("ready.json");
    let manifest: Value = serde_json::from_slice(&manifest).unwrap();
    assert_eq!(summary["status"], json!("ready"));
    assert_eq!(manifest["findings"], json!([]));
    check_schema(&schema, &schema, &manifest, "manifest");
}

impl Snapshot {
    // Re-approving edited JSON must not substitute for inspecting the frozen inputs.
    fn reject_edited(&self, manifest: &Value) -> String {
        let root = self.root.path();
        let content = manifest.to_string();
        fs::write(root.join("edited.json"), &content).unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_forge-server"))
            .current_dir(root)
            .env_remove("DATABASE_URL")
            .args([
                "run-migration",
                "--plan",
                "--manifest",
                "edited.json",
                "--snapshot",
                ".",
            ])
            .args(["--approved-sha256", &sha256(content.as_bytes())])
            .output()
            .unwrap();
        assert!(!output.status.success());
        String::from_utf8(output.stderr).unwrap()
    }

    fn check_stage_selection(&self, manifest: &Value, kind: &str) {
        let mut edited = manifest.clone();
        let support = &mut edited["projects"][0]["support"];
        assert_eq!(support[kind], "supported");
        support[kind] = json!("absent");
        let reason = format!("repository stage {kind}");
        assert!(self.reject_edited(&edited).contains(&reason));
        edited["projects"][0]["support"]
            .as_object_mut()
            .unwrap()
            .remove(kind);
        assert!(self.reject_edited(&edited).contains(&reason));
    }

    fn record(&mut self, kind: &str, path: &str) {
        let bytes = fs::read(self.root.path().join(path)).unwrap();
        let entry = self.entry(kind);
        entry["state"] = json!("captured");
        entry["captured_at"] = json!(FROZEN);
        entry["files"] = json!([{"path": path, "size": bytes.len(), "sha256": sha256(&bytes)}]);
    }

    fn git(&self, args: &[&str]) -> String {
        let mut git = Command::new("git");
        git.current_dir(self.root.path())
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .args([
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
            ]);
        String::from_utf8(crate::checked(git.args(args)))
            .unwrap()
            .trim()
            .to_owned()
    }
}

const BUNDLE: &str = "projects/42/project.bundle";

#[test]
#[ignore = "requires Git"]
fn checks_public_history_and_project_local_lfs_before_opening_a_target() {
    let mut snapshot = Snapshot::with_projects(1);
    let bytes = b"gitcrab-lfs";
    let oid = sha256(bytes);
    let object = format!("projects/42/lfs/{}/{}/{oid}", &oid[..2], &oid[2..4]);
    let root = snapshot.root.path().to_owned();
    fs::create_dir_all(root.join(&object).parent().unwrap()).unwrap();
    fs::write(root.join(&object), bytes).unwrap();
    snapshot.record("lfs", &object);
    snapshot.inventory[3]["records"] = json!({"lfs_objects": 1});
    snapshot.inventory[3]["stores"] = json!({"lfs": {"objects": 1, "bytes": bytes.len()}});
    snapshot.git(&["init", "-q", "-b", "trunk"]);
    let pointer = format!(
        "version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {}\n",
        bytes.len()
    );
    fs::write(root.join("asset"), pointer).unwrap();
    snapshot.git(&["add", "asset"]);
    snapshot.git(&["commit", "-qm", "LFS pointer"]);
    snapshot.git(&["tag", "-a", "v1", "-m", "annotated tag"]);
    snapshot.git(&["rm", "asset"]);
    snapshot.git(&["commit", "-qm", "Remove asset"]);
    snapshot.git(&["bundle", "create", "-q", BUNDLE, "--all"]);
    snapshot.record("gitaly", BUNDLE);
    let (_, bytes) = snapshot.accepted("manifest.json");
    let mut manifest: Value = serde_json::from_slice(&bytes).unwrap();
    let graph = &manifest["repositories"][0];
    assert_eq!(graph["storage"], "gitaly-1");
    assert_eq!(graph["source_project"], 42);
    assert_eq!(graph["kind"], "project");
    assert_eq!(graph["default_branch"], "trunk");
    assert_eq!(
        graph["refs"]["refs/tags/v1"],
        snapshot.git(&["rev-parse", "v1"])
    );
    assert_eq!(
        graph["refs"]["refs/heads/trunk"],
        snapshot.git(&["rev-parse", "HEAD"])
    );
    assert_eq!(graph["reachable_objects"], 6);
    assert_eq!(graph["lfs"][&oid], json!(11));

    snapshot.check_stage_selection(&manifest, "lfs_objects");
    manifest["repositories"][0]["default_branch"] = json!("main");
    assert!(
        snapshot
            .reject_edited(&manifest)
            .contains("repository graph")
    );
    manifest["repositories"] = json!([]);
    assert!(
        snapshot
            .reject_edited(&manifest)
            .contains("repository graph")
    );

    fs::write(root.join(&object), b"wrong bytes").unwrap();
    snapshot.record("lfs", &object);
    assert!(
        snapshot
            .blocked()
            .contains(&"repository_lfs_mismatch".into())
    );
    fs::remove_file(root.join(&object)).unwrap();
    assert!(snapshot.blocked().contains(&"missing_file".into()));
}

#[test]
#[ignore = "requires Git"]
fn rejects_incremental_private_and_unsupported_repository_bundles() {
    let mut snapshot = Snapshot::with_projects(1);
    fs::create_dir_all(snapshot.root.path().join("projects/42")).unwrap();
    snapshot.git(&["init", "-q", "-b", "main"]);
    snapshot.git(&["commit", "--allow-empty", "-qm", "Base"]);
    snapshot.git(&["commit", "--allow-empty", "-qm", "Review"]);
    snapshot.git(&["bundle", "create", "-q", BUNDLE, "HEAD", "main", "^HEAD~1"]);
    snapshot.record("gitaly", BUNDLE);
    assert!(snapshot.blocked().contains(&"incremental_bundle".into()));

    snapshot.git(&["update-ref", "refs/merge-requests/1/head", "HEAD"]);
    snapshot.git(&["update-ref", "refs/heads/main", "HEAD~1"]);
    snapshot.git(&["bundle", "create", "-q", BUNDLE, "--all"]);
    snapshot.record("gitaly", BUNDLE);
    assert!(
        snapshot
            .blocked()
            .contains(&"private_repository_refs".into())
    );

    fs::write(
        snapshot.root.path().join(BUNDLE),
        b"# v3 git bundle\n@object-format=sha256\n",
    )
    .unwrap();
    snapshot.record("gitaly", BUNDLE);
    assert!(
        snapshot
            .blocked()
            .contains(&"unsupported_repository_format".into())
    );

    fs::write(
        snapshot.root.path().join(BUNDLE),
        b"# v2 git bundle\n\nPACK",
    )
    .unwrap();
    snapshot.record("gitaly", BUNDLE);
    assert!(
        snapshot
            .blocked()
            .contains(&"invalid_repository_bundle".into())
    );
}

#[test]
#[ignore = "requires Git"]
fn binds_wiki_and_snippet_history_to_exported_project_ids() {
    let mut snapshot = Snapshot::with_projects(1);
    let root = snapshot.root.path().to_owned();
    fs::create_dir_all(root.join("projects/42/snippets")).unwrap();
    fs::create_dir_all(root.join("projects/42/tree")).unwrap();
    snapshot.inventory[3]["records"] = json!({"wiki": 1, "snippets": 1});
    snapshot.git(&["init", "-q", "-b", "main"]);
    fs::write(root.join("Home.md"), "A page").unwrap();
    snapshot.git(&["add", "Home.md"]);
    snapshot.git(&["commit", "-qm", "Page"]);
    snapshot.git(&["bundle", "create", "-q", BUNDLE, "--all"]);
    let wiki = "projects/42/project.wiki.bundle";
    let snippet = "projects/42/snippets/7.bundle";
    let feature = "projects/42/tree/project_feature.ndjson";
    let metadata = "projects/42/snippets.ndjson";
    let file = |path: &str| {
        let bytes = fs::read(root.join(path)).unwrap();
        json!({"path": path, "size": bytes.len(), "sha256": sha256(&bytes)})
    };
    fs::copy(root.join(BUNDLE), root.join(wiki)).unwrap();
    fs::copy(root.join(BUNDLE), root.join(snippet)).unwrap();
    snapshot.entry("gitaly")["files"] = json!([file(BUNDLE), file(wiki), file(snippet)]);
    let describe = |snapshot: &mut Snapshot, wiki_project: i64, snippet_id: i64| {
        fs::write(
            root.join(feature),
            json!({"project_id": wiki_project, "wiki_access_level": 10}).to_string(),
        )
        .unwrap();
        fs::write(
            root.join(metadata),
            json!({"id": snippet_id, "project_id": 42, "visibility": "private",
            "author_id": 9, "title": "Private", "created_at": FROZEN, "updated_at": FROZEN})
            .to_string(),
        )
        .unwrap();
        snapshot.entry("postgresql")["files"] = json!([file(feature), file(metadata)]);
    };
    describe(&mut snapshot, 42, 7);
    let (_, bytes) = snapshot.accepted("full.json");
    let manifest: Value = serde_json::from_slice(&bytes).unwrap();
    let graph = manifest["repositories"].as_array().unwrap();
    assert_eq!(graph.len(), 3);
    assert_eq!(graph[1]["kind"], "wiki");
    assert_eq!(graph[2]["kind"], "snippet");
    snapshot.check_stage_selection(&manifest, "wiki");
    snapshot.check_stage_selection(&manifest, "snippets");

    describe(&mut snapshot, 42, 8);
    assert!(
        snapshot
            .blocked()
            .contains(&"repository_metadata_mismatch".into())
    );
    describe(&mut snapshot, 43, 7);
    assert!(
        snapshot
            .blocked()
            .contains(&"repository_metadata_mismatch".into())
    );
    describe(&mut snapshot, 42, 7);
    snapshot.entry("gitaly")["files"] = json!([file(wiki), file(snippet)]);
    assert!(
        snapshot
            .blocked()
            .contains(&"missing_project_bundle".into())
    );
}

#[test]
fn file_inventory_binds_payload_project_storage_and_checkpoint() {
    let mut snapshot = Snapshot::with_projects(1);
    let root = snapshot.root.path().to_owned();
    fs::create_dir_all(root.join("projects/42/secure")).unwrap();
    snapshot.inventory[3]["records"] = json!({"secure_files": 1});
    snapshot.inventory[3]["stores"] = json!({"secure_files": {"objects": 1, "bytes": 6}});
    let name = "projects/42/secure/8.bin";
    fs::write(root.join(name), b"sample").unwrap();
    snapshot.record("secure_files", name);
    let index = "projects/42/file-inventory.json";
    let save = |snapshot: &mut Snapshot, id, backend, checksum| {
        let row = json!({
            "format_version": 1, "source_instance": "ce-lab", "project_id": 42,
            "capture_sha256": sha256(b"approved source"),
            "files": [{"project_id": id, "type": "secure_files", "id": 8, "owner": null,
                       "package_id": null, "visibility": "protected", "size": 6, "sha256": checksum,
                       "backend": backend, "path_sha256": sha256(name.as_bytes())}]
        });
        fs::write(root.join(index), row.to_string()).unwrap();
        snapshot.record("postgresql", index);
    };
    save(&mut snapshot, 42, "secure_files-1", sha256(b"sample"));
    snapshot.accepted("files.json");
    for (id, backend, checksum) in [
        (43, "secure_files-1", sha256(b"sample")),
        (42, "other", sha256(b"sample")),
        (42, "secure_files-1", sha256(b"damage")),
    ] {
        save(&mut snapshot, id, backend, checksum);
        assert!(
            snapshot
                .blocked()
                .contains(&"file_inventory_mismatch".into())
        );
    }
}
