//! Fixed-cardinality operator signals. Status sampling is independent of
//! readiness and never runs on request or publication paths for other users.
use crate::{
    App,
    access::{WebError, WebResult, internal},
};
use axum::{
    Json,
    http::{StatusCode, header},
    response::{IntoResponse, Response},
};
use chrono::Utc;
use serde_json::{Value, json};
use sqlx::PgPool;
use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicI64, AtomicU64, Ordering::Relaxed},
    },
    time::{Duration, Instant, SystemTime},
};
use tokio::sync::Mutex;
use uuid::Uuid;

pub(crate) const TRANSFER_LIMIT: usize = 8;
const MAX_ENTRIES: usize = 2048;
const BUSY: WebError = WebError(StatusCode::SERVICE_UNAVAILABLE, "Worker status unavailable");

#[derive(Default)]
pub(crate) struct Workers {
    pub push: Heartbeat,
    pub ci: Heartbeat,
    pub webhook: Heartbeat,
    pub system_webhook: Heartbeat,
    pub rebase: Heartbeat,
    pub ci_child: Heartbeat,
    pub ci_delayed: Heartbeat,
    pub ci_merge_request: Heartbeat,
    pub schedule: Heartbeat,
    pub mail: Heartbeat,
    pub integration: Heartbeat,
    pub export: Heartbeat,
    pub housekeeping: Heartbeat,
    pub removal: Heartbeat,
    pub package_cleanup: Heartbeat,
    pub registry_cleanup: Heartbeat,
    pub lease: Heartbeat,
    snapshot: Mutex<Option<(Instant, Value)>>,
    disk: Arc<Mutex<()>>,
}

pub(crate) struct Heartbeat {
    started: i64,
    success: AtomicI64,
    errors: AtomicU64,
}

impl Default for Heartbeat {
    fn default() -> Self {
        Self {
            started: Utc::now().timestamp(),
            success: AtomicI64::new(0),
            errors: AtomicU64::new(0),
        }
    }
}

impl Heartbeat {
    pub(crate) fn record(&self, ok: bool) {
        if ok {
            self.success.store(Utc::now().timestamp(), Relaxed);
        } else {
            self.errors.fetch_add(1, Relaxed);
        }
    }

    pub(crate) fn observe<T, E>(&self, result: Result<T, E>) -> Result<T, E> {
        self.record(result.is_ok());
        result
    }

    fn summary(&self, sample: &Sample, now: i64, grace: i64, truncated: bool) -> Value {
        let success = self.success.load(Relaxed);
        let last = (success != 0).then_some(success);
        let age = now.saturating_sub(last.unwrap_or(self.started)).max(0);
        let state = if age > grace {
            "stalled"
        } else if sample
            .oldest_uncertain_age_seconds
            .is_some_and(|age| age > 60)
        {
            "reconcile"
        } else if sample
            .oldest_pending_age_seconds
            .is_some_and(|age| age > 300)
        {
            if sample.queue == "ci" {
                "runner_wait"
            } else {
                "stalled"
            }
        } else if last.is_none() {
            "starting"
        } else if sample.depth > 0 || sample.uncertain > 0 {
            "pending"
        } else if sample.running > 0 {
            "running"
        } else if truncated {
            "partial"
        } else {
            "idle"
        };
        json!({
            "state":state,
            "depth":sample.depth,
            "running":sample.running,
            "uncertain":sample.uncertain,
            "oldest_uncertain_age_seconds":sample.oldest_uncertain_age_seconds,
            "oldest_pending_age_seconds":sample.oldest_pending_age_seconds,
            "retries":sample.retries,
            "terminal_failures":sample.terminal_failures,
            "last_success_unix_seconds":last,
            "cycle_errors":self.errors.load(Relaxed),
            "truncated":truncated,
        })
    }
}

#[derive(Default, sqlx::FromRow)]
struct Sample {
    queue: String,
    depth: i64,
    running: i64,
    uncertain: i64,
    oldest_uncertain_age_seconds: Option<i64>,
    oldest_pending_age_seconds: Option<i64>,
    retries: i64,
    terminal_failures: i64,
}

// Inspect file names and metadata only. A malformed receipt or a deployment
// with many repositories must not turn a status request into a replay.
fn push_sample(root: &Path) -> io::Result<(Sample, bool)> {
    let mut sample = Sample::default();
    let mut remaining = MAX_ENTRIES;
    let now = SystemTime::now();
    for entry in fs::read_dir(root)? {
        if remaining == 0 {
            return Ok((sample, true));
        }
        remaining -= 1;
        let repo = entry?;
        if !repo.file_type()?.is_dir()
            || repo
                .file_name()
                .to_str()
                .and_then(|s| s.strip_suffix(".git"))
                .and_then(|id| Uuid::parse_str(id).ok())
                .is_none()
        {
            continue;
        }
        let dir = repo.path().join(crate::push_events::PENDING);
        for pending in [&dir, &dir.join("prepared")] {
            let entries = match fs::read_dir(pending) {
                Ok(entries) => entries,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) => return Err(error),
            };
            for entry in entries {
                if remaining == 0 {
                    return Ok((sample, true));
                }
                remaining -= 1;
                let entry = entry?;
                let name = entry.file_name();
                let Some(name) = name.to_str() else {
                    continue;
                };
                if Uuid::parse_str(name).is_err()
                    && !(name.len() == 64 && name.bytes().all(|b| b.is_ascii_hexdigit()))
                {
                    continue;
                }
                let metadata = match entry.metadata() {
                    Ok(meta) if meta.is_file() => meta,
                    Ok(_) => continue,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                    Err(error) => return Err(error),
                };
                let age = now
                    .duration_since(metadata.modified()?)
                    .unwrap_or_default()
                    .as_secs();
                sample.depth += 1;
                sample.oldest_pending_age_seconds =
                    sample.oldest_pending_age_seconds.max(Some(age as i64));
            }
        }
    }
    Ok((sample, false))
}

pub(crate) enum Mode {
    Serving { transfers: usize, registry: bool },
    Frozen(Uuid),
}

impl Workers {
    async fn sample(&self, db: &PgPool, repos: &Arc<PathBuf>, mode: Mode) -> WebResult<Value> {
        let mut cache = self.snapshot.lock().await;
        if let Some((at, value)) = &*cache
            && at.elapsed() < Duration::from_secs(2)
        {
            return Ok(value.clone());
        }
        let mut tx = db.begin().await.map_err(internal)?;
        sqlx::query(
            "SELECT set_config('statement_timeout','750ms',true),set_config('jit','off',true)",
        )
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
        let samples: Vec<Sample> = sqlx::query_as(include_str!("workers.sql"))
            .fetch_all(&mut *tx)
            .await
            .map_err(|_| BUSY)?;
        tx.rollback().await.map_err(internal)?;
        let root = repos.clone();
        let guard = self.disk.clone().try_lock_owned().map_err(|_| BUSY)?;
        let (mut push, partial) = tokio::task::spawn_blocking(move || {
            let _guard = guard;
            push_sample(&root)
        })
        .await
        .map_err(internal)?
        .map_err(|_| BUSY)?;
        let now = Utc::now().timestamp();
        push.retries = self.push.errors.load(Relaxed) as i64;
        let mut queues = json!({"push":self.push.summary(&push,now,180,partial)});
        for sample in samples {
            let (beat, grace) = match sample.queue.as_str() {
                "ci" => (&self.ci, 90),
                "webhook" => (&self.webhook, 60),
                "system_webhook" => (&self.system_webhook, 60),
                "rebase" => (&self.rebase, 120),
                "ci_child" => (&self.ci_child, 120),
                "ci_delayed" => (&self.ci_delayed, 90),
                "ci_merge_request" => (&self.ci_merge_request, 120),
                "schedule" => (&self.schedule, 90),
                "mail" => (&self.mail, 60),
                "integration" => (&self.integration, 60),
                "export" => (&self.export, 300),
                "housekeeping" => (&self.housekeeping, 300),
                "removal" => (&self.removal, 180),
                "package_cleanup" => (&self.package_cleanup, 180),
                "registry_cleanup" => (&self.registry_cleanup, 180),
                _ => return Err(BUSY),
            };
            let truncated = sample.depth > 1000 || sample.uncertain > 1000 || sample.running > 1000;
            queues[&sample.queue] = beat.summary(&sample, now, grace, truncated);
        }
        let lease = self.lease.success.load(Relaxed);
        let (phase, checkpoint, transfers, limit) = match mode {
            Mode::Serving {
                transfers,
                registry,
            } => {
                if !registry {
                    queues["registry_cleanup"]["state"] = json!("disabled");
                }
                ("serving", None, transfers, TRANSFER_LIMIT)
            }
            Mode::Frozen(id) => {
                for queue in queues
                    .as_object_mut()
                    .expect("fixed queue map")
                    .values_mut()
                {
                    queue["state"] = json!("paused");
                }
                ("validate", Some(id), 0, 0)
            }
        };
        let value = json!({"sampled_at_unix_seconds":now,"phase":phase,
            "checkpoint":checkpoint,"workers_paused":checkpoint.is_some(),
            "lease_last_success_unix_seconds":(lease>0).then_some(lease),
            "active_transfers":transfers,"transfer_limit":limit,"queues":queues});
        *cache = Some((Instant::now(), value.clone()));
        Ok(value)
    }

    pub(crate) async fn response(
        &self,
        db: &PgPool,
        repos: &Arc<PathBuf>,
        mode: Mode,
    ) -> WebResult<Response> {
        let value = tokio::time::timeout(Duration::from_secs(2), self.sample(db, repos, mode))
            .await
            .map_err(|_| BUSY)??;
        Ok(([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response())
    }
}

pub(crate) async fn response(app: &App) -> WebResult<Response> {
    let transfers = TRANSFER_LIMIT.saturating_sub(app.transfers.available_permits());
    app.probe
        .workers
        .response(
            &app.db,
            &app.repos,
            Mode::Serving {
                transfers,
                registry: app.registry_signer.is_some() && app.registry_api_url.is_some(),
            },
        )
        .await
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn inflight_delivery_is_distinct_from_an_aging_unresolved_claim() {
        let beat = Heartbeat::default();
        let now = beat.started;
        beat.success.store(now, Relaxed);
        let mut sample = Sample {
            uncertain: 1,
            oldest_uncertain_age_seconds: Some(60),
            ..Sample::default()
        };
        assert_eq!(beat.summary(&sample, now, 60, false)["state"], "pending");
        sample.oldest_uncertain_age_seconds = Some(61);
        assert_eq!(beat.summary(&sample, now, 60, false)["state"], "reconcile");
        assert_eq!(
            beat.summary(&sample, now + 61, 60, false)["state"],
            "stalled"
        );
        let jobs = Sample {
            running: 1,
            ..Sample::default()
        };
        assert_eq!(beat.summary(&jobs, now, 60, false)["state"], "running");
        assert!(beat.observe(Err::<(), _>("temporary")).is_err());
        assert_eq!(beat.summary(&jobs, now, 60, false)["cycle_errors"], 1);
    }

    #[test]
    fn receipt_scan_stops_at_the_directory_budget() {
        let root = tempfile::tempdir().unwrap();
        let dir = root
            .path()
            .join(format!("{}.git", Uuid::new_v4()))
            .join(crate::push_events::PENDING);
        fs::create_dir_all(&dir).unwrap();
        for _ in 0..MAX_ENTRIES {
            fs::write(dir.join(Uuid::new_v4().to_string()), b"private").unwrap();
        }
        let (sample, truncated) = push_sample(root.path()).unwrap();
        assert!(truncated);
        assert_eq!(sample.depth, MAX_ENTRIES as i64 - 1);
        assert!(sample.oldest_pending_age_seconds.is_some());
    }

    #[test]
    fn idle_worker_runner_wait_and_stopped_worker_are_distinct() {
        let beat = Heartbeat::default();
        let mut sample = Sample {
            queue: "ci".to_owned(),
            ..Sample::default()
        };
        let now = beat.started;
        assert_eq!(beat.summary(&sample, now, 90, false)["state"], "starting");
        beat.success.store(now, Relaxed);
        assert_eq!(beat.summary(&sample, now, 90, false)["state"], "idle");
        assert_eq!(beat.summary(&sample, now, 90, true)["state"], "partial");
        sample.depth = 1;
        sample.oldest_pending_age_seconds = Some(301);
        assert_eq!(
            beat.summary(&sample, now, 90, false)["state"],
            "runner_wait"
        );
        beat.record(false);
        let stalled = beat.summary(&sample, now + 91, 90, false);
        assert_eq!(stalled["state"], "stalled");
        assert_eq!(stalled["cycle_errors"], 1);
        assert_eq!(stalled["last_success_unix_seconds"], now);
        beat.record(true);
        assert_eq!(
            beat.summary(&Sample::default(), now + 92, 180, false)["state"],
            "idle"
        );
    }
}
