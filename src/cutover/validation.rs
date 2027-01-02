//! Deliberately separate from Serve. No App creation, migration, key generation,
//! staging cleanup, recovery, SSH listener, Runner routes or queue workers.
use crate::{
    access::{WebError, WebResult, internal, missing, validation_actor},
    health::workers::{Mode, Workers},
};
use anyhow::Result;
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::get,
};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};
use std::{net::SocketAddr, path::PathBuf, sync::Arc, time::Duration};
use uuid::Uuid;

#[derive(Clone)]
struct ReadOnly {
    db: PgPool,
    origin: String,
    repos: Arc<PathBuf>,
    workers: Arc<Workers>,
    checkpoint: Uuid,
}

async fn worker_status(State(state): State<ReadOnly>, headers: HeaderMap) -> WebResult<Response> {
    // All credential and account rows are immutable under the validation
    // lease. Use the same non-touching API authentication as project reads.
    let actor = validation_actor(&state.db, &headers).await?;
    let admin:bool=sqlx::query_scalar(
      "SELECT EXISTS(SELECT FROM accounts WHERE username=$1 AND instance_admin AND NOT blocked AND NOT resource_bot)"
    ).bind(actor).fetch_one(&state.db).await.map_err(internal)?;
    if !admin {
        return Err(WebError(StatusCode::FORBIDDEN, "403 Forbidden"));
    }
    state
        .workers
        .response(&state.db, &state.repos, Mode::Frozen(state.checkpoint))
        .await
}

async fn user(State(state): State<ReadOnly>, headers: HeaderMap) -> WebResult<Json<Value>> {
    let actor = validation_actor(&state.db, &headers).await?;
    let id: i64 =
        sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1 AND NOT blocked")
            .bind(&actor)
            .fetch_optional(&state.db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    Ok(Json(json!({"id":id,"username":actor})))
}

async fn project(
    State(state): State<ReadOnly>,
    Path(id): Path<i64>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    let actor = validation_actor(&state.db, &headers).await?;
    let path:String=sqlx::query_scalar("SELECT p.owner||'/'||p.name FROM forge_readable_projects($1) a
       JOIN forge_projects p ON p.id=a.id WHERE p.api_id=$2 AND p.ready AND forge_repository_code_readable(p.id,$1)")
        .bind(actor).bind(id).fetch_optional(&state.db).await.map_err(internal)?.ok_or_else(missing)?;
    let url = format!("{}{path}", state.origin);
    Ok(Json(
        json!({"id":id,"path_with_namespace":path,"web_url":url,"http_url_to_repo":format!("{url}.git")}),
    ))
}

pub(super) async fn listen(
    db: &PgPool,
    lease: &mut PgConnection,
    listen: SocketAddr,
    origin: String,
    repos: PathBuf,
    checkpoint: Uuid,
) -> Result<()> {
    let socket = tokio::net::TcpListener::bind(listen).await?;
    let workers = Arc::new(Workers::default());
    let router = Router::new()
        .route("/api/v4/admin/worker_status", get(worker_status))
        .route("/api/v4/user", get(user))
        .route("/api/v4/projects/{id}", get(project))
        .with_state(ReadOnly {
            db: db.clone(),
            origin,
            repos: Arc::new(repos),
            workers: workers.clone(),
            checkpoint,
        });
    eprintln!("Listening on {}", socket.local_addr()?);
    let monitor = async {
        loop {
            tokio::time::timeout(
                Duration::from_secs(3),
                sqlx::query("SELECT 1").execute(&mut *lease),
            )
            .await??;
            workers.lease.record(true);
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    };
    tokio::select! {
        result=monitor=>result,
        result=axum::serve(socket,router)=>Ok(result?),
    }
}
