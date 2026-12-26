use crate::{
    App,
    access::{WebError, WebResult, identify, internal, missing},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, Utc};
use russh::keys::{Algorithm, HashAlg, PublicKey};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

pub(crate) mod settings;

#[derive(Clone, Copy, Serialize, Deserialize, Default, PartialEq, Eq, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub(crate) enum Usage {
    Auth,
    Signing,
    #[default]
    AuthAndSigning,
}

#[derive(Serialize, sqlx::FromRow)]
pub struct Key {
    id: Uuid,
    #[serde(skip)]
    api_id: i64,
    title: String,
    fingerprint: String,
    public_key: Option<String>,
    created_at: Option<DateTime<Utc>>,
    last_used_at: Option<DateTime<Utc>>,
    expires_at: Option<DateTime<Utc>>,
    usage_type: Usage,
}
pub(crate) const FIELDS: &str =
    "id,api_id,title,fingerprint,public_key,created_at,last_used_at,expires_at,usage_type";
impl Key {
    pub(crate) fn v4(self) -> serde_json::Value {
        serde_json::json!({"id":self.api_id,"title":self.title,"key":self.public_key,"created_at":self.created_at,
        "last_used_at":self.last_used_at,"expires_at":self.expires_at,"usage_type":self.usage_type})
    }
}
#[derive(Deserialize)]
pub struct NewKey {
    title: String,
    #[serde(alias = "key")]
    public_key: String,
    #[serde(default)]
    usage_type: Usage,
    #[serde(default, deserialize_with = "expiry")]
    expires_at: Option<DateTime<Utc>>,
}

pub(crate) fn expiry<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> Result<Option<DateTime<Utc>>, D::Error> {
    Option::<String>::deserialize(d)?
        .map(|value| {
            if let Ok(t) = DateTime::parse_from_rfc3339(&value) {
                return Ok(t.to_utc());
            }
            date_at_midnight(&value).map_err(serde::de::Error::custom)
        })
        .transpose()
}

fn date_at_midnight(value: &str) -> Result<DateTime<Utc>, chrono::ParseError> {
    chrono::NaiveDate::parse_from_str(value, "%Y-%m-%d")
        .map(|day| day.and_time(chrono::NaiveTime::MIN).and_utc())
}

pub(crate) fn supported(public: &PublicKey) -> bool {
    match public.algorithm() {
        Algorithm::Ed25519 | Algorithm::Ecdsa { .. } => true,
        Algorithm::Rsa { .. } => public
            .key_data()
            .rsa()
            .is_some_and(|rsa| (2048..=8192).contains(&rsa.key_size())),
        _ => false,
    }
}

pub(crate) fn material(public: &PublicKey) -> WebResult<String> {
    let mut safe = public.clone();
    safe.set_comment("");
    Ok(safe.to_openssh().map_err(internal)?.trim_end().to_owned())
}

pub(crate) fn validate_title(title: &str) -> WebResult<&str> {
    let title = title.trim();
    if title.is_empty() || title.len() > 128 || title.chars().any(char::is_control) {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Invalid SSH key or title",
        ));
    }
    Ok(title)
}

pub(crate) fn validate_material(
    title: &str,
    public_key: &str,
    expires_at: Option<DateTime<Utc>>,
) -> WebResult<(String, String)> {
    validate_title(title)?;
    validate_public_material(public_key, expires_at)
}

pub(crate) fn validate_public_material(
    public_key: &str,
    validate_future_expiry: Option<DateTime<Utc>>,
) -> WebResult<(String, String)> {
    if public_key.len() > 8192 {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Invalid SSH key or title",
        ));
    }
    if validate_future_expiry.is_some_and(|date| date <= Utc::now()) {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "SSH key expiration must be in the future",
        ));
    }
    let public = PublicKey::from_openssh(public_key.trim())
        .map_err(|_| WebError(StatusCode::BAD_REQUEST, "Expected an OpenSSH public key"))?;
    if !supported(&public) {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Expected Ed25519, ECDSA or 2048–8192 bit RSA",
        ));
    }
    Ok((
        public.fingerprint(HashAlg::Sha256).to_string(),
        material(&public)?,
    ))
}

pub async fn list(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Vec<Key>>> {
    let user = identify(&app.db, &headers).await?;
    sqlx::query_as(&format!(
        "SELECT {FIELDS} FROM ssh_keys WHERE username=$1 AND NOT deploy ORDER BY title,id"
    ))
    .bind(user)
    .fetch_all(&app.db)
    .await
    .map(Json)
    .map_err(internal)
}
pub async fn add(
    State(app): State<App>,
    headers: HeaderMap,
    Json(input): Json<NewKey>,
) -> WebResult<(StatusCode, Json<Key>)> {
    let (user, digest) = crate::access::authenticated_token(&app.db, &headers).await?;
    Ok((
        StatusCode::CREATED,
        Json(register(&app.db, &user, &digest, input).await?),
    ))
}
pub(crate) async fn register(
    db: &sqlx::PgPool,
    user: &str,
    digest: &[u8; 32],
    input: NewKey,
) -> WebResult<Key> {
    let (fingerprint, public) =
        validate_material(&input.title, &input.public_key, input.expires_at)?;
    let mut tx = db.begin().await.map_err(internal)?;
    crate::access::lock_token(&mut tx, user, digest).await?;
    let key = sqlx::query_as(&format!(
        "INSERT INTO ssh_keys(id,username,title,fingerprint,public_key,expires_at,usage_type)
        VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(fingerprint) DO NOTHING RETURNING {FIELDS}"
    ))
    .bind(Uuid::new_v4())
    .bind(user)
    .bind(input.title.trim())
    .bind(fingerprint)
    .bind(public)
    .bind(input.expires_at)
    .bind(input.usage_type)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::CONFLICT, "Key already registered"))?;
    tx.commit().await.map_err(internal)?;
    Ok(key)
}
pub async fn remove(
    State(app): State<App>,
    Path(id): Path<Uuid>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let (user, digest) = crate::access::authenticated_token(&app.db, &headers).await?;
    delete(&app.db, &user, &digest, KeyId::Native(id)).await
}
pub(crate) enum KeyId {
    Native(Uuid),
    Number(i64),
}
pub(crate) async fn delete(
    db: &sqlx::PgPool,
    user: &str,
    digest: &[u8; 32],
    id: KeyId,
) -> WebResult<StatusCode> {
    let mut tx = db.begin().await.map_err(internal)?;
    crate::access::lock_token(&mut tx, user, digest).await?;
    let query = match id {
        KeyId::Native(uuid) => {
            sqlx::query("DELETE FROM ssh_keys WHERE username=$1 AND id=$2 AND NOT deploy")
                .bind(user)
                .bind(uuid)
        }
        KeyId::Number(n) => {
            sqlx::query("DELETE FROM ssh_keys WHERE username=$1 AND api_id=$2 AND NOT deploy")
                .bind(user)
                .bind(n)
        }
    };
    if query
        .execute(&mut *tx)
        .await
        .map_err(internal)?
        .rows_affected()
        == 0
    {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Serialize)]
pub struct Account {
    username: String,
    ssh: Option<crate::ssh::Info>,
}
pub async fn account(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Account>> {
    Ok(Json(Account {
        username: identify(&app.db, &headers).await?,
        ssh: app.ssh_info,
    }))
}
