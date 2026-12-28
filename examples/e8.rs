//! Recompute the E8 verdict from the paired client rows and transfer evidence.
#[path = "e7/report.rs"]
#[allow(dead_code)] // E7 also has a file-based CLI for the original endpoint switch.
mod e7;
#[path = "e8/inventory.rs"]
mod inventory;
#[path = "e8/probe/mod.rs"]
mod probe;

use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{env, fs, process::ExitCode, time::Duration};

const SIDES: [&str; 2] = ["ce", "forge"];
const WINDOWS: [&str; 2] = ["idle", "load"];
const RESOURCES: [&str; 7] = [
    "cpu_ms",
    "mean_pss_bytes",
    "peak_pss_bytes",
    "disk_read_bytes",
    "disk_write_bytes",
    "tcp_rx_bytes",
    "tcp_tx_bytes",
];

fn measured(row: &Value) -> bool {
    row["ok"] == true && row["timeout"] != true && row["ms"].as_f64().is_some_and(|ms| ms > 0.)
}

// A partially successful series has no comparable throughput. Keep its failure counts.
fn stage(raw: &Value, phase: &str, label: &str, failures: &mut Vec<String>) -> Value {
    let rows = raw.as_array().map_or(&[][..], Vec::as_slice);
    let mut stats = json!({});
    let mut seen = 0;
    for &(_, ops, warm, load) in e7::WORKLOADS {
        let expected = if phase == "load" { load } else { warm };
        for &op in ops {
            let series: Vec<_> = rows.iter().filter(|v| v["op"] == op).cloned().collect();
            let n = series.len();
            seen += n;
            let errors = series.iter().filter(|r| !measured(r)).count();
            let timeouts = series.iter().filter(|r| r["timeout"] == true).count();
            let metrics = || -> Result<Value> {
                ensure!(
                    n == expected && errors == 0,
                    "expected {expected}, got {n} with {errors} errors"
                );
                let mut m = e7::metrics(&series, op)?;
                ensure!(e7::number(&m, "ops_per_second")? > 0.);
                m["timeouts"] = json!(timeouts);
                Ok(m)
            };
            stats[op] = metrics().unwrap_or_else(|e| {
                failures.push(format!("{label}.{phase}.{op}: {e}"));
                json!({"n":n,"errors":errors,"timeouts":timeouts,"valid":false})
            });
        }
    }
    if rows.len() != seen {
        failures.push(format!("{label}.{phase}: unknown operation"));
    }
    stats
}

fn registry_skew(raw: &Value) -> Result<Value> {
    let rows = |side: &str| -> Result<Vec<&Value>> {
        Ok(raw[side]["load"]
            .as_array()
            .context("missing load")?
            .iter()
            .filter(|r| {
                r["op"]
                    .as_str()
                    .is_some_and(|op| op.starts_with("registry."))
            })
            .collect())
    };
    let (a, b) = (rows("ce")?, rows("forge")?);
    ensure!(
        !a.is_empty() && a.len() == b.len(),
        "unpaired registry samples"
    );
    let mut skew = vec![];
    for (x, y) in a.into_iter().zip(b) {
        ensure!(
            x["op"] == y["op"] && x["bytes"] == y["bytes"] && x["bytes"].as_u64().unwrap_or(0) > 0,
            "registry order or payload size differs"
        );
        skew.push((e7::number(x, "start_us")? - e7::number(y, "start_us")?).abs() / 1000.);
    }
    Ok(e7::percentiles(&mut skew))
}

// The last snapshot follows a separate barrier. Only the preceding polls
// must cover every full second, with an optional poll in the partial second.
fn check_polls(row: &Value, window: &str, side: &str) -> Result<()> {
    let periodic = row["periodic_ms"].as_u64().unwrap_or(0);
    ensure!(
        periodic > 0 && row["elapsed_ms"].as_u64().is_some_and(|end| periodic < end),
        "{window}.{side} invalid periodic_ms"
    );
    ensure!(
        window != "idle" || periodic >= 60_000,
        "{window}.{side} process polling shorter than 60 seconds"
    );
    let offsets = row["periodic_offsets_ms"]
        .as_array()
        .filter(|items| !items.is_empty())
        .with_context(|| format!("{window}.{side} missing or invalid periodic_offsets_ms"))?;
    let polls = offsets.len() as u64;
    ensure!(
        row["samples"].as_u64() == Some(polls + 1),
        "{window}.{side} sample count disagrees with periodic_offsets_ms"
    );
    ensure!(
        polls >= periodic / 1000,
        "{window}.{side} missing process sampling slots"
    );
    for (slot, offset) in offsets.iter().enumerate() {
        ensure!(
            offset
                .as_u64()
                .is_some_and(|ms| ms <= periodic && ms / 1000 == slot as u64),
            "{window}.{side} invalid process sampling slot {slot}"
        );
    }
    Ok(())
}

fn check_load_window(round: &Value) -> Result<()> {
    // Both clients finish each family before the next starts. API active_ms
    // already counts the shared wall time once per concurrency level.
    // Restore nanoseconds before adding fractional milliseconds as in E7.
    let mut active_ns = 0;
    for &(_, ops, ..) in e7::WORKLOADS {
        let duration_ns = |side: &str| {
            ops.iter()
                .map(|&op| {
                    let ms = e7::number(&round["load"][side][op], "active_ms")?;
                    Ok(Duration::try_from_secs_f64(ms / 1000.)?.as_nanos())
                })
                .sum::<Result<u128>>()
        };
        active_ns += duration_ns("ce")?.max(duration_ns("forge")?);
    }
    // E7 truncates the entire pre-barrier interval to milliseconds.
    let minimum = active_ns / 1_000_000;
    for side in SIDES {
        let periodic = round["resources"]["load"][side]["periodic_ms"].as_u64();
        ensure!(
            minimum > 0 && periodic.is_some_and(|ms| u128::from(ms) >= minimum),
            "load.{side} process polling shorter than timed work"
        );
    }
    Ok(())
}

fn resources(data: &mut Value) -> Result<Vec<String>> {
    ensure!(data.is_object(), "missing resource windows");
    let mut misses = vec![];
    for window in WINDOWS {
        let pair = &mut data[window];
        ensure!(
            e7::windows_match(&pair["ce"], &pair["forge"]),
            "{window} has inconsistent measurement windows"
        );
        for side in SIDES {
            ensure!(pair[side].is_object(), "missing {window}.{side}");
            let row = &mut pair[side];
            let services: &[&str] = if side == "ce" {
                &[
                    "ce-postgresql",
                    "ce-gitaly",
                    "ce-puma",
                    "ce-sidekiq",
                    "runner",
                    "proxy",
                    "registry",
                ]
            } else {
                &["forge", "postgres", "runner", "proxy", "registry"]
            };
            check_polls(row, window, side)?;
            ensure!(
                services.iter().all(|&s| RESOURCES
                    .iter()
                    .all(|&key| row["services"][s][key].is_u64())),
                "{window}.{side} incomplete service sampling"
            );
            let total = &mut row["total"];
            for key in RESOURCES {
                ensure!(
                    total[key].is_u64(),
                    "missing or invalid {window}.{side}.{key}"
                );
            }
            ensure!(
                e7::number(total, "mean_pss_bytes")? > 0.
                    && e7::number(total, "peak_pss_bytes")? >= e7::number(total, "mean_pss_bytes")?,
                "{window}.{side} inconsistent PSS"
            );
            total["cpu_seconds"] = json!(e7::number(total, "cpu_ms")? / 1000.);
        }
        for key in ["cpu_ms", "mean_pss_bytes", "peak_pss_bytes"] {
            if pair["forge"]["total"][key].as_u64() > pair["ce"]["total"][key].as_u64() {
                misses.push(format!("{window}.{key}"));
            }
        }
    }
    Ok(misses)
}

fn digest(v: &Value, len: usize) -> bool {
    v.as_str()
        .is_some_and(|s| s.len() == len && s.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn valid_state(name: &str, s: &Value) -> bool {
    match name {
        "git" => {
            digest(&s["main"], 40)
                && digest(&s["refs"], 64)
                && s["branches"] == 32
                && s["reporter"] == "read-only"
                && s["developer"] == "write"
                && s["outsider"] == "denied"
        }
        "api" => digest(&s["head"], 40) && s["verified"] == 20 && s["outsider"] == 404,
        "ci" => {
            digest(&s["sha"], 40)
                && s["status"] == "success"
                && s["artifact_verified"] == true
                && s["jobs"] == json!(["producer", "consumer"])
                && s["outsider"] == 404
        }
        "registry" => {
            s["first_release_verified"] == true
                && ["manifest", "file"].iter().all(|&k| {
                    s[k].as_str()
                        .and_then(|d| d.strip_prefix("sha256:"))
                        .is_some_and(|d| d.len() == 64 && d.bytes().all(|v| v.is_ascii_hexdigit()))
                })
                && s["reporter_publish"] == json!({"generic":403,"oci":401})
                && s["outsider_read"] == json!({"generic":404,"oci":401})
        }
        "ui" => {
            s["title"].as_str().is_some_and(|s| !s.is_empty())
                && s["state"] == "opened"
                && s["description"] == "Review **release**"
                && s["outsider"] == 404
        }
        _ => false,
    }
}

// Global IDs and artifact bytes include server-assigned pipeline numbers.
// Check each side's own links before comparing the portable observations.
fn manifest(s: &Value) -> bool {
    let m = &s["marker"];
    let p = &s["pipelines"];
    // Two warm-ups and 20 timed pipelines use increasing global IDs. Gaps are valid.
    let full_series = p["first"]
        .as_i64()
        .zip(p["last"].as_i64())
        .is_some_and(|(first, last)| first > 0 && last.saturating_sub(first) >= 21);
    let distinct = |ids: &[&Value]| {
        let unique = ids
            .iter()
            .filter_map(|v| v.as_u64().filter(|&n| n > 0))
            .collect::<std::collections::BTreeSet<_>>();
        unique.len() == ids.len()
    };
    s["origin"].as_str().is_some_and(|s| !s.is_empty())
        && distinct(&[
            &s["projects"]["git"],
            &s["projects"]["registry"],
            &s["projects"]["ci"],
            &s["projects"]["ui"],
        ])
        && distinct(&[&s["work_item"], &m["iid"], &m["deleted"]])
        && full_series
        && s["events"]
            .as_u64()
            .is_some_and(|n| n >= 44 && n.is_multiple_of(2))
        && m["id"].as_u64().is_some_and(|id| id > 0)
        && m["project_id"] == s["projects"]["ui"]
        && m["retried"] == true
        && m["outsider"] == 404
        && digest(&p["last_artifact_sha256"], 64)
}

fn round(input: &Value, failures: &mut Vec<String>) -> (Value, Value) {
    if input.is_null() {
        failures.push("round skipped".into());
        return (Value::Null, json!({"passed":false,"skipped":true}));
    }
    let raw = &input["raw"];
    let mut out = json!({"resources":input["resources"], "state":input["state"]});
    if let Some(comparison) = input.get("ui_comparison") {
        out["ui_comparison"] = comparison.clone();
        let pixels = &comparison["raw"];
        if pixels["ce_sha256"] != input["state"]["ce"]["capture"]["pixels_sha256"]
            || pixels["forge_sha256"] != input["state"]["forge"]["capture"]["pixels_sha256"]
            || pixels["different_pixels"].as_u64().is_none_or(|n| {
                n > 1450 * 940 || (n == 0) != (pixels["ce_sha256"] == pixels["forge_sha256"])
            })
        {
            failures.push("inconsistent UI comparison".into());
        }
    }
    for side in SIDES {
        for phase in ["warm", "load"] {
            out[phase][side] = stage(&raw[side][phase], phase, side, failures);
        }
    }
    match registry_skew(raw) {
        Ok(v) => out["registry_start_skew"] = v,
        Err(e) => failures.push(e.to_string()),
    }
    let state = &out["state"];
    if !paired_manifest(state) {
        failures.push("invalid project, origin, event or pipeline manifest".into());
    }
    for &(name, ..) in e7::WORKLOADS {
        let a = &state["ce"][name];
        if !valid_state(name, a) || a != &state["forge"][name] {
            failures.push(format!("missing, invalid or divergent {name} state"));
        }
    }
    if state["ce"]["api"]["head"] != state["ce"]["git"]["main"] {
        failures.push("API HEAD differs from Git".into());
    }
    let mut misses = vec![];
    for check in [
        e7::budget(&out["load"]["ce"], &out["load"]["forge"]),
        resources(&mut out["resources"]).and_then(|misses| {
            check_load_window(&out)?;
            Ok(misses)
        }),
    ] {
        match check {
            Ok(m) => misses.extend(m),
            Err(e) => failures.push(format!("incomplete measurements: {e}")),
        }
    }
    let budget = json!({"passed":misses.is_empty() && failures.is_empty(),"misses":misses});
    failures.extend(misses.iter().map(|m| format!("budget {m}")));
    (out, budget)
}

// tools/e8/project.sh runs after timing. A semantic probe cannot certify the full feature.
fn page_chunks(page: &str) -> Value {
    let catalog: Value =
        serde_json::from_str(include_str!("../src/stock_ce_assets/ce-19.6.2.json")).unwrap();
    let chunks = &catalog["page_entries"][page];
    assert!(chunks.as_array().is_some_and(|v| !v.is_empty()));
    chunks.clone()
}

fn delivery_observations(round: &str) -> Value {
    let tag = if round == "A" { "v1" } else { "v2" };
    json!({
        "release_notes": {
            "tag": tag, "descriptions": [format!("E8 notes {round}"), "First"], "deniedUnchanged": true
        },
        "release_links": {
            "tag": tag, "types": ["other", "package"], "deniedUnchanged": true, "deleted": true
        },
        "release_download": {
            "tag": tag, "directUrlMatches": true, "deleted": true,
            // SHA-256 of the first 8 KiB of the SHAKE256 stream in tools/e7/git.sh.
            "fileSha256": "d7bbf18f2b563e14d15c20a2f8c2729800ff3acea5c3323e75bfbc8f12b6023a"
        },
        "environment_lifecycle": {
            "name": if round == "A" { "e8-check-a" } else { "e8-check-b" },
            "states": ["available", "stopped"], "deniedUnchanged": true,
            "stopRetryUnchanged": true, "deleted": true
        }
    })
}

fn pages_observations(round: &str) -> Value {
    json!({
        "pages_policy": {
            "round": round, "levels": ["private", "disabled", "private"], "deniedUnchanged": true
        },
        "pages_settings": {
            "round": round, "unique": [true, false, true], "urlRestored": true,
            "deployments": 0, "deniedUnchanged": true
        }
    })
}

fn issue_observations(kind: &str, round: &str) -> Value {
    match kind {
        "issue_notes" => json!({"body":format!("Check {round} edited"), "remaining":0}),
        "issue_discussions" => {
            json!({"bodies":[format!("Check {round}"),format!("Check {round} reply")], "remaining":0})
        }
        "issue_reactions" => json!({"name":"rocket", "remaining":0}),
        "issue_labels" => json!({"name":format!("e8-{round}-edited"), "remaining":0}),
        "issue_todos" => json!({"done":2, "remaining":0}),
        "graphql_notes" => json!({"clients":["mcp","work_item"], "remaining":0}),
        "graphql_reactions" => json!({"toggled":[true,false], "remaining":0}),
        "graphql_saved_views" => json!({
            "denials":["workItemSavedViewCreate", "workItemSavedViewUpdate",
                "workItemSavedViewUnsubscribe", "workItemSavedViewSubscribe", "workItemSavedViewDelete"],
            "subscriptions":[true,false,true], "remaining":0
        }),
        _ => panic!("unregistered temporary issue scenario {kind}"),
    }
}

fn schedule_observations(round: &str) -> Value {
    json!({
        "ref": if round == "A" { "refs/heads/feature-06" } else { "refs/heads/feature-07" },
        "variableTypes": ["env_var", "file"],
        "pipelineCounts": [0, 0],
        "deniedMutations": [
            "pipelineScheduleCreate", "pipelineScheduleUpdate",
            "pipelineScheduleTakeOwnership", "pipelineScheduleDelete"
        ]
    })
}

fn personal_snippets(round: &str) -> Value {
    json!({
        "round": round, "clients": ["REST", "GraphQL"],
        "privateBytesUnchanged": true, "deleted": 2
    })
}

fn supplemental(rounds: &Value, checks: &Value, failures: &mut Vec<String>) -> Value {
    let mut result = json!({"client":"tools/e8/project.sh","contracts":checks});
    for key in ["A", "B"] {
        let state = &rounds[key]["state"];
        let a = &state["ce"]["supplemental"];
        let b = &state["forge"]["supplemental"];
        let absent = [a, b, &state["ce"]["capture"], &state["forge"]["capture"]]
            .iter()
            .all(|v| v.is_null() || v.as_object().is_some_and(|o| o.is_empty()));
        if absent && !rounds[key].is_null() {
            failures.push(format!(
                "{key}: missing supplemental checks and browser capture"
            ));
        }
        let mut record = |name: &str, valid: bool| {
            result[key][name] = json!(if absent {
                "skipped"
            } else if name == "pages_settings"
                && [a, b].iter().all(|side| {
                    let check = &side[name];
                    check["passed"] == false
                        && check["unavailable"] == "owner_get_404"
                        && check["statuses"] == json!([200, 404])
                })
            {
                failures.push(format!(
                    "{key}: Pages API unavailable to both project owners"
                ));
                "skipped"
            } else if valid {
                "covered"
            } else {
                failures.push(format!("{key}: failed supplemental check {name}"));
                "failed"
            });
        };
        let capture = &state["ce"]["capture"];
        record(
            "capture",
            capture == &state["forge"]["capture"]
                && capture["width"] == 1450
                && capture["height"] == 940
                && digest(&capture["pixels_sha256"], 64),
        );
        let delivery = delivery_observations(key);
        let pages = pages_observations(key);
        for (name, contract) in checks.as_object().unwrap() {
            let evidence = &a[name];
            let valid = evidence["statuses"] == contract["http"]
                && match name.as_str() {
                    name if contract["disposable"] == true => {
                        evidence["kind"] == name
                            && evidence["round"] == key
                            && evidence["observed"] == issue_observations(name, key)
                            && evidence["iid"].as_u64().is_some_and(|iid| {
                                iid > 0
                                    && SIDES.iter().all(|&s| {
                                        let deleted = if key == "A" {
                                            &state[s]["marker"]["deleted"]
                                        } else {
                                            &state[s]["new_deleted_iid"]
                                        };
                                        deleted.as_u64() == Some(iid)
                                    })
                            })
                    }
                    "credential_revocation" => {
                        [
                            "sshReadDenied",
                            "sshWriteDenied",
                            "keysRestored",
                            "refsUnchanged",
                        ]
                        .iter()
                        .all(|&field| evidence[field] == true)
                            && digest(&evidence["refs"], 64)
                            && SIDES
                                .iter()
                                .all(|&s| evidence["refs"] == state[s]["git"]["refs"])
                    }
                    "standalone_profile" => {
                        evidence["bioUpdatedAndRestored"] == true
                            && evidence["chunks"]
                                == page_chunks("pages.user_settings.profiles.show")
                    }
                    "standalone_push" => {
                        let (branch, iid) = if key == "A" {
                            ("e8-proof-a", 2)
                        } else {
                            ("e8-proof-b", 24)
                        };
                        evidence["source"] == "push"
                            && evidence["branch"] == branch
                            && evidence["iid"] == iid
                            && evidence["deliveries"] == 1
                            && digest(&evidence["sha"], 40)
                            && SIDES
                                .iter()
                                .all(|&s| evidence["sha"] == state[s]["ci"]["sha"])
                    }
                    "project_transfer" => {
                        evidence["round"] == key
                            && evidence["deniedUnchanged"] == true
                            && evidence["history"] == json!(["personal", "group", "deleted"])
                    }
                    "group_labels" | "project_milestones" | "group_milestones" => {
                        evidence["kind"] == name.as_str()
                            && evidence["edited"] == format!("E8-planning-{key}-edited")
                            && evidence["deniedUnchanged"] == true
                            && evidence["remaining"] == 0
                    }
                    "project_share" => {
                        evidence["round"] == key
                            && evidence["groupLevel"] == 30
                            && evidence["cap"] == 20
                            && evidence["canPush"] == false
                            && evidence["duplicateRejected"] == true
                            && evidence["deniedUnchanged"] == true
                            && evidence["revoked"] == true
                    }
                    "ci_group_variables" | "ci_project_variables" | "ci_project_triggers" => {
                        evidence["kind"] == name.as_str()
                            && evidence["round"] == key
                            && evidence["deniedUnchanged"] == true
                            && evidence["updated"] == true
                            && evidence["deleted"] == true
                            && (name != "ci_project_triggers" || evidence["tokenUnchanged"] == true)
                    }
                    "standalone_readme" => {
                        evidence["sourceAndRendered"] == true
                            && evidence["treeHintRetryUnchanged"] == true
                            && evidence["chunks"] == page_chunks("pages.projects.blob.show")
                    }
                    "ci_schedules" => evidence["observed"] == schedule_observations(key),
                    "personal_snippets" => evidence["observed"] == personal_snippets(key),
                    _ if delivery.get(name).is_some() => evidence["observed"] == delivery[name],
                    _ if pages.get(name).is_some() => {
                        evidence["unavailable"].is_null() && evidence["observed"] == pages[name]
                    }
                    "standalone_access" => {
                        evidence["privateProjectHidden"] == true
                            && evidence["manifestRequiresAuth"] == true
                            && evidence["manifestTag"].is_string()
                            && SIDES
                                .iter()
                                .all(|&s| evidence["manifestTag"] == state[s]["registry"]["tag"])
                    }
                    _ => true,
                };
            record(
                name,
                a[name] == b[name] && a[name]["passed"] == true && valid,
            );
        }
    }
    result
}

// Compare the same operation only. A positive delta means the right side is higher.
fn delta(a: &Value, left: &str, b: &Value, right: &str) -> Value {
    let mut out = json!({});
    let mut compare = |path: &str, x: &Value, y: &Value, fields: &[&str]| {
        for &key in fields {
            if let (Some(x), Some(y)) = (x[key].as_f64(), y[key].as_f64()) {
                out[path][key] = json!(y - x);
            }
        }
    };
    for &(_, ops, ..) in e7::WORKLOADS {
        for &op in ops {
            let (x, y) = (&a["load"][left][op], &b["load"][right][op]);
            compare(op, x, y, &["p50_ms", "p95_ms", "p99_ms", "ops_per_second"]);
            if op == "ci.pipeline" {
                compare(
                    "ci.queue",
                    &x["queue_ms"],
                    &y["queue_ms"],
                    &["p50_ms", "p95_ms", "p99_ms"],
                );
            }
        }
    }
    for window in WINDOWS {
        compare(
            window,
            &a["resources"][window][left]["total"],
            &b["resources"][window][right]["total"],
            &RESOURCES,
        );
    }
    out
}

const TRANSFERS: [(&str, &str); 2] = [("ce", "forge"), ("forge", "ce")];
const STORES: [&str; 12] = [
    "git",
    "access",
    "issues",
    "projects",
    "lfs",
    "uploads",
    "registry",
    "packages",
    "ci",
    "queues",
    "credentials",
    "relations",
];
const READS: [&str; 16] = [
    "delivery",
    "projects",
    "issues",
    "wiki",
    "snippets",
    "boards",
    "merge_request",
    "release",
    "membership",
    "protected_ref",
    "environment",
    "ci_schedules",
    "lfs",
    "ci_settings",
    "notifications",
    "integration",
];

// Use the very same checks before allowing the first write and when replaying
// the evidence offline. A successful SQL restore only proves the database copy.
fn preflight(input: &Value, src: &str, dst: &str) -> Result<&'static str> {
    let transfer = &input["exchange"][format!("{src}_to_{dst}")];
    let direct = transfer["direct"]["passed"]
        .as_bool()
        .context("missing direct verdict")?;
    let converted = transfer["converted"]["passed"]
        .as_bool()
        .context("missing conversion verdict")?;
    ensure!(direct || converted, "blocked");
    ensure!(direct != converted, "ambiguous transfer mode");
    let meta = &input["environment"];
    let resume = &input["exchange"]["resume"];
    ensure!(
        digest(&meta["forge"]["revision"], 40)
            && digest(&meta["forge"]["sha256"], 64)
            && resume["forge_revision"] == meta["forge"]["revision"]
            && resume["forge_sha256"] == meta["forge"]["sha256"],
        "round B used a different or unverified Forge build"
    );
    // Older converted reports may omit both driver revisions.
    if direct || meta.get("driver_revision").is_some() || resume.get("driver_revision").is_some() {
        ensure!(
            digest(&meta["driver_revision"], 40)
                && resume["driver_revision"] == meta["driver_revision"],
            "round B used a different or unverified driver revision"
        );
    }
    let proof = &transfer["proof"];
    let a = &input["rounds"]["A"]["state"];
    let source = &a[src]["origin"];
    ensure!(
        source.as_str().is_some_and(|s| !s.is_empty())
            && source != &a[dst]["origin"]
            && source == &proof["expected"]
            && source == &proof["observed"],
        "wrong or unchanged database origin"
    );
    for key in ["manifest_equal", "restarted", "original_isolated"] {
        ensure!(proof[key] == true, "missing or failed {key}");
    }
    ensure!(
        manifest(&a[src]) && a[src]["events"] == 44,
        "incomplete source manifest"
    );
    let copy = &transfer["direct"];
    if direct {
        ensure!(
            copy.get("compatible").is_none_or(|value| value == true)
                && !matches!(
                    copy["startup"].as_str(),
                    Some("blocked before SQLx migration" | "blocked before Rails boot")
                )
                && ["error", "sqlstate"]
                    .iter()
                    .all(|&key| copy[key].is_null() || copy[key] == ""),
            "direct success conflicts with startup diagnostics"
        );
        ensure!(
            proof["projects"] == a[src]["projects"]
                && ["id", "iid", "project_id"]
                    .iter()
                    .all(|&key| proof["marker"][key] == a[src]["marker"][key]),
            "missing or changed project or marker IDs before direct replay"
        );
        let ids = &a[src]["namespace_ids"];
        ensure!(
            ["owner", "pending_group"]
                .iter()
                .all(|&key| ids[key].as_i64().is_some_and(|id| id > 0))
                && ids["owner"] != ids["pending_group"]
                && proof["namespace_ids"] == *ids,
            "missing or changed namespace IDs before direct replay"
        );
    }
    let hash = &copy["source_sha256"];
    ensure!(
        copy["projects"] == 4
            && digest(hash, 64)
            && copy["restore"] == "passed"
            && copy["origins"] == json!([source]),
        "unverified SQL copy or incorrect origin"
    );
    let other = &input["exchange"][format!("{dst}_to_{src}")]["direct"]["source_sha256"];
    ensure!(
        hash.as_str()
            .zip(other.as_str())
            .is_some_and(|(a, b)| !a.eq_ignore_ascii_case(b)),
        "one SQL dump cannot verify both origins"
    );
    if converted {
        let report = &transfer["converted"];
        ensure!(
            report["version"] == 1
                && report["source_sha256"] == *hash
                && report["origin"] == *source,
            "conversion belongs to a different checkpoint"
        );
        ensure!(
            report["complete"] == true && report["single_checkpoint"] == true,
            "incomplete conversion or supplemental recovery"
        );
        for key in STORES {
            ensure!(
                report["checks"][key] == true,
                "failed conversion check {key}"
            );
        }
    }
    for key in READS {
        ensure!(proof["reads"][key] == true, "failed restored read {key}");
    }
    ensure!(
        proof["client_verified"] == true,
        "unverified Git, artifact or package reads"
    );
    Ok(if direct { "direct" } else { "converted" })
}

fn transfer(input: &Value, src: &str, dst: &str) -> Result<&'static str> {
    let mode = preflight(input, src, dst)?;
    let a = &input["rounds"]["A"]["state"];
    let b = &input["rounds"]["B"]["state"];
    ensure!(
        a[src]["origin"] == b[dst]["origin"],
        "round B lost the inherited origin"
    );
    // A direct restore has no converter to remap the source IDs.
    if mode == "direct" {
        ensure!(
            a[src]["namespace_ids"] == b[dst]["namespace_ids"],
            "direct replay changed the owner or pending group namespace ID"
        );
        ensure!(
            a[src]["projects"] == b[dst]["projects"]
                && a[src]["work_item"] == b[dst]["work_item"]
                && ["id", "iid", "deleted"]
                    .iter()
                    .all(|&key| a[src]["marker"][key] == b[dst]["marker"][key]),
            "direct restore changed a project or issue ID"
        );
    }
    ensure!(
        b[dst]["durable_edit"] == true && b[dst]["durable_delete"] == true,
        "inherited modification or deletion missing after restart"
    );
    ensure!(
        b[dst]["delivery_count"] == 1
            && b[dst]["new_deleted_iid"]
                .as_u64()
                .zip(a[src]["marker"]["deleted"].as_u64())
                .is_some_and(|(fresh, inherited)| fresh > inherited),
        "missing or duplicate delivery, or reused issue IID"
    );
    // The marker alone cannot prove that B ran against the inherited work item,
    // Git refs and packages. Compare the output of the second workload as well.
    ensure!(
        [&a[src], &b[dst]].iter().all(|s| manifest(s)
            && e7::WORKLOADS
                .iter()
                .all(|&(name, ..)| valid_state(name, &s[name]))),
        "missing or invalid source or target objects"
    );
    // Both converters preserve pipeline IDs. The B client submits against
    // the inherited commit and starts after the source's last pipeline.
    ensure!(
        a[src]["ci"]["sha"] == b[dst]["ci"]["sha"]
            && a[src]["pipelines"]["last"]
                .as_i64()
                .zip(b[dst]["pipelines"]["first"].as_i64())
                .is_some_and(|(last, first)| first > last),
        "round B did not continue the inherited CI history"
    );
    ensure!(
        a[src]["events"] == 44
            && b[dst]["events"] == 88
            && a[src]["git"]["main"] == b[dst]["git"]["main"]
            && a[src]["git"]["refs"] != b[dst]["git"]["refs"]
            && a[src]["registry"]["tag"] != b[dst]["registry"]["tag"]
            && a[src]["registry"]["file"] != b[dst]["registry"]["file"],
        "missing event history or unchanged Git and registry state"
    );
    Ok(mode)
}

fn admission(input: &Value) -> Value {
    let mut failures = Vec::new();
    for (src, dst) in TRANSFERS {
        if let Err(e) = preflight(input, src, dst) {
            failures.push(format!("{src}_to_{dst}: {e}"));
        }
    }
    json!({"run_id": input["run_id"], "passed":failures.is_empty(),"failures":failures})
}

fn paired_manifest(state: &Value) -> bool {
    state["ce"]["origin"] != state["forge"]["origin"]
        && state["ce"]["events"] == state["forge"]["events"]
        && SIDES.iter().all(|&s| manifest(&state[s]))
}

fn browser_case(id: &str, spec: &Value) -> (Value, Value) {
    let role = if spec.is_string() {
        spec
    } else {
        &spec["role"]
    };
    let mut expected = json!({"role":role, "status":200, "matched":true, "hidden":true});
    if id == "errors/denied" {
        expected["status"] = json!(404);
    }
    let roles = if role == "anonymous" {
        expected["session"] = json!(401);
        json!([role])
    } else if role == "self" || role == "member" {
        expected["anonymous"] = json!(if id == "personal/help" { 200 } else { 302 });
        json!([role, "anonymous"])
    } else {
        expected["outsider"] = json!(404);
        json!([role, "outsider"])
    };
    if let Some(renderer) = spec.get("renderer") {
        expected["renderer"] = renderer.clone();
    }
    (roles, expected)
}

// A stock operation can select a project or a group. Require every applicable
// branch before counting the document once in the inventory.
type PlanningDocuments =
    std::collections::BTreeMap<&'static str, (&'static str, &'static str, Vec<&'static str>)>;

fn planning_documents() -> PlanningDocuments {
    serde_json::from_str(include_str!("../tools/e8/planning-queries.json")).unwrap()
}

fn planning_result(hash: &str) -> Value {
    json!({"document_sha256":hash,"role":"owner","status":200,"outsider":200,
        "matched":true,"outsider_matched":true})
}

// Each status needs an executable case with both a measured request and verified state.
// A successful subset never stands in for the remaining CE contracts.
fn coverage(rounds: &Value, failures: &mut Vec<String>) -> Value {
    let mut definitions: Value =
        serde_json::from_str(include_str!("../tools/e8/coverage.json")).unwrap();
    let extra = supplemental(rounds, &definitions["supplemental"], failures);
    let mut cases = definitions["scenarios"].take();
    for key in ["A", "B"] {
        let r = &rounds[key];
        cases["marker"][key] = json!(if r.is_null() {
            "skipped"
        } else if paired_manifest(&r["state"])
            && (key == "A"
                || SIDES.iter().all(|side| {
                    let item = &r["state"][*side];
                    item["new_deleted_iid"]
                        .as_u64()
                        .zip(item["marker"]["deleted"].as_u64())
                        .is_some_and(|(next, prior)| next > prior)
                }))
        {
            "covered"
        } else {
            "failed"
        });
    }
    for &(name, ops, ..) in e7::WORKLOADS {
        cases[name]["operations"] = json!(ops);
        for key in ["A", "B"] {
            let r = &rounds[key];
            let state = &r["state"];
            let passed = valid_state(name, &state["ce"][name])
                && state["ce"][name] == state["forge"][name]
                && SIDES.iter().all(|&s| {
                    ops.iter()
                        .all(|&op| r["load"][s][op]["ops_per_second"].is_number())
                });
            cases[name][key] = json!(if r.is_null() {
                "skipped"
            } else if passed {
                "covered"
            } else {
                "failed"
            });
        }
    }

    // Every extra read has its own verdict. Missing evidence cannot be inferred
    // from a neighboring operation or from a successful timed workload.
    for (route, role) in probe::catalog().as_object().unwrap() {
        let mappings = &mut definitions["mappings"];
        let expected = if let Some(operation) = route.strip_prefix("GraphQL ") {
            mappings["graphql_operations"]
                .as_array_mut()
                .unwrap()
                .push(json!([operation, route]));
            let (root, expected) = probe::graphql_contract(operation);
            if let Some(root) = root {
                mappings["graphql_roots"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!([root, route]));
            }
            expected
        } else {
            mappings["rest"]
                .as_array_mut()
                .unwrap()
                .push(json!([route, route]));
            probe::rest_contract(route)
        };
        cases[route] =
            json!({"client":"examples/e8/probe","roles":[role,"outsider"],"expected":expected});
        for key in ["A", "B"] {
            let state = &rounds[key]["state"];
            let status =
                if rounds[key].is_null() || SIDES.iter().all(|&s| state[s]["reads"].is_null()) {
                    if !rounds[key].is_null() {
                        failures.push(format!("{key}: skipped {route}"));
                    }
                    "skipped"
                } else if SIDES
                    .iter()
                    .all(|&s| probe::verified(route, &state[s]["reads"][route], role))
                {
                    "covered"
                } else {
                    failures.push(format!("{key}: failed {route}"));
                    "failed"
                };
            cases[route][key] = json!(status);
        }
    }

    for (name, (_, hash, scopes)) in planning_documents() {
        let case = format!("GraphQL {name}");
        definitions["mappings"]["graphql_operations"]
            .as_array_mut()
            .unwrap()
            .push(json!([name, case]));
        cases[&case] = json!({"client":"tools/e8/planning-queries.cjs","roles":["owner","outsider"],
            "expected":"Match the edited REST record and hide the private scope from outsiders",
            "scopes":scopes});
        let expected = planning_result(hash);
        for key in ["A", "B"] {
            let passed = !scopes.is_empty()
                && scopes.iter().all(|&scope| {
                    extra[key][scope] == "covered"
                        && SIDES.iter().all(|&s| {
                            rounds[key]["state"][s]["supplemental"][scope]["queries"][name]
                                == expected
                        })
                });
            cases[&case][key] = json!(if rounds[key].is_null()
                || scopes.iter().all(|&scope| extra[key][scope] == "skipped")
            {
                "skipped"
            } else if passed {
                "covered"
            } else {
                failures.push(format!("{key}: failed {case}"));
                "failed"
            });
        }
    }

    for (client, family, prefix) in [("browser", "web", "Web"), ("qa", "qa", "QA")] {
        for (id, spec) in definitions[client].take().as_object().unwrap() {
            let name = format!("{prefix} {id}");
            definitions["mappings"][family]
                .as_array_mut()
                .unwrap()
                .push(json!([id, name]));
            let expected = if client == "qa" {
                cases[&name] = spec.clone();
                cases[&name]["client"] = json!("tools/e8/qa.sh");
                json!({"id":id,"started":true,"status":"passed","mode":"upstream_qa"})
            } else {
                let (roles, expected) = browser_case(id, spec);
                cases[&name] =
                    json!({"client":"tools/e8/browser.cjs","roles":roles,"expected":expected});
                expected
            };
            for key in ["A", "B"] {
                let state = &rounds[key]["state"];
                let verdict = if rounds[key].is_null() {
                    "skipped"
                } else if SIDES.iter().all(|&s| state[s][client][id].is_null()) {
                    failures.push(format!("{key}: skipped {name}"));
                    "skipped"
                } else if SIDES.iter().all(|&s| state[s][client][id] == expected) {
                    "covered"
                } else {
                    failures.push(format!("{key}: failed {name}"));
                    "failed"
                };
                cases[&name][key] = json!(verdict);
            }
        }
    }

    let inventory = inventory::summarize(&definitions["mappings"], &cases, &extra, failures);
    json!({"scenarios":cases,"inventory":inventory,"supplemental":extra,"missing":definitions["missing"],
        "scope":"A covered case verifies one contract. Missing features still lack full workloads. Supplemental checks are untimed."})
}

fn recovery_interval(exchange: &Value) -> Result<Value> {
    let fence = &exchange["checkpoint"];
    let resume = &exchange["resume"];
    ensure!(exchange["round_b"] == "completed", "incomplete round B");
    ensure!(
        digest(&fence["attempt"], 32) && fence["attempt"] == resume["attempt"],
        "no uninterrupted paired attempt"
    );
    let ms = |row: &Value, key: &str| {
        row[key]
            .as_u64()
            .filter(|&n| n > 0)
            .with_context(|| format!("missing or invalid {key}"))
    };
    let start = ms(fence, "fence_start_ms")?;
    let reads = ms(resume, "reads_verified_ms")?;
    let writes = ms(resume, "writes_verified_ms")?;
    ensure!(
        start < reads && reads < writes,
        "out-of-order recovery times"
    );
    // Phase durations bound the interval from below. They omit waits and preflight.
    let mut phases = ms(resume, "conversion_and_restart_ms")?;
    for key in [
        "freeze_and_storage_ms",
        "dump_and_direct_ms",
        "conversion_ms",
    ] {
        phases = phases
            .checked_add(ms(fence, key)?)
            .context("phase overflow")?;
    }
    ensure!(
        reads - start >= phases,
        "recovery shorter than transfer phases"
    );
    Ok(json!({"fence_to_reads_ms":reads-start,"fence_to_writes_ms":writes-start}))
}

fn evaluate(input: &Value) -> Value {
    let mut failures = vec![];
    let mut out = json!({"run_id": input["run_id"], "environment":input["environment"],
        "exchange":input["exchange"],"error":input["error"],"baseline_delta":null,
        "recovery":{"verified_manifest_sql_sha256":null,"interval":null}});
    let meta = &input["environment"];
    if input["error"] != "" {
        failures.push("driver failed or did not finish".to_string());
    }
    if input["run_id"].as_str().is_none_or(str::is_empty)
        || meta["ce"]["version"] != "19.6.2"
        || meta["ce"]["revision"] != "1d622aeef067af01274e9569ac3760c8c15c7e1d"
        || meta["ce"]["image"]
            != "sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"
        || meta["clients"]["runner"] != "19.6.0"
        || meta["clients"]["qa"]["revision"] != meta["ce"]["revision"]
        || meta["clients"]["qa"]["mode"] != "upstream_qa"
        || meta["clients"]["qa"]["seed"] != 20261
        || meta["clients"]["registry"] != "v4.43.0-gitlab"
        || meta["forge"]["require_ce_assets"] != true
        || !digest(&meta["forge"]["revision"], 40)
        || !digest(&meta["forge"]["sha256"], 64)
    {
        failures.push("missing run ID or invalid build identity".into());
    }
    for field in [
        "/clients/git",
        "/clients/node",
        "/clients/chromium",
        "/clients/qa/ruby",
        "/clients/qa/bundler",
        "/clients/qa/chromedriver",
        "/limits/cpu_max",
        "/limits/memory_max",
        "/limits/cpus",
        "/profile/warmups",
        "/profile/repetitions",
        "/profile/concurrency",
        "/profile/cache",
    ] {
        if meta.pointer(field).is_none_or(|v| v.is_null() || v == "") {
            failures.push(format!("missing environment{field}"));
        }
    }
    if !input["rounds"]["B"].is_null() {
        for (src, dst) in TRANSFERS {
            let path = &input["exchange"][format!("{src}_to_{dst}")]["converted"];
            if path["passed"] == true && path["single_checkpoint"] != true {
                failures.push(format!(
                    "{src}_to_{dst}: supplemental recovery outside the fenced checkpoint"
                ));
            }
        }
    }
    let left = &input["exchange"]["ce_to_forge"]["direct"]["projects"];
    let right = &input["exchange"]["forge_to_ce"]["direct"]["projects"];
    if left != 4 || right != 4 {
        failures.push("expected two isolated four-project databases".into());
    }
    let mut exchanged = true;
    for (src, dst) in TRANSFERS {
        let name = format!("{src}_to_{dst}");
        let mode = transfer(input, src, dst).unwrap_or_else(|e| {
            failures.push(format!("{name}: {e}"));
            exchanged = false;
            "blocked"
        });
        out["transfer_modes"][name] = json!(mode);
    }
    out["direct_passed"] = json!(
        ["ce_to_forge", "forge_to_ce"]
            .iter()
            .all(|&k| out["transfer_modes"][k] == "direct")
    );
    if failures.is_empty() {
        // A restart from a frozen checkpoint can still establish the recovery point.
        // Credit time only for a continuous run of both verified transfers.
        for (src, dst) in TRANSFERS {
            let name = format!("{src}_to_{dst}");
            out["recovery"]["verified_manifest_sql_sha256"][&name] =
                input["exchange"][&name]["direct"]["source_sha256"].clone();
        }
        match recovery_interval(&input["exchange"]) {
            Ok(interval) => out["recovery"]["interval"] = interval,
            Err(error) => failures.push(format!("recovery: {error}")),
        }
    }
    for key in ["A", "B"] {
        let mut errors = vec![];
        let mut source = &input["rounds"][key];
        if key == "B" && !exchanged && !source.is_null() {
            failures.push("B: rejected measurements without proof of a two-way exchange".into());
            source = &Value::Null;
        }
        let (r, mut budget) = round(source, &mut errors);
        failures.extend(errors.iter().map(|msg| format!("{key}: {msg}")));
        if !r.is_null() {
            budget["forge_minus_ce"] = delta(&r, "ce", &r, "forge");
        }
        out["rounds"][key] = r;
        out["budgets"][key] = budget;
    }
    let (a, b) = (&out["rounds"]["A"], &out["rounds"]["B"]);
    if !a.is_null() && !b.is_null() {
        out["baseline_delta"] =
            json!({"ce":delta(a,"ce",b,"ce"),"forge":delta(a,"forge",b,"forge")});
    }
    let coverage = coverage(&out["rounds"], &mut failures);
    if coverage["missing"].as_array().is_none_or(|a| !a.is_empty())
        || coverage["inventory"]
            .as_object()
            .unwrap()
            .values()
            .any(|v| {
                v["unmapped"] != 0
                    || ["A", "B"]
                        .iter()
                        .any(|&r| v[r]["failed"] != 0 || v[r]["skipped"] != 0)
            })
    {
        failures.push("required capabilities lack measured cases".into());
    }
    out["coverage"] = coverage;
    out["passed"] = json!(failures.is_empty());
    out["failures"] = json!(failures);
    out
}

fn main() -> Result<ExitCode> {
    let mut args = env::args_os().skip(1).peekable();
    if args.next_if(|a| a == "--inventory").is_some() {
        ensure!(args.next().is_none(), "inventory does not accept a report");
        // Use the exact same mappings as the evaluator, without any observations.
        let catalog = coverage(&Value::Null, &mut Vec::new());
        println!("{}", json!({"kind":"inventory", "coverage":catalog}));
        return Ok(ExitCode::SUCCESS);
    }
    let reads = args.next_if(|a| a == "--reads").is_some();
    let gate = !reads && args.next_if(|a| a == "--preflight").is_some();
    let path = args
        .next()
        .context("usage: e8 [--preflight|--reads] REPORT_INPUT.json")?;
    ensure!(args.next().is_none(), "unexpected extra argument");
    let input = serde_json::from_slice(&fs::read(path)?)?;
    if reads {
        let results = probe::run(input)?;
        println!("{}", serde_json::to_string_pretty(&results)?);
        let complete = probe::catalog()
            .as_object()
            .unwrap()
            .iter()
            .all(|(route, role)| probe::verified(route, &results[route], role));
        return Ok(if complete {
            ExitCode::SUCCESS
        } else {
            ExitCode::from(2)
        });
    }
    let report = if gate {
        admission(&input)
    } else {
        evaluate(&input)
    };
    println!("{}", serde_json::to_string_pretty(&report)?);
    Ok(if report["passed"] == true {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Value {
        let revision = "a".repeat(40);
        let build = "b".repeat(64);
        let state = json!({
            "git":{"branches":32,"main":revision,"refs":"a".repeat(64),
                "reporter":"read-only","developer":"write","outsider":"denied"},
            "api":{"head":revision,"outsider":404,"verified":20},
            "ci":{"sha":revision,"artifact_verified":true,"jobs":["producer","consumer"],
                "status":"success","outsider":404},
            "registry":{"first_release_verified":true,"tag":"1.0.100",
                "manifest":format!("sha256:{}", "a".repeat(64)),"file":format!("sha256:{build}"),
                "outsider_read":{"generic":404,"oci":401},"reporter_publish":{"generic":403,"oci":401}},
            "ui":{"title":"Work item","state":"opened","description":"Review **release**","outsider":404}
        });
        let definitions: Value =
            serde_json::from_str(include_str!("../tools/e8/coverage.json")).unwrap();
        let mut r = json!({});
        let counters: Value = RESOURCES.into_iter().map(|key| (key, json!(10))).collect();
        let offsets: Vec<_> = (0..60).map(|slot| slot * 1000).collect();
        for window in WINDOWS {
            for (side, services) in [
                (
                    "ce",
                    &[
                        "ce-postgresql",
                        "ce-gitaly",
                        "ce-puma",
                        "ce-sidekiq",
                        "runner",
                        "proxy",
                        "registry",
                    ][..],
                ),
                (
                    "forge",
                    &["forge", "postgres", "runner", "proxy", "registry"][..],
                ),
            ] {
                let sample = &mut r["resources"][window][side];
                *sample = json!({
                    "samples":61,"elapsed_ms":60_100,"periodic_ms":60_000,
                    "periodic_offsets_ms":offsets,"total":counters
                });
                for &name in services {
                    sample["services"][name] = counters.clone();
                }
            }
        }
        for side in SIDES {
            r["state"][side] = json!({"projects":{"git":1,"registry":2,"ci":3,"ui":4},
                "marker":{"id":12,"iid":2,"project_id":4,"deleted":3,"retried":true,"outsider":404},
                "events":44,"work_item":1,
                "pipelines":{"first":123,"last":144,"last_artifact_sha256":"a".repeat(64)}});
            for (route, role) in probe::catalog().as_object().unwrap() {
                r["state"][side]["reads"][route] = probe::fixture(route, role);
            }
            for (page, spec) in definitions["browser"].as_object().unwrap() {
                r["state"][side]["browser"][page] = browser_case(page, spec).1;
            }
            for id in definitions["qa"].as_object().unwrap().keys() {
                r["state"][side]["qa"][id] =
                    json!({"id":id,"started":true,"status":"passed","mode":"upstream_qa"});
            }
            for (name, check) in definitions["supplemental"].as_object().unwrap() {
                r["state"][side]["supplemental"][name] =
                    json!({"passed":true,"statuses":check["http"]});
            }
            r["state"][side]["capture"] =
                json!({"width":1450,"height":940,"pixels_sha256":"a".repeat(64)});
        }
        let mut rows = json!({"warm":[],"load":[]});
        for &(name, ops, warm, load) in e7::WORKLOADS {
            for side in SIDES {
                r["state"][side][name] = state[name].clone();
            }
            for (phase, n) in [("warm", warm), ("load", load)] {
                for &op in ops {
                    let clients = if op == "api.history.c4" { 4 } else { 1 };
                    let sample = json!({"op":op,"ok":true,"ms":10,"wall_ms":10*n/clients,"bytes":65536,
                        "start_us":100,"queue_ms":3,"submit_ms":1,"producer_queue_ms":1,"consumer_queue_ms":2});
                    rows[phase].as_array_mut().unwrap().extend(vec![sample; n]);
                }
            }
        }
        r["raw"] = json!({"ce":rows,"forge":rows});
        let mut input = json!({"rounds":{"A":r,"B":r},"run_id":"synthetic","error":"",
            "environment":{"driver_revision":"c".repeat(40),
                "ce":{"version":"19.6.2","revision":"1d622aeef067af01274e9569ac3760c8c15c7e1d","image":"sha256:f0e3d703314267518b87f9b46d8065c51e4023d7769f255c1471d16a15922831"},
                "forge":{"revision":revision,"sha256":build,"require_ce_assets":true},
                "clients":{"git":"test","chromium":"test","registry":"v4.43.0-gitlab","node":"test","runner":"19.6.0",
                    "qa":{"mode":"upstream_qa","revision":"1d622aeef067af01274e9569ac3760c8c15c7e1d","seed":20261,
                        "ruby":"test","bundler":"test","chromedriver":"test"}},
                "profile":{"warmups":2,"repetitions":20,"concurrency":1,"cache":"disabled"},
                "limits":{"memory_max":1,"cpu_max":1,"cpus":1}}});
        input["exchange"]["round_b"] = json!("completed");
        input["exchange"]["checkpoint"] = json!({"attempt":"b".repeat(32),"fence_start_ms":1000,
            "freeze_and_storage_ms":160,"dump_and_direct_ms":20,"conversion_ms":5});
        input["exchange"]["resume"] = json!({"attempt":"b".repeat(32),"reads_verified_ms":1900,
            "writes_verified_ms":2100,"conversion_and_restart_ms":620,
            "forge_sha256":build,
            "forge_revision":revision,"driver_revision":"c".repeat(40)});
        for (src, dst) in TRANSFERS {
            input["rounds"]["A"]["state"][src]["origin"] = json!(src);
            let namespaces = if src == "ce" {
                json!({"owner": 11, "pending_group": 4_294_967_301_i64})
            } else {
                json!({"owner": 23, "pending_group": 42})
            };
            let b = &mut input["rounds"]["B"]["state"][dst];
            b["origin"] = json!(src);
            b["pipelines"]["first"] = json!(145);
            b["pipelines"]["last"] = json!(166);
            b["new_deleted_iid"] = json!(4);
            b["delivery_count"] = json!(1);
            b["events"] = json!(88);
            b["durable_edit"] = json!(true);
            b["durable_delete"] = json!(true);
            b["registry"]["tag"] = json!("2.0.2");
            b["registry"]["file"] = json!(format!("sha256:{}", "c".repeat(64)));
            b["registry"]["manifest"] = json!(format!("sha256:{}", "d".repeat(64)));
            b["git"]["refs"] = json!("e".repeat(64));
            for (key, side) in [("A", src), ("B", dst)] {
                let state = &mut input["rounds"][key]["state"][side];
                state["namespace_ids"] = namespaces.clone();
                let tag = state["registry"]["tag"].clone();
                let refs = state["git"]["refs"].clone();
                let sha = state["ci"]["sha"].clone();
                let deleted = if key == "A" {
                    state["marker"]["deleted"].clone()
                } else {
                    state["new_deleted_iid"].clone()
                };
                let extras = &mut state["supplemental"];
                for (name, spec) in definitions["supplemental"].as_object().unwrap() {
                    if spec["disposable"] == true {
                        let item = &mut extras[name];
                        item["kind"] = json!(name);
                        item["round"] = json!(key);
                        item["iid"] = deleted.clone();
                        item["observed"] = issue_observations(name, key);
                    }
                }
                let push = &mut extras["standalone_push"];
                push["source"] = json!("push");
                push["branch"] = json!(if key == "A" {
                    "e8-proof-a"
                } else {
                    "e8-proof-b"
                });
                push["iid"] = json!(if key == "A" { 2 } else { 24 });
                push["sha"] = sha;
                push["deliveries"] = json!(1);
                let revoked = &mut extras["credential_revocation"];
                for field in [
                    "sshReadDenied",
                    "sshWriteDenied",
                    "keysRestored",
                    "refsUnchanged",
                ] {
                    revoked[field] = json!(true);
                }
                revoked["refs"] = refs;
                extras["standalone_profile"]["bioUpdatedAndRestored"] = json!(true);
                extras["standalone_profile"]["chunks"] =
                    page_chunks("pages.user_settings.profiles.show");
                for name in [
                    "ci_group_variables",
                    "ci_project_variables",
                    "ci_project_triggers",
                ] {
                    let result = &mut extras[name];
                    result["kind"] = json!(name);
                    result["round"] = json!(key);
                    for field in ["deniedUnchanged", "updated", "deleted"] {
                        result[field] = json!(true);
                    }
                }
                extras["ci_project_triggers"]["tokenUnchanged"] = json!(true);
                let moved = &mut extras["project_transfer"];
                moved["round"] = json!(key);
                moved["history"] = json!(["personal", "group", "deleted"]);
                moved["deniedUnchanged"] = json!(true);
                let share = &mut extras["project_share"];
                share["round"] = json!(key);
                share["groupLevel"] = json!(30);
                share["cap"] = json!(20);
                share["canPush"] = json!(false);
                for field in ["duplicateRejected", "deniedUnchanged", "revoked"] {
                    share[field] = json!(true);
                }
                extras["standalone_readme"]["sourceAndRendered"] = json!(true);
                extras["standalone_readme"]["treeHintRetryUnchanged"] = json!(true);
                extras["standalone_readme"]["chunks"] = page_chunks("pages.projects.blob.show");
                extras["ci_schedules"]["observed"] = schedule_observations(key);
                extras["personal_snippets"]["observed"] = personal_snippets(key);
                for (name, (_, hash, scopes)) in planning_documents() {
                    for scope in scopes {
                        extras[scope]["queries"][name] = planning_result(hash);
                    }
                }
                for name in ["group_labels", "project_milestones", "group_milestones"] {
                    extras[name]["kind"] = json!(name);
                    extras[name]["edited"] = json!(format!("E8-planning-{key}-edited"));
                    extras[name]["deniedUnchanged"] = json!(true);
                    extras[name]["remaining"] = json!(0);
                }
                for (name, observation) in pages_observations(key).as_object().unwrap() {
                    extras[name]["observed"] = observation.clone();
                }
                for (name, observation) in delivery_observations(key).as_object().unwrap() {
                    extras[name]["observed"] = observation.clone();
                }
                extras["standalone_access"]["privateProjectHidden"] = json!(true);
                extras["standalone_access"]["manifestRequiresAuth"] = json!(true);
                extras["standalone_access"]["manifestTag"] = tag;
            }
            let source = &input["rounds"]["A"]["state"][src];
            let dump = (if src == "ce" { "a" } else { "b" }).repeat(64);
            input["exchange"][format!("{src}_to_{dst}")] = json!({
                "direct":{"projects":4,"passed":true,"restore":"passed","origins":[src],"source_sha256":dump},
                "converted":{"passed":false,"complete":true,"single_checkpoint":true,"version":1,"origin":src,"source_sha256":dump,
                    "checks":STORES.map(|s|(s, true)).into_iter().collect::<std::collections::BTreeMap<_,_>>()},
                "proof":{"observed":src,"expected":src,"manifest_equal":true,"namespace_ids":namespaces,
                "projects":source["projects"],"marker":{"id":12,"iid":2,"project_id":4},
                "reads":READS.map(|s|(s, true)).into_iter().collect::<std::collections::BTreeMap<_,_>>(),
                "client_verified":true,
                "original_isolated":true,"restarted":true}});
        }
        input
    }

    #[test]
    fn a_normalized_image_cannot_replace_the_original_capture() {
        let mut input = fixture();
        let round = &mut input["rounds"]["A"];
        round["ui_comparison"] = json!({
            "raw":{"ce_sha256":"a".repeat(64),"forge_sha256":"b".repeat(64),"different_pixels":13},
            "normalized":{"different_pixels":0}
        });
        round["state"]["forge"]["capture"]["pixels_sha256"] = json!("b".repeat(64));
        let result = evaluate(&input);
        assert_eq!(result["coverage"]["supplemental"]["A"]["capture"], "failed");
        assert_eq!(
            result["rounds"]["A"]["ui_comparison"]["raw"]["different_pixels"],
            13
        );
        input["rounds"]["A"]["ui_comparison"]["raw"]["different_pixels"] = json!(0);
        let result = evaluate(&input);
        assert!(
            result["failures"]
                .as_array()
                .unwrap()
                .contains(&json!("A: inconsistent UI comparison"))
        );
        assert_eq!(result["budgets"]["A"]["passed"], false);
    }

    #[test]
    fn recovery_requires_one_continuous_verified_exchange() {
        let mut input = fixture();
        let result = evaluate(&input);
        assert_eq!(
            result["recovery"]["interval"],
            json!({"fence_to_reads_ms":900,"fence_to_writes_ms":1100})
        );
        for (field, value) in [
            ("attempt", Value::Null),
            ("attempt", json!("c".repeat(32))),
            ("reads_verified_ms", json!(999)),
            ("writes_verified_ms", Value::Null),
            ("writes_verified_ms", json!(1899)),
            ("conversion_and_restart_ms", json!(800)),
            ("conversion_and_restart_ms", json!(u64::MAX)),
        ] {
            let mut bad = input.clone();
            bad["exchange"]["resume"][field] = value;
            let report = evaluate(&bad);
            assert!(report["recovery"]["interval"].is_null());
            assert!(
                report["failures"][0]
                    .as_str()
                    .unwrap()
                    .starts_with("recovery:")
            );
            assert_eq!(
                report["recovery"]["verified_manifest_sql_sha256"]["ce_to_forge"],
                "a".repeat(64)
            );
            assert!(report["baseline_delta"]["forge"].is_object());
        }
        input["exchange"]["round_b"] = json!("interrupted");
        assert!(evaluate(&input)["recovery"]["interval"].is_null());
        input["exchange"]["round_b"] = json!("completed");
        input["exchange"]["forge_to_ce"]["proof"]["manifest_equal"] = json!(false);
        let report = evaluate(&input);
        assert!(report["recovery"]["interval"].is_null());
        assert!(report["recovery"]["verified_manifest_sql_sha256"].is_null());
    }

    #[test]
    fn no_second_round_on_an_unverified_restore() {
        let mut input = fixture();
        input["rounds"]["B"] = Value::Null;
        input["exchange"]["ce_to_forge"]["direct"]["passed"] = json!(false);
        input["exchange"]["ce_to_forge"]["converted"]["passed"] = json!(true);
        assert_eq!(admission(&input)["passed"], true);
        for pointer in [
            "/ce_to_forge/converted/complete",
            "/ce_to_forge/converted/single_checkpoint",
            "/ce_to_forge/direct/projects",
            "/ce_to_forge/converted/checks/queues",
            "/ce_to_forge/converted/checks/ci",
            "/ce_to_forge/converted/source_sha256",
            "/ce_to_forge/direct/origins",
            "/forge_to_ce/proof/client_verified",
            "/forge_to_ce/proof/projects",
            "/forge_to_ce/proof/marker",
            "/forge_to_ce/proof/reads/ci_settings",
            "/ce_to_forge/proof/reads/ci_settings",
            "/ce_to_forge/proof/reads/ci_schedules",
            "/forge_to_ce/proof/reads/ci_schedules",
            "/forge_to_ce/proof/reads/notifications",
            "/forge_to_ce/proof/original_isolated",
        ] {
            let mut bad = input.clone();
            *bad["exchange"].pointer_mut(pointer).unwrap() = Value::Null;
            assert_eq!(admission(&bad)["passed"], false, "{pointer}");
        }
        for (key, value) in [
            ("durable_delete", json!(false)),
            ("new_deleted_iid", json!(3)),
            ("delivery_count", json!(2)),
            ("delivery_count", Value::Null),
        ] {
            let mut bad = fixture();
            bad["rounds"]["B"]["state"]["ce"][key] = value;
            assert_eq!(evaluate(&bad)["budgets"]["B"]["skipped"], true, "{key}");
        }
    }

    #[test]
    fn reject_an_impossible_api_speedup_after_exchange() {
        let mut input = fixture();
        let op = "api.history.c1";
        for sample in input["rounds"]["B"]["raw"]["forge"]["load"]
            .as_array_mut()
            .unwrap()
        {
            if sample["op"] == op {
                sample["wall_ms"] = json!(500);
            }
        }
        let result = evaluate(&input);
        assert_eq!(result["budgets"]["A"]["passed"], true);
        assert_eq!(result["budgets"]["B"]["passed"], false);
        let row = &result["rounds"]["B"]["load"]["forge"][op];
        assert_eq!(row["valid"], false);
        assert!(row.get("ops_per_second").is_none());
    }

    #[test]
    fn changed_round_cannot_hide_regressions() {
        let mut input = fixture();
        let r = &mut input["rounds"]["B"];
        for v in r["raw"]["forge"]["load"].as_array_mut().unwrap() {
            if v["op"] == "git.https.clone" {
                v["ms"] = json!(10.001);
            }
            if v["op"] == "ci.pipeline" {
                v["queue_ms"] = json!(3.001);
            }
        }
        for key in ["cpu_ms", "mean_pss_bytes", "peak_pss_bytes"] {
            r["resources"]["load"]["forge"]["total"][key] = json!(10_000_000_000u64);
        }
        let result = evaluate(&input);
        assert_eq!(result["budgets"]["A"]["passed"], true);
        let misses = result["budgets"]["B"]["misses"].as_array().unwrap();
        assert_eq!(misses.len(), 6);
        for field in [
            "git.https.clone.p95_ms",
            "git.https.clone.ops_per_second",
            "ci.queue.p95_ms",
            "load.cpu_ms",
            "load.mean_pss_bytes",
            "load.peak_pss_bytes",
        ] {
            assert!(
                misses.contains(&json!(field)),
                "missing {field} in {misses:?}"
            );
        }
        assert!(
            result["baseline_delta"]["forge"]["git.https.clone"]["p99_ms"]
                .as_f64()
                .unwrap()
                > 0.
        );
        assert_eq!(result["baseline_delta"]["ce"]["ci.queue"]["p95_ms"], 0.);
    }

    #[test]
    fn one_missing_process_poll_invalidates_the_round() {
        let mut data = fixture()["rounds"]["A"]["resources"].clone();
        // One sampler observed a partial second. Neither polled during the barrier.
        for side in SIDES {
            data["load"][side]["elapsed_ms"] = json!(62_100);
            data["load"][side]["periodic_ms"] = json!(60_025);
        }
        let last = &mut data["load"]["forge"];
        let offsets = last["periodic_offsets_ms"].as_array_mut().unwrap();
        offsets.push(json!(60_022));
        last["samples"] = json!(62);
        assert!(resources(&mut data).unwrap().is_empty());

        for window in WINDOWS {
            for side in SIDES {
                let mut bad = data.clone();
                let row = &mut bad[window][side];
                let offsets = row["periodic_offsets_ms"].as_array_mut().unwrap();
                offsets.remove(10);
                let count = offsets.len() + 1;
                row["samples"] = json!(count);
                assert!(resources(&mut bad).is_err(), "{window}.{side}");
            }
        }
        // A gap at the end has no later entry whose index would reveal it.
        let mut truncated = data["idle"]["ce"].clone();
        truncated["periodic_offsets_ms"]
            .as_array_mut()
            .unwrap()
            .pop()
            .unwrap();
        truncated["samples"] = json!(60);
        assert!(check_polls(&truncated, "idle", "ce").is_err());

        let idle = &mut data["idle"]["ce"];
        idle["periodic_ms"] = json!(59_999);
        assert!(check_polls(idle, "idle", "ce").is_err());
        assert!(check_polls(idle, "load", "ce").is_ok());
        idle["periodic_offsets_ms"] = Value::Null;
        assert!(check_polls(idle, "load", "ce").is_err());
    }

    #[test]
    fn load_sampling_must_cover_timed_work_before_the_barrier() {
        let mut input = fixture();
        let round = &mut input["rounds"]["B"];
        // Git + API + Registry + UI + CI = 800 + (800 + 200) + 4000.2
        // + 800.4 + 200.4 = 6801 ms. Summing floats can lose the last ms.
        let load = round["raw"]["ce"]["load"].as_array_mut().unwrap();
        for (op, ms) in [
            ("registry.generic.publish", 10.2),
            ("ui.issue.open", 10.4),
            ("ci.pipeline", 10.4),
        ] {
            load.iter_mut().find(|r| r["op"] == op).unwrap()["ms"] = json!(ms);
        }
        for side in SIDES {
            let row = &mut round["resources"]["load"][side];
            row["periodic_ms"] = json!(6801);
            row["periodic_offsets_ms"] = json!([0, 1000, 2000, 3000, 4000, 5000, 6000]);
            row["samples"] = json!(8);
        }
        assert_eq!(evaluate(&input)["budgets"]["B"]["passed"], true);
        for side in SIDES {
            let mut short = input.clone();
            short["rounds"]["B"]["resources"]["load"][side]["periodic_ms"] = json!(6800);
            let report = evaluate(&short);
            assert_eq!(report["budgets"]["A"]["passed"], true);
            assert_eq!(report["budgets"]["B"]["passed"], false, "{side}");
            assert_eq!(report["budgets"]["B"]["misses"], json!([]));
        }
        input["rounds"]["B"]["raw"]["ce"]["load"][0]["ms"] = json!(10.75);
        assert_eq!(evaluate(&input)["budgets"]["B"]["passed"], true);
    }

    #[test]
    fn invalid_poll_fails_the_budget_without_a_threshold_miss() {
        let mut input = fixture();
        let row = &mut input["rounds"]["B"]["resources"]["idle"]["forge"];
        row["periodic_offsets_ms"][7] = json!(8_000);
        let report = evaluate(&input);
        assert_eq!(report["budgets"]["A"]["passed"], true);
        assert_eq!(report["budgets"]["B"]["passed"], false);
        assert_eq!(report["budgets"]["B"]["misses"], json!([]));
        let failures = report["failures"].as_array().unwrap();
        assert!(failures.contains(&json!(
            "B: incomplete measurements: idle.forge invalid process sampling slot 7"
        )));
    }

    #[test]
    fn no_credit_for_errors_or_missing_evidence() {
        let mut input = fixture();
        let r = &mut input["rounds"]["A"];
        let fast = &mut r["raw"]["forge"]["load"][0];
        fast["ms"] = json!(0.001);
        fast["ok"] = json!(false);
        fast["timeout"] = json!(true);
        r["resources"]["idle"]["ce"]["total"]["tcp_rx_bytes"] = Value::Null;
        r["state"]["forge"]["ci"]["artifact_verified"] = json!(false);
        r["state"]["ce"]["supplemental"] = json!({"wiki":{"passed":true}});
        r["state"]["forge"]["supplemental"] = json!({"wiki":{"passed":false}});
        for (s, c) in [("ce", "a"), ("forge", "b")] {
            r["state"][s]["capture"] =
                json!({"width":1450,"height":940,"pixels_sha256":c.repeat(64)});
        }
        input["rounds"]["B"] = Value::Null;
        let result = evaluate(&input);
        let stats = &result["rounds"]["A"]["load"]["forge"]["git.https.clone"];
        assert_eq!(stats["errors"], 1);
        assert_eq!(stats["timeouts"], 1);
        assert!(stats["ops_per_second"].is_null());
        assert_eq!(result["budgets"]["A"]["passed"], false);
        assert_eq!(result["budgets"]["B"]["skipped"], true);
        assert!(
            result["failures"]
                .as_array()
                .unwrap()
                .contains(&json!("A: failed supplemental check wiki"))
        );
        assert_eq!(result["coverage"]["scenarios"]["ci"]["A"], "failed");
        assert_eq!(result["coverage"]["supplemental"]["A"]["capture"], "failed");
        let web = &result["coverage"]["inventory"]["web"];
        assert_eq!(
            web["B"]["skipped"],
            web["mappings"].as_array().unwrap().len()
        );
        assert_eq!(result["passed"], false);
    }

    #[test]
    fn a_failed_schema_probe_is_not_a_direct_start() {
        let mut input = fixture();
        input["rounds"]["B"] = Value::Null;
        for (src, dst) in TRANSFERS {
            let name = format!("{src}_to_{dst}");
            input["exchange"][&name]["direct"]["compatible"] = json!(true);
            assert_eq!(admission(&input)["passed"], true, "{dst}");
            let startup = if src == "ce" {
                "blocked before SQLx migration"
            } else {
                "blocked before Rails boot"
            };
            for (key, value) in [
                ("compatible", json!(false)),
                ("startup", json!(startup)),
                ("error", json!("incompatible schema")),
                ("sqlstate", json!("42P07")),
            ] {
                let mut changed = input.clone();
                changed["exchange"][&name]["direct"][key] = value;
                assert_eq!(admission(&changed)["passed"], false, "{dst}/{key}");
            }
            // Conversion reuses a verified dump after the diagnostic startup failure.
            let path = &mut input["exchange"][&name];
            path["direct"]["passed"] = json!(false);
            path["direct"]["compatible"] = json!(false);
            path["direct"]["startup"] = json!(startup);
            path["direct"]["error"] = json!("incompatible schema");
            path["converted"]["passed"] = json!(true);
        }
        assert_eq!(admission(&input)["passed"], true);
    }

    #[test]
    fn admission_requires_two_distinct_sql_dumps() {
        let mut input = fixture();
        input["rounds"]["B"] = Value::Null;
        for hash in ["a".repeat(64), "A".repeat(64)] {
            input["exchange"]["forge_to_ce"]["direct"]["source_sha256"] = json!(hash);
            assert_eq!(admission(&input)["passed"], false);
        }
    }

    #[test]
    fn replay_rejects_build_changes_before_any_write() {
        let mut input = fixture();
        input["rounds"]["B"] = Value::Null;
        // A pinned server may be older than the driver used in both rounds.
        assert_eq!(admission(&input)["passed"], true);
        for (key, len) in [
            ("forge_revision", 40),
            ("forge_sha256", 64),
            ("driver_revision", 40),
        ] {
            for value in [json!("d".repeat(len)), Value::Null] {
                let mut changed = input.clone();
                changed["exchange"]["resume"][key] = value;
                assert_eq!(admission(&changed)["passed"], false, "{key}");
            }
        }
        let env = input["environment"].as_object_mut().unwrap();
        env.remove("driver_revision");
        let resume = input["exchange"]["resume"].as_object_mut().unwrap();
        resume.remove("driver_revision");
        assert_eq!(admission(&input)["passed"], false);
        for (src, dst) in TRANSFERS {
            let path = &mut input["exchange"][format!("{src}_to_{dst}")];
            path["direct"]["passed"] = json!(false);
            path["converted"]["passed"] = json!(true);
        }
        assert_eq!(admission(&input)["passed"], true);
        for key in ["forge_revision", "driver_revision"] {
            let mut changed = input.clone();
            changed["exchange"]["resume"][key] = json!("d".repeat(40));
            assert_eq!(admission(&changed)["passed"], false, "{key}");
        }
    }

    #[test]
    fn changed_driver_cannot_certify_the_second_round() {
        let mut input = fixture();
        input["exchange"]["resume"]["driver_revision"] = json!("d".repeat(40));
        let result = evaluate(&input);
        assert!(result["recovery"]["interval"].is_null());
        assert_eq!(result["transfer_modes"]["ce_to_forge"], "blocked");
        assert_eq!(result["transfer_modes"]["forge_to_ce"], "blocked");
    }

    #[test]
    fn supplemental_recovery_and_mixed_builds_are_diagnostic_only() {
        let mut input = fixture();
        input["exchange"]["resume"]["forge_sha256"] = json!("f".repeat(64));
        input["exchange"]["ce_to_forge"]["direct"]["projects"] = json!(762);
        let path = &mut input["exchange"]["ce_to_forge"];
        path["direct"]["passed"] = json!(false);
        path["converted"]["passed"] = json!(true);
        path["converted"]["single_checkpoint"] = json!(false);
        assert_eq!(admission(&input)["run_id"], input["run_id"]);
        assert_eq!(admission(&input)["passed"], false);
        let result = evaluate(&input);
        assert_eq!(result["passed"], false);
        assert_eq!(result["transfer_modes"]["ce_to_forge"], "blocked");
        for msg in [
            "supplemental recovery",
            "unverified Forge build",
            "four-project databases",
        ] {
            assert!(
                result["failures"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|e| e.as_str().unwrap().contains(msg))
            );
        }
    }

    #[test]
    fn completed_round_requires_supplemental_evidence() {
        let mut input = fixture();
        for side in SIDES {
            let state = &mut input["rounds"]["B"]["state"][side];
            state["supplemental"] = Value::Null;
            state["capture"] = Value::Null;
        }
        let report = evaluate(&input);
        assert_eq!(
            report["coverage"]["supplemental"]["B"]["capture"],
            "skipped"
        );
        assert!(
            report["failures"]
                .as_array()
                .unwrap()
                .contains(&json!("B: missing supplemental checks and browser capture"))
        );
    }

    #[test]
    fn both_origins_must_move_and_conversion_is_separate() {
        let mut input = fixture();
        let result = evaluate(&input);
        assert_eq!(result["direct_passed"], true);
        assert_eq!(
            result["failures"],
            json!(["required capabilities lack measured cases"])
        );
        assert_eq!(result["passed"], false);
        let web = &result["coverage"]["inventory"]["web"];
        let routes = include_str!("../tests/fixtures/ce-19.6.2/ce-web-routes.tsv")
            .lines()
            .skip(1)
            .count();
        assert_eq!(web["total"], routes);
        assert_eq!(web["A"]["missing"], routes - 55);
        let rest = &result["coverage"]["inventory"]["rest"];
        assert_eq!(
            rest["A"]["covered"],
            rest["mappings"].as_array().unwrap().len()
        );
        let path = &mut input["exchange"]["ce_to_forge"];
        path["direct"]["passed"] = json!(false);
        path["converted"]["passed"] = json!(true);
        let result = evaluate(&input);
        assert_eq!(result["transfer_modes"]["ce_to_forge"], "converted");
        assert_eq!(result["direct_passed"], false);
        input["rounds"]["B"]["state"]["forge"]["origin"] = json!("forge");
        assert!(transfer(&input, "ce", "forge").is_err());
        assert_eq!(evaluate(&input)["budgets"]["B"]["skipped"], true);
        input["exchange"]["forge_to_ce"]["proof"]["manifest_equal"] = json!(false);
        assert!(transfer(&input, "forge", "ce").is_err());
    }

    #[test]
    fn direct_replay_checks_restored_projects_and_marker_before_writes() {
        let mut input = fixture();
        input["rounds"]["B"] = Value::Null;
        assert_eq!(admission(&input)["passed"], true);
        for (src, dst) in TRANSFERS {
            for pointer in [
                "/projects/git",
                "/projects/registry",
                "/projects/ci",
                "/projects/ui",
                "/marker/id",
                "/marker/iid",
                "/marker/project_id",
            ] {
                let mut changed = input.clone();
                let proof = &mut changed["exchange"][format!("{src}_to_{dst}")]["proof"];
                *proof.pointer_mut(pointer).unwrap() = json!(101);
                if pointer == "/projects/ui" {
                    proof["marker"]["project_id"] = json!(101);
                }
                assert_eq!(admission(&changed)["passed"], false, "{dst}{pointer}");
            }
        }
    }

    #[test]
    fn direct_exchange_preserves_source_project_and_issue_ids() {
        let input = fixture();
        for (src, dst) in TRANSFERS {
            for pointer in [
                "/projects/git",
                "/projects/registry",
                "/projects/ci",
                "/projects/ui",
                "/work_item",
                "/marker/id",
                "/marker/iid",
                "/marker/deleted",
            ] {
                let mut changed = input.clone();
                let state = &mut changed["rounds"]["B"]["state"][dst];
                *state.pointer_mut(pointer).unwrap() = json!(101);
                if pointer == "/projects/ui" {
                    state["marker"]["project_id"] = json!(101);
                }
                assert!(manifest(state));
                assert!(transfer(&changed, src, dst).is_err(), "{dst}{pointer}");
            }
        }
    }

    #[test]
    fn direct_exchange_checks_namespaces_before_writes_and_after_replay() {
        let input = fixture();
        for (src, dst) in TRANSFERS {
            let name = format!("{src}_to_{dst}");
            assert_eq!(transfer(&input, src, dst).unwrap(), "direct");
            for key in ["owner", "pending_group"] {
                let mut changed = input.clone();
                changed["exchange"][&name]["proof"]["namespace_ids"][key] = json!(101);
                assert!(preflight(&changed, src, dst).is_err(), "{dst} before {key}");
                let mut changed = input.clone();
                changed["rounds"]["B"]["state"][dst]["namespace_ids"][key] = json!(101);
                assert!(transfer(&changed, src, dst).is_err(), "{dst} after {key}");
            }
            for invalid in [
                Value::Null,
                json!({"owner": 1}),
                json!({"owner": 1, "pending_group": 1}),
                json!({"owner": 0, "pending_group": 2}),
                json!({"owner": 1, "pending_group": "2"}),
            ] {
                let mut changed = input.clone();
                changed["rounds"]["A"]["state"][src]["namespace_ids"] = invalid.clone();
                changed["exchange"][&name]["proof"]["namespace_ids"] = invalid;
                assert!(preflight(&changed, src, dst).is_err(), "{dst}");
            }
        }
    }

    #[test]
    fn ci_manifest_requires_room_for_all_pipelines() {
        let mut input = fixture();
        let state = &mut input["rounds"]["A"]["state"]["ce"];
        assert!(manifest(state));
        for (first, last) in [(0, 144), (144, 123), (123, 143)] {
            state["pipelines"]["first"] = json!(first);
            state["pipelines"]["last"] = json!(last);
            assert!(!manifest(state), "{first}..{last}");
        }
    }

    #[test]
    fn ci_pipeline_ids_must_fit_postgres_bigint() {
        let mut input = fixture();
        input["exchange"]["forge_to_ce"]["direct"]["passed"] = json!(false);
        input["exchange"]["forge_to_ce"]["converted"]["passed"] = json!(true);
        let max = i64::MAX as u64;
        for (src, dst) in TRANSFERS {
            for (last, valid) in [(max, true), (max + 1, false)] {
                let state = &mut input["rounds"]["B"]["state"][dst];
                state["pipelines"]["first"] = json!(max - 21);
                state["pipelines"]["last"] = json!(last);
                assert_eq!(manifest(state), valid, "{dst} last={last}");
                assert_eq!(
                    transfer(&input, src, dst).is_ok(),
                    valid,
                    "{dst} last={last}"
                );
            }
        }
    }

    #[test]
    fn ci_replay_continues_the_opposite_history() {
        let mut input = fixture();
        // Distinct high-water marks catch comparisons to the same side.
        input["rounds"]["A"]["state"]["forge"]["pipelines"]["first"] = json!(1);
        input["rounds"]["A"]["state"]["forge"]["pipelines"]["last"] = json!(22);
        input["rounds"]["B"]["state"]["ce"]["pipelines"]["first"] = json!(23);
        input["rounds"]["B"]["state"]["ce"]["pipelines"]["last"] = json!(52);
        input["exchange"]["forge_to_ce"]["direct"]["passed"] = json!(false);
        input["exchange"]["forge_to_ce"]["converted"]["passed"] = json!(true);
        for (src, dst) in TRANSFERS {
            assert!(transfer(&input, src, dst).is_ok());
            let mut changed = input.clone();
            changed["rounds"]["B"]["state"][dst]["pipelines"]["first"] =
                input["rounds"]["A"]["state"][src]["pipelines"]["last"].clone();
            assert!(preflight(&changed, src, dst).is_ok());
            assert!(transfer(&changed, src, dst).is_err());
            let mut changed = input.clone();
            changed["rounds"]["B"]["state"][dst]["ci"]["sha"] = json!("f".repeat(40));
            assert!(transfer(&changed, src, dst).is_err());
        }
    }

    #[test]
    fn conversion_can_remap_global_ids() {
        let mut input = fixture();
        let path = &mut input["exchange"]["forge_to_ce"];
        path["direct"]["passed"] = json!(false);
        path["converted"]["passed"] = json!(true);
        path["proof"]["projects"]["ui"] = json!(42);
        path["proof"]["marker"]["project_id"] = json!(42);
        path["proof"]["marker"]["id"] = json!(73);
        let target = &mut input["rounds"]["B"]["state"]["ce"];
        target["projects"]["ui"] = json!(42);
        target["marker"]["project_id"] = json!(42);
        target["marker"]["id"] = json!(73);
        target["namespace_ids"] = json!({"owner": 12, "pending_group": 88});
        assert_eq!(transfer(&input, "forge", "ce").unwrap(), "converted");
        input["rounds"]["A"]["state"]["forge"]["namespace_ids"] = Value::Null;
        input["rounds"]["B"]["state"]["ce"]["namespace_ids"] = Value::Null;
        input["exchange"]["forge_to_ce"]["proof"]["namespace_ids"] = Value::Null;
        input["exchange"]["forge_to_ce"]["proof"]["projects"] = Value::Null;
        input["exchange"]["forge_to_ce"]["proof"]["marker"] = Value::Null;
        assert_eq!(transfer(&input, "forge", "ce").unwrap(), "converted");
    }

    #[test]
    fn a_successful_api_pipeline_or_duplicate_event_cannot_prove_a_push() {
        for (field, invalid) in [
            ("deliveries", json!(2)),
            ("iid", json!(2)),
            ("branch", json!("e8-proof-a")),
            ("source", json!("api")),
            ("sha", json!("0".repeat(40))),
        ] {
            let mut input = fixture();
            for side in SIDES {
                input["rounds"]["B"]["state"][side]["supplemental"]["standalone_push"][field] =
                    invalid.clone();
            }
            assert_eq!(
                evaluate(&input)["coverage"]["supplemental"]["B"]["standalone_push"],
                "failed",
                "{field}"
            );
        }
    }

    #[test]
    fn identical_unexpected_schedule_runs_cannot_pass_as_inactive() {
        let mut input = fixture();
        for side in SIDES {
            let checks = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            checks["ci_schedules"]["observed"]["pipelineCounts"] = json!([0, 1]);
        }
        let report = evaluate(&input);
        let inventory = &report["coverage"]["inventory"];
        for (family, id) in [
            ("rest", "POST /projects/:id/pipeline_schedules"),
            ("graphql_operations", "takeOwnership"),
            ("graphql_roots", "Mutation.pipelineScheduleDelete"),
        ] {
            assert_eq!(inventory[family]["contracts"][id]["A"], "covered");
            assert_eq!(inventory[family]["contracts"][id]["B"], "failed");
        }
    }

    #[test]
    fn a_new_dismissal_timestamp_on_retry_fails_the_graphql_mutation() {
        let mut input = fixture();
        for side in SIDES {
            input["rounds"]["B"]["state"][side]["supplemental"]["standalone_readme"]["treeHintRetryUnchanged"] =
                json!(false);
        }
        let report = evaluate(&input);
        let inventory = &report["coverage"]["inventory"];
        for (family, id) in [
            ("graphql_operations", "dismissUserCallout"),
            ("graphql_roots", "Mutation.userCalloutCreate"),
        ] {
            assert_eq!(inventory[family]["contracts"][id]["A"], "covered");
            assert_eq!(inventory[family]["contracts"][id]["B"], "failed");
        }
    }

    #[test]
    fn matching_statuses_do_not_prove_a_restored_profile_or_a_private_release() {
        let mut input = fixture();
        for side in SIDES {
            let checks = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            checks["standalone_profile"]["bioUpdatedAndRestored"] = json!(false);
            checks["standalone_readme"]["chunks"] =
                page_chunks("pages.user_settings.profiles.show");
            checks["standalone_access"]["manifestTag"] = json!("1.0.100");
        }
        let report = evaluate(&input);
        for name in [
            "standalone_profile",
            "standalone_access",
            "standalone_readme",
        ] {
            assert_eq!(report["coverage"]["supplemental"]["B"][name], "failed");
        }
    }

    #[test]
    fn qa_examples_must_come_from_the_benchmarked_ce_revision() {
        let mut input = fixture();
        input["environment"]["clients"]["qa"]["revision"] = json!("f".repeat(40));
        let report = evaluate(&input);
        assert!(
            report["failures"]
                .as_array()
                .unwrap()
                .contains(&json!("missing run ID or invalid build identity"))
        );
    }

    #[test]
    fn qa_credit_requires_the_pinned_example_to_run_on_both_stacks() {
        let input = fixture();
        let id = "./qa/specs/features/api/9_tenant_scale/users_spec.rb[1:1:2]";
        for (field, invalid) in [
            ("id", json!("other")),
            ("started", json!(false)),
            ("mode", json!("upstream_qa_with_preload")),
            ("status", json!("pending")),
            ("status", json!("failed")),
        ] {
            let mut broken = input.clone();
            broken["rounds"]["B"]["state"]["ce"]["qa"][id][field] = invalid;
            let result = evaluate(&broken);
            let contract = &result["coverage"]["inventory"]["qa"]["contracts"][id];
            assert_eq!(contract["A"], "covered");
            assert_eq!(contract["B"], "failed");
            assert!(
                result["failures"]
                    .as_array()
                    .unwrap()
                    .contains(&json!(format!("B: failed QA {id}")))
            );
        }
        let mut missing = input;
        for side in SIDES {
            missing["rounds"]["A"]["state"][side]["qa"][id] = Value::Null;
        }
        assert_eq!(
            evaluate(&missing)["coverage"]["inventory"]["qa"]["A"]["skipped"],
            1
        );
    }

    #[test]
    fn absent_qa_suite_in_round_b_skips_every_assigned_example() {
        let mut input = fixture();
        for side in SIDES {
            let state = &mut input["rounds"]["B"]["state"][side];
            assert!(state.as_object_mut().unwrap().remove("qa").is_some());
        }
        let report = evaluate(&input);
        assert!(report["rounds"]["B"].is_object());
        let suite = &input["rounds"]["A"]["state"]["ce"]["qa"];
        let ids = suite.as_object().unwrap();
        assert!(!ids.is_empty());
        let qa = &report["coverage"]["inventory"]["qa"];
        assert_eq!(qa["A"]["covered"], ids.len());
        assert_eq!(qa["B"]["skipped"], ids.len());
        assert_eq!(qa["B"]["covered"], 0);
        assert_eq!(qa["B"]["missing"], qa["A"]["missing"]);
        let failures = report["failures"].as_array().unwrap();
        for id in ids.keys() {
            assert!(failures.contains(&json!(format!("B: skipped QA {id}"))));
        }
        assert_eq!(report["passed"], false);
    }

    #[test]
    fn revoked_credentials_cannot_mutate_refs_even_when_http_statuses_match() {
        for (field, invalid) in [
            ("sshReadDenied", json!(false)),
            ("sshWriteDenied", json!(false)),
            ("keysRestored", json!(false)),
            ("refsUnchanged", json!(false)),
            ("refs", json!("0".repeat(64))),
        ] {
            let mut input = fixture();
            for side in SIDES {
                input["rounds"]["B"]["state"][side]["supplemental"]["credential_revocation"]
                    [field] = invalid.clone();
            }
            let result = evaluate(&input);
            let checks = &result["coverage"]["supplemental"];
            assert_eq!(checks["A"]["credential_revocation"], "covered");
            assert_eq!(checks["B"]["credential_revocation"], "failed");
        }
    }

    #[test]
    fn public_pages_require_a_signed_out_session_and_admin_rejects_members() {
        let mut input = fixture();
        let pages = &mut input["rounds"]["A"]["state"]["forge"]["browser"];
        pages["recovery/request"]["session"] = json!(200);
        pages["explore/projects"]["hidden"] = json!(false);
        pages["personal/help"]["anonymous"] = json!(302);
        pages["errors/denied"]["status"] = json!(200);
        let report = evaluate(&input);
        assert_eq!(report["coverage"]["inventory"]["web"]["A"]["failed"], 4);
        assert_eq!(report["coverage"]["inventory"]["web"]["B"]["failed"], 0);
    }

    #[test]
    fn browser_cases_match_the_published_routes_and_renderers() {
        let cases: Value = serde_json::from_str(include_str!("../tools/e8/coverage.json")).unwrap();
        let mut cases = cases["browser"].as_object().unwrap().clone();
        for row in include_str!("../tests/fixtures/ce-19.6.2/ce-web-routes.tsv")
            .lines()
            .skip(1)
        {
            let fields: Vec<_> = row.split('\t').collect();
            let id = format!("{}/{}", fields[0], fields[1]);
            if let Some(case) = cases.remove(&id) {
                let role = fields[4];
                let expected = match fields[10] {
                    "upstream" => json!(role),
                    renderer => json!({"role":role, "renderer":renderer}),
                };
                assert_eq!(case, expected, "{id}");
            }
        }
        assert!(cases.is_empty(), "Unknown browser cases: {cases:?}");
    }

    #[test]
    fn browser_evidence_checks_the_page_and_both_roles_in_each_round() {
        let mut input = fixture();
        let page = "repository/new tag";
        for (field, bad) in [
            ("role", json!("reporter")),
            ("hidden", json!(false)),
            ("matched", json!(false)),
            ("outsider", json!(200)),
            ("status", Value::Null),
        ] {
            let mut broken = input.clone();
            for side in SIDES {
                broken["rounds"]["B"]["state"][side]["browser"][page][field] = bad.clone();
            }
            let report = evaluate(&broken);
            assert_eq!(report["coverage"]["inventory"]["web"]["B"]["failed"], 1);
            assert_eq!(
                report["coverage"]["scenarios"]["Web repository/new tag"]["A"],
                "covered"
            );
            assert!(
                report["failures"]
                    .as_array()
                    .unwrap()
                    .contains(&json!("B: failed Web repository/new tag"))
            );
        }
        for side in SIDES {
            input["rounds"]["A"]["state"][side]["browser"][page] = Value::Null;
        }
        assert_eq!(
            evaluate(&input)["coverage"]["inventory"]["web"]["A"]["skipped"],
            1
        );
    }

    #[test]
    fn read_coverage_requires_both_roles_on_both_stacks() {
        let mut input = fixture();
        let route = "GET /projects/:id/repository/branches";
        for key in ["role", "status", "matched", "outsider"] {
            let read = &mut input["rounds"]["B"]["state"]["forge"]["reads"][route];
            let orig = read[key].take();
            let report = evaluate(&input);
            assert_eq!(report["coverage"]["inventory"]["rest"]["B"]["failed"], 1);
            assert_eq!(report["coverage"]["scenarios"][route]["A"], "covered");
            input["rounds"]["B"]["state"]["forge"]["reads"][route][key] = orig;
        }
        for side in SIDES {
            input["rounds"]["B"]["state"][side]["reads"] = Value::Null;
        }
        let report = evaluate(&input);
        assert_eq!(report["coverage"]["scenarios"][route]["B"], "skipped");
    }

    #[test]
    fn matching_delivery_statuses_require_correct_results_in_each_round() {
        let mut input = fixture();
        for side in SIDES {
            let checks = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            checks["release_notes"]["observed"]["tag"] = json!("v1");
            checks["release_links"]["observed"]["deniedUnchanged"] = json!(false);
            checks["release_download"]["observed"]["directUrlMatches"] = json!(false);
            checks["environment_lifecycle"]["observed"]["stopRetryUnchanged"] = json!(false);
        }
        let report = evaluate(&input);
        let extra = &report["coverage"]["supplemental"];
        for name in delivery_observations("B").as_object().unwrap().keys() {
            assert_eq!(extra["A"][name], "covered");
            assert_eq!(extra["B"][name], "failed");
        }
    }

    #[test]
    fn unavailable_pages_never_earn_settings_credit_or_mask_a_policy_check() {
        let mut input = fixture();
        for side in SIDES {
            let a = &mut input["rounds"]["A"]["state"][side]["supplemental"];
            a["pages_settings"] = json!({
                "passed": false, "unavailable": "owner_get_404", "statuses": [200, 404]
            });
            let b = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            b["pages_policy"]["observed"]["levels"][2] = json!("disabled");
            b["pages_settings"]["observed"]["urlRestored"] = json!(false);
        }
        let report = evaluate(&input);
        let extra = &report["coverage"]["supplemental"];
        assert_eq!(extra["A"]["pages_settings"], "skipped");
        assert_eq!(extra["A"]["pages_policy"], "covered");
        assert_eq!(extra["B"]["pages_settings"], "failed");
        assert_eq!(extra["B"]["pages_policy"], "failed");
        assert!(
            report["failures"]
                .as_array()
                .unwrap()
                .contains(&json!("A: Pages API unavailable to both project owners"))
        );
        input["rounds"]["A"]["state"]["forge"]["supplemental"]["pages_settings"]["statuses"] =
            json!([200, 500]);
        assert_eq!(
            evaluate(&input)["coverage"]["supplemental"]["A"]["pages_settings"],
            "failed"
        );
    }

    #[test]
    fn planning_documents_require_both_branches_and_exact_role_evidence() {
        let mut input = fixture();
        for side in SIDES {
            let evidence = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            evidence["group_labels"]["queries"]["BoardLabels"] = Value::Null;
            evidence["project_milestones"]["queries"]["mcpListMilestones"]["outsider_matched"] =
                json!(false);
            evidence["group_milestones"]["queries"]["groupMilestones"]["document_sha256"] =
                json!("0".repeat(64));
        }
        let report = evaluate(&input);
        let docs = &report["coverage"]["inventory"]["graphql_operations"]["contracts"];
        for name in ["BoardLabels", "mcpListMilestones", "groupMilestones"] {
            assert_eq!(docs[name]["A"], "covered");
            assert_eq!(docs[name]["B"], "failed");
        }
        assert_eq!(docs["projectLabels"]["B"], "covered");
        assert_eq!(docs["projectMilestones"]["B"], "covered");
    }

    #[test]
    fn planning_checks_require_the_correct_scope_round_and_empty_final_list() {
        let mut input = fixture();
        for side in SIDES {
            let evidence = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            evidence["group_labels"]["edited"] = json!("E8-planning-A-edited");
            evidence["project_milestones"]["kind"] = json!("group_milestones");
            evidence["group_milestones"]["remaining"] = json!(1);
        }
        let report = evaluate(&input);
        for name in ["group_labels", "project_milestones", "group_milestones"] {
            let checks = &report["coverage"]["supplemental"];
            assert_eq!(checks["A"][name], "covered");
            assert_eq!(checks["B"][name], "failed");
        }
    }

    #[test]
    fn matching_unauthorized_snippet_edits_fail_both_clients() {
        let mut input = fixture();
        for side in SIDES {
            let observed = &mut input["rounds"]["B"]["state"][side]["supplemental"]["personal_snippets"]
                ["observed"];
            observed["privateBytesUnchanged"] = json!(false);
        }
        let report = evaluate(&input);
        for (family, key) in [
            ("rest", "PUT /snippets/:id"),
            ("graphql_roots", "Mutation.updateSnippet"),
            ("graphql_operations", "UpdateSnippet"),
        ] {
            let row = &report["coverage"]["inventory"][family]["contracts"][key];
            assert_eq!(row["A"], "covered");
            assert_eq!(row["B"], "failed");
        }
    }

    #[test]
    fn a_move_that_survives_deletion_cannot_count_as_a_transfer() {
        let mut input = fixture();
        for side in SIDES {
            input["rounds"]["A"]["state"][side]["supplemental"]["project_transfer"]["history"] =
                json!(["personal", "group"]);
        }
        let report = evaluate(&input);
        let contract =
            &report["coverage"]["inventory"]["rest"]["contracts"]["PUT /projects/:id/transfer"];
        assert_eq!(contract["A"], "failed");
        assert_eq!(contract["B"], "covered");
    }

    #[test]
    fn shared_project_requires_capped_access_and_revocation() {
        for (field, value) in [
            ("cap", json!(30)),
            ("canPush", json!(true)),
            ("revoked", json!(false)),
        ] {
            let mut input = fixture();
            input["rounds"]["B"]["state"]["forge"]["supplemental"]["project_share"][field] = value;
            let report = evaluate(&input);
            assert_eq!(
                report["coverage"]["supplemental"]["B"]["project_share"],
                "failed"
            );
        }
    }

    #[test]
    fn matching_statuses_alone_cannot_prove_ci_settings_changes() {
        let mut input = fixture();
        for side in SIDES {
            let checks = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            checks["ci_project_triggers"]["tokenUnchanged"] = json!(false);
            checks["ci_project_variables"]["deniedUnchanged"] = json!(false);
            checks["ci_group_variables"]["round"] = json!("A");
        }
        let result = evaluate(&input);
        let extra = &result["coverage"]["supplemental"];
        for name in [
            "ci_project_triggers",
            "ci_project_variables",
            "ci_group_variables",
        ] {
            assert_eq!(extra["A"][name], "covered");
            assert_eq!(extra["B"][name], "failed");
        }
    }

    #[test]
    fn disposable_issue_evidence_requires_the_right_target_and_cleanup() {
        let mut input = fixture();
        for side in SIDES {
            let checks = &mut input["rounds"]["B"]["state"][side]["supplemental"];
            checks["issue_notes"]["iid"] = json!(3);
            checks["issue_labels"]["observed"]["remaining"] = json!(1);
            checks["issue_todos"]["observed"]["done"] = json!(1);
            checks["issue_discussions"]["observed"]["bodies"] = json!(["Check B reply", "Check B"]);
            checks["issue_reactions"]["statuses"][5] = json!(200);
            checks["graphql_notes"]["round"] = json!("A");
            checks["graphql_reactions"]["observed"]["toggled"] = json!([true, true]);
            checks["graphql_saved_views"]["observed"]["subscriptions"][1] = json!(true);
        }
        let result = evaluate(&input);
        let extra = &result["coverage"]["supplemental"];
        for name in [
            "issue_notes",
            "issue_discussions",
            "issue_reactions",
            "issue_labels",
            "issue_todos",
            "graphql_notes",
            "graphql_reactions",
            "graphql_saved_views",
        ] {
            assert_eq!(extra["A"][name], "covered");
            assert_eq!(extra["B"][name], "failed");
        }
        let inventory = &result["coverage"]["inventory"];
        for (family, id) in [
            ("rest", "POST /projects/:id/issues/:noteable_id/notes"),
            ("graphql_operations", "updateWorkItemNote"),
            ("graphql_roots", "Mutation.awardEmojiToggle"),
            ("graphql_operations", "getNamespaceSavedView"),
            ("graphql_roots", "Mutation.workItemSavedViewSubscribe"),
        ] {
            assert_eq!(inventory[family]["contracts"][id]["A"], "covered");
            assert_eq!(inventory[family]["contracts"][id]["B"], "failed");
        }
    }

    #[test]
    fn matching_unauthorized_writes_fail_the_revocation_check() {
        let mut input = fixture();
        for side in SIDES {
            let check = &mut input["rounds"]["B"]["state"][side]["supplemental"]["revocation"];
            // Both stacks wrongly permit the Reporter to create a branch.
            assert_eq!(check["statuses"][7], 403);
            check["statuses"][7] = json!(201);
        }
        let report = evaluate(&input);
        assert_eq!(
            report["coverage"]["supplemental"]["A"]["revocation"],
            "covered"
        );
        assert_eq!(
            report["coverage"]["supplemental"]["B"]["revocation"],
            "failed"
        );
        assert_eq!(report["coverage"]["inventory"]["rest"]["B"]["failed"], 3);
    }

    #[test]
    fn mapped_rest_checks_exist_in_the_ce_catalog() {
        let catalog: Value = serde_json::from_str(include_str!(
            "../tests/fixtures/ce-19.6.2/ce-19.6.2-registered-routes.json"
        ))
        .unwrap();
        let inventory = coverage(&Value::Null, &mut vec![]);
        let mut seen = std::collections::BTreeSet::new();
        for mapping in inventory["inventory"]["rest"]["mappings"]
            .as_array()
            .unwrap()
        {
            let route = mapping[0].as_str().unwrap();
            assert!(seen.insert(route));
            let (method, path) = route.split_once(' ').unwrap();
            assert!(
                catalog["routes"]
                    .as_array()
                    .unwrap()
                    .contains(&json!([method, path]))
            );
        }
    }
}
