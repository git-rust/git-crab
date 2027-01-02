use super::{NO_STORE, context};
use crate::{
    App,
    access::{WebResult, internal, missing, random_credential},
    v4::{Pagination, bad_request, input::NestedInput},
};
use axum::{
    Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

const SCOPES: &[&str] = &[
    "read_repository",
    "read_registry",
    "write_registry",
    "read_package_registry",
    "write_package_registry",
    "read_virtual_registry",
    "write_virtual_registry",
];
const BASE: &str =
    "SELECT id,name,coalesce(username,'gitlab+deploy-token-'||id) AS username,scopes,
    expires_at,(expires_at IS NOT NULL AND expires_at <= statement_timestamp()) AS expired,revoked
    FROM deploy_tokens";
const OWNER: &str = "(project_id=(SELECT p.api_id FROM forge_projects p WHERE p.id=$1)
    OR ($1 IS NULL AND project_id IS NULL)) AND namespace_id IS NOT DISTINCT FROM $2";

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/projects/{id}/deploy_tokens", get(list).post(create))
        .route("/groups/{id}/deploy_tokens", get(list).post(create))
        .route(
            "/projects/{id}/deploy_tokens/{token}",
            get(one).delete(remove),
        )
        .route(
            "/groups/{id}/deploy_tokens/{token}",
            get(one).delete(remove),
        )
}

#[derive(sqlx::FromRow)]
struct Token {
    id: i64,
    name: String,
    username: String,
    scopes: Vec<String>,
    expires_at: Option<DateTime<Utc>>,
    expired: bool,
    revoked: bool,
}
impl Token {
    fn json(self) -> Value {
        json!({"id":self.id,"name":self.name,"username":self.username,"scopes":self.scopes,
            "expires_at":self.expires_at.map(|date|date.to_rfc3339_opts(SecondsFormat::Millis,true)),
            "expired":self.expired,"revoked":self.revoked})
    }
}

#[derive(Deserialize)]
struct Filters {
    #[serde(flatten)]
    page: Pagination,
    active: Option<bool>,
}

async fn list(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(filters): Query<Filters>,
) -> WebResult<Response> {
    let page = filters.page.validate()?;
    let (scope, mut tx) = context(&app, &method, &headers, &uri, &id).await?;
    let active = filters.active.unwrap_or_default();
    let filters = " AND (NOT $3 OR (NOT revoked AND (expires_at IS NULL OR expires_at>statement_timestamp())))";
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM deploy_tokens WHERE {OWNER}{filters}"
    ))
    .bind(scope.project)
    .bind(scope.group)
    .bind(active)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let tokens: Vec<Token> = sqlx::query_as(&format!(
        "{BASE} WHERE {OWNER}{filters} ORDER BY id LIMIT $4 OFFSET $5"
    ))
    .bind(scope.project)
    .bind(scope.group)
    .bind(active)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        tokens.into_iter().map(Token::json).collect(),
        total as u64,
    )
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Scopes {
    List(Vec<String>),
    Comma(String),
}

#[derive(Deserialize)]
struct Create {
    name: String,
    username: Option<String>,
    scopes: Scopes,
    expires_at: Option<String>,
}

async fn create(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    NestedInput(input): NestedInput<Create>,
) -> WebResult<Response> {
    let scopes = match input.scopes {
        Scopes::List(scopes) => scopes,
        Scopes::Comma(scopes) => scopes.split(',').map(str::to_owned).collect(),
    };
    if scopes.is_empty() || scopes.iter().any(|scope| !SCOPES.contains(&scope.as_str())) {
        return Err(bad_request("Invalid deploy token scopes"));
    }
    if input.name.trim().is_empty()
        || input.name.chars().count() > 255
        || input.name.chars().any(char::is_control)
    {
        return Err(bad_request("Invalid deploy token name"));
    }
    if input.username.as_deref().is_some_and(|name| {
        name.is_empty()
            || name.len() > 255
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".+_-".contains(&b))
    }) {
        return Err(bad_request("Invalid deploy token username"));
    }
    let expires = input.expires_at.as_deref().map(expiry).transpose()?;
    let (scope, mut tx) = context(&app, &method, &headers, &uri, &id).await?;
    let (secret, digest) = random_credential("gldt-");
    let token_id: i64 = sqlx::query_scalar(
        "INSERT INTO deploy_tokens(project_id,namespace_id,name,username,digest,scopes,expires_at)
         SELECT p.api_id,$2,$3,$4,$5,$6,$7 FROM (VALUES ($1::uuid)) target(id)
         LEFT JOIN forge_projects p ON p.id=target.id
         WHERE target.id IS NULL OR p.id IS NOT NULL RETURNING id",
    )
    .bind(scope.project)
    .bind(scope.group)
    .bind(input.name)
    .bind(input.username)
    .bind(digest.as_slice())
    .bind(
        SCOPES
            .iter()
            .filter(|scope| scopes.iter().any(|s| s == **scope))
            .copied()
            .collect::<Vec<_>>(),
    )
    .bind(expires)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let mut token: Value = sqlx::query_as::<_, Token>(&format!("{BASE} WHERE {OWNER} AND id=$3"))
        .bind(scope.project)
        .bind(scope.group)
        .bind(token_id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?
        .json();
    tx.commit().await.map_err(internal)?;
    token["token"] = json!(secret);
    Ok((StatusCode::CREATED, NO_STORE, Json(token)).into_response())
}

fn expiry(value: &str) -> WebResult<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(value)
        .map(|date| date.with_timezone(&Utc))
        .or_else(|_| {
            chrono::NaiveDate::parse_from_str(value, "%Y-%m-%d")
                .map(|date| date.and_time(chrono::NaiveTime::MIN).and_utc())
        })
        .map_err(|_| bad_request("Invalid deploy token expiration"))
}

async fn one(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, token)): Path<(String, i64)>,
) -> WebResult<Response> {
    let (scope, mut tx) = context(&app, &method, &headers, &uri, &id).await?;
    let row: Token = sqlx::query_as(&format!("{BASE} WHERE {OWNER} AND id=$3"))
        .bind(scope.project)
        .bind(scope.group)
        .bind(token)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    Ok(Json(row.json()).into_response())
}

async fn remove(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, token)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    let (scope, mut tx) = context(&app, &method, &headers, &uri, &id).await?;
    let result = sqlx::query(&format!(
        "UPDATE deploy_tokens SET revoked=true WHERE {OWNER} AND id=$3"
    ))
    .bind(scope.project)
    .bind(scope.group)
    .bind(token)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    if result.rows_affected() == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
