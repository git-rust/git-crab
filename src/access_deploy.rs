use crate::access::{WebError, WebResult, internal};
use axum::http::{HeaderMap, StatusCode, header};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

const UNAUTHORIZED: WebError = WebError(StatusCode::UNAUTHORIZED, "Invalid deploy token");

fn credentials(headers: &HeaderMap) -> Option<(String, [u8; 32])> {
    let (scheme, encoded) = headers
        .get(header::AUTHORIZATION)?
        .to_str()
        .ok()?
        .split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("basic") || encoded.len() > 1024 {
        return None;
    }
    let decoded = STANDARD.decode(encoded).ok()?;
    let (name, token) = std::str::from_utf8(&decoded).ok()?.split_once(':')?;
    token
        .starts_with("gldt-")
        .then(|| (name.to_owned(), Sha256::digest(token.as_bytes()).into()))
}

const ACTIVE: &str = "t.digest=$1 AND coalesce(t.username,'gitlab+deploy-token-'||t.id)=$2
    AND NOT t.revoked AND (t.expires_at IS NULL OR t.expires_at>statement_timestamp())";

pub(crate) async fn repository(
    db: &PgPool,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
) -> WebResult<Option<Uuid>> {
    let Some((username, digest)) = credentials(headers) else {
        return Ok(None);
    };
    sqlx::query_scalar(&format!(
        "SELECT p.id FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
        JOIN deploy_tokens t ON t.project_id=p.api_id OR t.namespace_id=ANY(n.traversal_ids)
        WHERE {ACTIVE} AND p.id=forge_project_for_route($3,$4) AND p.ready
        AND 'read_repository'=ANY(t.scopes) AND forge_repository_code_enabled(p.id)"
    ))
    .bind(digest.as_slice())
    .bind(username)
    .bind(owner)
    .bind(name)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .map(Some)
    .ok_or(UNAUTHORIZED)
}

#[derive(sqlx::FromRow)]
pub(crate) struct Registry {
    pub username: String,
    pub scopes: Vec<String>,
    project_id: Option<Uuid>,
    namespace_id: Option<i64>,
}

impl Registry {
    pub(crate) async fn contains(&self, db: &mut PgConnection, project: Uuid) -> WebResult<bool> {
        sqlx::query_scalar(
            "SELECT ($1 IS NOT NULL AND p.id=$1) OR ($2 IS NOT NULL AND $2=ANY(n.traversal_ids))
            FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$3",
        )
        .bind(self.project_id)
        .bind(self.namespace_id)
        .bind(project)
        .fetch_one(db)
        .await
        .map_err(internal)
    }
    pub(crate) async fn contains_group(
        &self,
        db: &mut PgConnection,
        group: &str,
    ) -> WebResult<bool> {
        sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM namespaces n
             WHERE n.kind='group' AND (n.id=$1 OR n.full_path=$2)
             AND (n.visibility='public' OR $3=ANY(n.traversal_ids)
                  OR EXISTS(SELECT FROM forge_projects p JOIN namespaces pn ON pn.id=p.namespace_id
                            WHERE p.id=$4 AND p.ready AND n.id=ANY(pn.traversal_ids))))",
        )
        .bind(group.parse::<i64>().ok())
        .bind(group)
        .bind(self.namespace_id)
        .bind(self.project_id)
        .fetch_one(db)
        .await
        .map_err(internal)
    }
    pub(crate) fn scope(&self, name: &str) -> bool {
        self.scopes.iter().any(|scope| scope == name)
    }
}

pub(crate) struct PackageCredential {
    username: Option<String>,
    digest: [u8; 32],
}

pub(crate) fn package_credential(headers: &HeaderMap) -> Option<PackageCredential> {
    if let Some((username, digest)) = credentials(headers) {
        return Some(PackageCredential {
            username: Some(username),
            digest,
        });
    }
    let token = headers
        .get("deploy-token")
        .and_then(|value| value.to_str().ok())
        .or_else(|| {
            let (scheme, token) = headers
                .get(header::AUTHORIZATION)?
                .to_str()
                .ok()?
                .split_once(' ')?;
            scheme.eq_ignore_ascii_case("bearer").then_some(token)
        })?;
    if !token.starts_with("gldt-") || token.len() > 512 {
        return None;
    }
    Some(PackageCredential {
        username: None,
        digest: Sha256::digest(token.as_bytes()).into(),
    })
}

const DEPLOY_GRANT: &str = "SELECT coalesce(t.username,'gitlab+deploy-token-'||t.id) AS username,
    t.scopes,p.id AS project_id,t.namespace_id
    FROM deploy_tokens t LEFT JOIN forge_projects p ON p.api_id=t.project_id";

pub(crate) async fn package(
    db: &mut PgConnection,
    credential: PackageCredential,
) -> WebResult<Registry> {
    sqlx::query_as(&format!("{DEPLOY_GRANT}
        WHERE t.digest=$1 AND ($2::text IS NULL OR coalesce(t.username,'gitlab+deploy-token-'||t.id)=$2)
        AND NOT t.revoked AND (t.expires_at IS NULL OR t.expires_at>statement_timestamp()) FOR SHARE OF t"))
        .bind(credential.digest.as_slice()).bind(credential.username).fetch_optional(db).await.map_err(internal)?.ok_or(UNAUTHORIZED)
}

pub(crate) async fn registry(
    db: &mut PgConnection,
    headers: &HeaderMap,
) -> WebResult<Option<Registry>> {
    let Some((username, digest)) = credentials(headers) else {
        return Ok(None);
    };
    sqlx::query_as(&format!("{DEPLOY_GRANT} WHERE {ACTIVE} FOR SHARE OF t"))
        .bind(digest.as_slice())
        .bind(username)
        .fetch_optional(db)
        .await
        .map_err(internal)?
        .map(Some)
        .ok_or(UNAUTHORIZED)
}
