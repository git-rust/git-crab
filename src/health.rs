pub(crate) mod phase;
pub(crate) mod workers;

use crate::App;
use axum::{
    Json,
    extract::{ConnectInfo, State},
    http::{StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::Serialize;
use std::{
    io::Write,
    net::SocketAddr,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::Mutex;

#[derive(Clone, Copy, Serialize)]
struct Checks {
    database: bool,
    storage: bool,
}

#[derive(Clone, Default)]
pub struct Probe {
    checks: Arc<Mutex<Option<(Instant, Checks)>>>,
    pub(crate) workers: Arc<workers::Workers>,
}

pub async fn gitlab_health(ConnectInfo(peer): ConnectInfo<SocketAddr>) -> Response {
    let (status, body) = if peer.ip().to_canonical().is_loopback() {
        (StatusCode::OK, "GitLab OK")
    } else {
        (StatusCode::NOT_FOUND, "")
    };
    (status, [(header::CONTENT_TYPE, "text/plain")], body).into_response()
}

pub async fn ready(State(app): State<App>) -> Response {
    // Coalesce simultaneous probes and avoid a filesystem sync for every load balancer request.
    let mut cache = app.probe.checks.lock().await;
    let checks = if let Some((when, checks)) = *cache
        && when.elapsed() < Duration::from_secs(1)
    {
        checks
    } else {
        let db = async {
            tokio::time::timeout(
                Duration::from_secs(2),
                sqlx::query("SELECT id FROM projects LIMIT 0").execute(&app.db),
            )
            .await
            .is_ok_and(|r| r.is_ok())
        };
        let root = app.repos.clone();
        let disk = async {
            // Keep the worker single-flight even if a blocking filesystem takes longer than the HTTP budget.
            let Ok(permit) = app.disk_probe.clone().try_acquire_owned() else {
                return false;
            };
            let work = tokio::task::spawn_blocking(move || -> std::io::Result<()> {
                let _permit = permit;
                let mut file = tempfile::Builder::new()
                    .prefix(".readiness-")
                    .tempfile_in(&*root)?;
                file.write_all(b"ready\n")?;
                file.as_file().sync_data()?;
                file.close()
            });
            tokio::time::timeout(Duration::from_secs(2), work)
                .await
                .is_ok_and(|done| done.is_ok_and(|r| r.is_ok()))
        };
        let (database, storage) = tokio::join!(db, disk);
        let checks = Checks { database, storage };
        *cache = Some((Instant::now(), checks));
        checks
    };
    let status = if checks.database && checks.storage {
        StatusCode::OK
    } else {
        StatusCode::SERVICE_UNAVAILABLE
    };
    let mut response =
        (status, [(header::CACHE_CONTROL, "no-store")], Json(checks)).into_response();
    // A proxy may still be routing to a healthy instance of the previous release.
    if let Ok(revision) = std::env::var("GITCRAB_REVISION")
        && revision.len() == 40
        && revision.bytes().all(|b| b.is_ascii_hexdigit())
        && let Ok(value) = revision.parse()
    {
        response.headers_mut().insert("x-gitcrab-revision", value);
    }
    response
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn gitlab_health_only_accepts_direct_loopback_peers() {
        for (peer, status, body) in [
            ("127.1.2.3:1234", StatusCode::OK, "GitLab OK"),
            ("[::1]:1234", StatusCode::OK, "GitLab OK"),
            ("[::ffff:127.0.0.1]:1234", StatusCode::OK, "GitLab OK"),
            ("192.0.2.1:1234", StatusCode::NOT_FOUND, ""),
        ] {
            let response = gitlab_health(ConnectInfo(peer.parse().unwrap())).await;
            assert_eq!(response.status(), status, "{peer}");
            assert_eq!(response.headers()[header::CONTENT_TYPE], "text/plain");
            let bytes = axum::body::to_bytes(response.into_body(), 9).await.unwrap();
            assert_eq!(&bytes[..], body.as_bytes(), "{peer}");
        }
    }
}
