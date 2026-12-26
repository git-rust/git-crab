//! Deliberately separate from Serve. No App creation, migration, key generation,
//! staging cleanup, recovery, SSH listener, Runner routes or queue workers.
use crate::access::{WebResult, internal, missing, validation_actor};
use anyhow::Result;
use axum::{
    Json, Router,
    extract::{Path, State},
    http::HeaderMap,
    routing::get,
};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool};
use std::{net::SocketAddr, time::Duration};

#[derive(Clone)]
struct ReadOnly {
    db: PgPool,
    origin: String,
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
       JOIN projects p ON p.id=a.id WHERE p.api_id=$2 AND p.ready AND forge_repository_code_readable(p.id,$1)")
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
) -> Result<()> {
    let socket = tokio::net::TcpListener::bind(listen).await?;
    let router = Router::new()
        .route("/api/v4/user", get(user))
        .route("/api/v4/projects/{id}", get(project))
        .with_state(ReadOnly {
            db: db.clone(),
            origin,
        });
    eprintln!("Listening on {}", socket.local_addr()?);
    let monitor = async {
        loop {
            tokio::time::timeout(
                Duration::from_secs(3),
                sqlx::query("SELECT 1").execute(&mut *lease),
            )
            .await??;
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    };
    tokio::select! {
        result=monitor=>result,
        result=axum::serve(socket,router)=>Ok(result?),
    }
}
