use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{collections::BTreeMap, env, fs, time::Duration};

pub(super) const WORKLOADS: &[(&str, &[&str], usize, usize)] = &[
    (
        "git",
        &[
            "git.https.clone",
            "git.https.push",
            "git.ssh.clone",
            "git.ssh.push",
        ],
        2,
        20,
    ),
    ("api", &["api.history.c1", "api.history.c4"], 8, 80),
    (
        "registry",
        &[
            "registry.generic.publish",
            "registry.generic.download",
            "registry.oci.pull",
            "registry.oci.push",
        ],
        2,
        100,
    ),
    (
        "ui",
        &[
            "ui.issue.denied",
            "ui.issue.open",
            "ui.issue.close",
            "ui.issue.reopen",
        ],
        2,
        20,
    ),
    ("ci", &["ci.pipeline"], 2, 20),
];

fn json_file(name: &str) -> Result<Value> {
    Ok(serde_json::from_slice(
        &fs::read(format!("{name}.json")).context(name.to_owned())?,
    )?)
}

pub(super) fn number(row: &Value, key: &str) -> Result<f64> {
    row[key]
        .as_f64()
        .filter(|v| *v >= 0.)
        .with_context(|| format!("invalid {key}"))
}

pub(super) fn percentiles(values: &mut [f64]) -> Value {
    values.sort_by(f64::total_cmp);
    let at = |p: usize| values[(p * values.len()).div_ceil(100) - 1];
    json!({"p50_ms":at(50),"p95_ms":at(95),"p99_ms":at(99)})
}

pub(super) fn metrics(rows: &[Value], op: &str) -> Result<Value> {
    let column = |key: &str| {
        rows.iter()
            .map(|r| number(r, key))
            .collect::<Result<Vec<_>>>()
    };
    let mut times = column("ms")?;
    let elapsed = if op.starts_with("api.") {
        let clients = match op {
            "api.history.c1" => 1,
            "api.history.c4" => 4,
            _ => anyhow::bail!("unknown API operation"),
        };
        ensure!(
            !times.is_empty() && times.len().is_multiple_of(clients),
            "incomplete API clients"
        );
        let wall = column("wall_ms")?;
        ensure!(
            wall.iter().all(|v| *v == wall[0]),
            "inconsistent wall clock"
        );
        // api::history emits each thread's serial requests together. Restore
        // Instant's nanoseconds before adding or comparing fractional milliseconds.
        let window = Duration::try_from_secs_f64(wall[0] / 1000.)?;
        for client in times.chunks_exact(times.len() / clients) {
            let mut remaining = window;
            for &ms in client {
                remaining = remaining
                    .checked_sub(Duration::try_from_secs_f64(ms / 1000.)?)
                    .context("serial API requests exceed the client wall time")?;
            }
        }
        wall[0]
    } else {
        times.iter().sum()
    };
    ensure!(elapsed > 0.);
    let mut result = percentiles(&mut times);
    result["n"] = json!(rows.len());
    result["errors"] = json!(0);
    result["active_ms"] = json!(elapsed);
    result["ops_per_second"] = json!(1000. * rows.len() as f64 / elapsed);
    if op == "ci.pipeline" {
        for field in [
            "queue_ms",
            "submit_ms",
            "producer_queue_ms",
            "consumer_queue_ms",
        ] {
            result[field] = percentiles(&mut column(field)?);
        }
    }
    Ok(result)
}

fn stage(name: &str, load: bool) -> Result<Value> {
    let mut result = json!({});
    for &(workload, ops, warm, n) in WORKLOADS {
        let file = format!("{name}-{workload}.jsonl");
        let text = fs::read_to_string(&file).context(file.clone())?;
        let mut grouped: BTreeMap<String, Vec<Value>> = BTreeMap::new();
        for line in text.lines() {
            let row: Value = serde_json::from_str(line)?;
            ensure!(row["ok"] == true, "failed sample in {file}");
            let op = row["op"].as_str().context("missing op")?;
            ensure!(ops.contains(&op), "unexpected {op}");
            grouped.entry(op.to_owned()).or_default().push(row);
        }
        for &op in ops {
            let rows = grouped
                .get(op)
                .with_context(|| format!("missing {op} in {file}"))?;
            ensure!(
                rows.len() == if load { n } else { warm },
                "wrong sample count for {op} in {file}"
            );
            result[op] = metrics(rows, op)?;
        }
    }
    Ok(result)
}

// Compare unrounded observations. No tolerance, no averaging across operations.
pub(super) fn budget(ce: &Value, forge: &Value) -> Result<Vec<String>> {
    let mut misses = vec![];
    for (op, a) in ce.as_object().context("expected operation map")? {
        let b = &forge[op];
        if number(b, "p95_ms")? > number(a, "p95_ms")? {
            misses.push(format!("{op}.p95_ms"));
        }
        if number(b, "ops_per_second")? < number(a, "ops_per_second")? {
            misses.push(format!("{op}.ops_per_second"));
        }
        if op == "ci.pipeline"
            && number(&b["queue_ms"], "p95_ms")? > number(&a["queue_ms"], "p95_ms")?
        {
            misses.push("ci.queue.p95_ms".into());
        }
    }
    Ok(misses)
}

fn registry_start_skew() -> Result<Value> {
    let ce = fs::read_to_string("ce-load-registry.jsonl")?;
    let forge = fs::read_to_string("forge-load-registry.jsonl")?;
    let mut skew = vec![];
    // Both files already passed the sample count and success checks in stage().
    for (a, b) in ce.lines().zip(forge.lines()) {
        let a: Value = serde_json::from_str(a)?;
        let b: Value = serde_json::from_str(b)?;
        ensure!(a["op"] == b["op"], "registry order differs");
        skew.push((number(&a, "start_us")? - number(&b, "start_us")?).abs() / 1000.);
    }
    Ok(percentiles(&mut skew))
}

pub(super) fn windows_match(ce: &Value, forge: &Value) -> bool {
    matches!(
        (ce["elapsed_ms"].as_u64(), forge["elapsed_ms"].as_u64()),
        (Some(a), Some(b)) if a.min(b) >= 60_000 && a.abs_diff(b) < 100
    )
}

pub fn report() -> Result<()> {
    env::set_current_dir(std::path::Path::new(&env::var("E7_RUN")?).join("results"))?;
    let mut state = json!({});
    for &(name, ..) in WORKLOADS {
        let base = json_file(&format!("ce-{name}"))?;
        for phase in ["forge", "restart"] {
            ensure!(
                json_file(&format!("{phase}-{name}"))? == base,
                "{phase} {name} mismatch"
            );
        }
        let expected = json_file(&format!("reference-{name}"))?;
        ensure!(
            expected == json_file(&format!("switched-{name}"))?,
            "cutover {name} mismatch"
        );
        state[name] = json!({"paired":base,"switched":expected});
    }
    let ce = stage("ce-load", true)?;
    let forge = stage("forge-load", true)?;
    let mut misses = budget(&ce, &forge)?;
    let mut resources = json!({});
    for window in ["idle", "load"] {
        let ce = json_file(&format!("ce-{window}"))?;
        let forge = json_file(&format!("forge-{window}"))?;
        ensure!(windows_match(&ce, &forge), "mismatched {window} windows");
        for key in ["cpu_ms", "peak_pss_bytes", "mean_pss_bytes"] {
            if number(&forge["total"], key)? > number(&ce["total"], key)? {
                misses.push(format!("{window}.{key}"))
            }
        }
        resources[window] = json!({"ce":ce,"forge":forge});
    }
    let report = json!({
        "passed":misses.is_empty(),"misses":misses,"resources":resources,"state":state,
        "warm":{"ce":stage("ce-warm",false)?,"forge":stage("forge-warm",false)?},
        "load":{"ce":ce,"forge":forge},
        "registry_start_skew": registry_start_skew()?,
        "switch":{"reference":stage("ce-switch",false)?,"forge":stage("switch-switch",false)?},
    });
    println!("{}", serde_json::to_string_pretty(&report)?);
    ensure!(misses.is_empty(), "budget missed: {misses:?}");
    Ok(())
}

#[test]
fn both_process_windows_must_reach_sixty_seconds() {
    let row = |ms: u64| json!({"elapsed_ms":ms});
    assert!(windows_match(&row(60_000), &row(60_099)));
    assert!(!windows_match(&row(60_000), &row(60_100)));
    assert!(!windows_match(&row(59_999), &row(60_000)));
    assert!(!windows_match(&row(60_000), &row(59_999)));
}

#[test]
fn api_wall_time_covers_every_serial_client() {
    let mut rows = vec![json!({"ms":10, "wall_ms":500}); 80];
    assert!(metrics(&rows, "api.history.c1").is_err());
    assert_eq!(
        metrics(&rows, "api.history.c4").unwrap()["ops_per_second"],
        160.
    );

    // The four clients have 20 serial requests each. The overall average
    // still fits the wall time when only the first client's work exceeds it.
    rows[0]["ms"] = json!(310);
    assert_eq!(metrics(&rows, "api.history.c4").unwrap()["active_ms"], 500.);
    rows[0]["ms"] = json!(310.000001);
    assert!(metrics(&rows, "api.history.c4").is_err());

    // Instant is recorded in milliseconds but measures whole nanoseconds.
    let exact = vec![json!({"ms":0.7, "wall_ms":5.6}); 8];
    assert_eq!(metrics(&exact, "api.history.c1").unwrap()["active_ms"], 5.6);
}

#[test]
fn strict_per_operation_budget() {
    let mut samples = (1..=20).map(|i| i as f64).collect::<Vec<_>>();
    assert_eq!(
        percentiles(&mut samples),
        json!({"p50_ms":10.,"p95_ms":19.,"p99_ms":20.})
    );
    let base = json!({"get":{"p95_ms":19.,"ops_per_second":2.}});
    assert!(budget(&base, &base).unwrap().is_empty());
    let worse = json!({"get":{"p95_ms":19.001,"ops_per_second":1.999}});
    assert_eq!(
        budget(&base, &worse).unwrap(),
        ["get.p95_ms", "get.ops_per_second"]
    );
    assert!(budget(&base, &Value::Null).is_err());
}
