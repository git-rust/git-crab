use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, registry_token},
};
use anyhow::{Context, Result, ensure};
use axum::{
    Json,
    extract::{RawQuery, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use ring::{
    rand::SystemRandom,
    signature::{RSA_PKCS1_SHA256, RsaKeyPair},
};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, path::Path, sync::LazyLock};
use x509_cert::{
    Certificate,
    der::{DecodePem, Encode, SecretDocument, zeroize::Zeroizing},
};

const SERVICE: &str = "container_registry";
const TTL_SECONDS: i64 = 300;
const MAX_REPOSITORIES: usize = 16;
static REPOSITORY: LazyLock<regex::Regex> = LazyLock::new(|| {
    regex::Regex::new(r"\A[a-z0-9]+(?:(?:[._/]|__|-+)[a-z0-9]+)*\z").expect("repository pattern")
});

pub(crate) fn valid_repository(name: &str) -> bool {
    name.len() <= 255 && name.contains('/') && REPOSITORY.is_match(name)
}

pub(crate) fn public_origin(value: &str) -> Result<Box<url::Url>, String> {
    let origin = crate::v4::public_origin(value)?;
    let authority = value
        .split_once("://")
        .map_or("", |(_, authority)| authority);
    let authority = authority.strip_suffix('/').unwrap_or(authority);
    if authority.is_empty()
        || authority.contains(['/', '\\', '@'])
        || authority
            .chars()
            .any(|c| c.is_whitespace() || c.is_control())
    {
        return Err("expected an HTTP(S) registry origin without credentials or path".into());
    }
    Ok(Box::new(origin))
}

pub(crate) struct Signer {
    key: RsaKeyPair,
    issuer: String,
    header: String,
}

impl Signer {
    pub(crate) fn load(key: &Path, certificate: &Path, issuer: String) -> Result<Self> {
        ensure!(
            !issuer.trim().is_empty()
                && issuer.len() <= 128
                && !issuer.chars().any(char::is_control),
            "invalid registry token issuer"
        );
        let pem =
            Zeroizing::new(std::fs::read_to_string(key).context("read registry signing key")?);
        let (label, der) =
            SecretDocument::from_pem(pem.trim()).context("invalid registry key PEM")?;
        let key = match label {
            "PRIVATE KEY" => RsaKeyPair::from_pkcs8(der.as_bytes()),
            "RSA PRIVATE KEY" => RsaKeyPair::from_der(der.as_bytes()),
            _ => anyhow::bail!("expected a PKCS #8 or PKCS #1 RSA private key in PEM format"),
        }
        .map_err(|_| anyhow::anyhow!("invalid registry RSA signing key"))?;
        let pem = std::fs::read(certificate).context("read registry signing certificate")?;
        let cert =
            Certificate::from_pem(&pem).context("invalid registry signing certificate PEM")?;
        let public = cert.tbs_certificate().subject_public_key_info();
        ensure!(
            public.subject_public_key.as_bytes() == Some(key.public().as_ref()),
            "registry signing certificate does not match the RSA private key"
        );
        // The registry uses libtrust key IDs derived from the DER SubjectPublicKeyInfo.
        let thumbprint = Sha256::digest(public.to_der()?);
        let encoded = data_encoding::BASE32_NOPAD.encode(&thumbprint[..30]);
        let (groups, _) = encoded.as_bytes().as_chunks::<4>();
        let kid = groups
            .iter()
            .map(|group| std::str::from_utf8(group).expect("base32 is ASCII"))
            .collect::<Vec<_>>()
            .join(":");
        let header = URL_SAFE_NO_PAD.encode(serde_json::to_vec(
            &serde_json::json!({"alg":"RS256","typ":"JWT","kid":kid}),
        )?);
        Ok(Self {
            key,
            issuer,
            header,
        })
    }

    fn token(&self, user: &str, access: Vec<Grant>) -> Result<String> {
        let now = chrono::Utc::now().timestamp();
        let body = serde_json::json!({"iss": self.issuer, "aud": SERVICE, "sub": user,
            "iat": now, "nbf": now - 5, "exp": now + TTL_SECONDS,
            "jti": uuid::Uuid::new_v4(), "access": access});
        let unsigned = format!(
            "{}.{}",
            self.header,
            URL_SAFE_NO_PAD.encode(serde_json::to_vec(&body)?)
        );
        let mut signature = vec![0u8; self.key.public().modulus_len()];
        self.key
            .sign(
                &RSA_PKCS1_SHA256,
                &SystemRandom::new(),
                unsigned.as_bytes(),
                &mut signature,
            )
            .map_err(|_| anyhow::anyhow!("registry token signing failed"))?;
        Ok(format!("{unsigned}.{}", URL_SAFE_NO_PAD.encode(signature)))
    }
}

#[derive(Default)]
struct Actions {
    pull: bool,
    push: bool,
    delete: bool,
}

fn requested(query: &str) -> WebResult<BTreeMap<String, Actions>> {
    if query.len() > 4096 {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Registry token query is too long",
        ));
    }
    let mut service = None;
    let mut repositories = BTreeMap::<String, Actions>::new();
    for (key, value) in url::form_urlencoded::parse(query.as_bytes()) {
        if key == "service" {
            if service.replace(value).is_some() {
                return Err(WebError(
                    StatusCode::BAD_REQUEST,
                    "Duplicate registry token service",
                ));
            }
            continue;
        }
        if key != "scope" {
            continue;
        }
        for scope in value.split_ascii_whitespace() {
            let Some((name, actions)) = scope
                .strip_prefix("repository:")
                .and_then(|s| s.split_once(':'))
            else {
                continue;
            };
            if !valid_repository(name) {
                continue;
            }
            let requested = repositories.entry(name.to_owned()).or_default();
            for action in actions.split(',') {
                requested.pull |= action == "pull";
                requested.push |= action == "push";
                requested.delete |= action == "delete";
            }
        }
    }
    if service.as_deref() != Some(SERVICE) {
        return Err(WebError(
            StatusCode::NOT_FOUND,
            "Unknown registry token service",
        ));
    }
    if repositories.len() > MAX_REPOSITORIES {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Too many repositories in registry token request",
        ));
    }
    Ok(repositories)
}

#[derive(Serialize, sqlx::FromRow)]
struct Metadata {
    project_path: String,
    project_id: i64,
    root_namespace_id: i64,
}

#[derive(Serialize)]
struct Grant {
    #[serde(rename = "type")]
    kind: &'static str,
    name: String,
    actions: Vec<&'static str>,
    meta: serde_json::Value,
}

#[derive(sqlx::FromRow)]
struct Project {
    id: uuid::Uuid,
    #[sqlx(flatten)]
    meta: Metadata,
    role: Option<String>,
    writable: bool,
    readable: bool,
}

async fn project(
    db: &mut sqlx::PgConnection,
    user: &str,
    path: &str,
) -> WebResult<Option<Project>> {
    // CE considers the image path and at most two appended repository components.
    let mut paths = vec![path];
    paths.extend(
        path.rmatch_indices('/')
            .take(2)
            .map(|(pos, _)| &path[..pos])
            .filter(|p| p.contains('/')),
    );
    sqlx::query_as("SELECT p.id,r.full_path AS project_path,p.api_id AS project_id,n.traversal_ids[1] AS root_namespace_id,
            a.role,(NOT p.archived AND NOT forge_group_archived(p.namespace_id)) AS writable,
            (a.role IN ('reader','writer','maintainer','owner')
                OR (p.container_registry_access_level='enabled' AND
                     (p.visibility='public' OR (p.visibility='internal' AND forge_can_read_internal($1))))) IS TRUE AS readable
        FROM namespace_routes r JOIN forge_projects p ON p.id=r.project_id JOIN namespaces n ON n.id=p.namespace_id
        LEFT JOIN project_access a ON a.id=p.id AND a.actor=$1
        WHERE r.full_path=ANY($2) AND p.ready AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) AND p.container_registry_access_level<>'disabled'
        ORDER BY length(r.full_path) DESC LIMIT 1 FOR SHARE OF p")
        .bind(user).bind(paths).fetch_optional(db).await.map_err(internal)
}

pub(crate) async fn repository_pull_token(
    app: &App,
    actor: &str,
    name: &str,
    project_id: uuid::Uuid,
) -> WebResult<String> {
    let signer = app
        .registry_signer
        .as_ref()
        .ok_or_else(crate::access::missing)?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let project = project(&mut db, actor, name)
        .await?
        .filter(|project| project.id == project_id && project.readable)
        .ok_or_else(crate::access::missing)?;
    let subject = if actor.is_empty() {
        "forge-registry-reader"
    } else {
        actor
    };
    signer
        .token(
            subject,
            vec![Grant {
                kind: "repository",
                name: name.to_owned(),
                actions: vec!["pull"],
                meta: serde_json::to_value(project.meta).map_err(internal)?,
            }],
        )
        .map_err(internal)
}

pub(crate) async fn repository_maintenance_read_token(
    signer: &Signer,
    db: &mut sqlx::PgConnection,
    name: &str,
    project_id: uuid::Uuid,
) -> WebResult<String> {
    let project = project(db, "", name)
        .await?
        .filter(|project| project.id == project_id && project.writable)
        .ok_or_else(crate::access::missing)?;
    signer
        .token(
            "forge-registry-cleanup",
            vec![Grant {
                kind: "repository",
                name: name.to_owned(),
                actions: vec!["pull"],
                meta: serde_json::to_value(project.meta).map_err(internal)?,
            }],
        )
        .map_err(internal)
}

pub(crate) async fn repository_delete_token(
    signer: &Signer,
    db: &mut sqlx::PgConnection,
    actor: &str,
    name: &str,
    project_id: uuid::Uuid,
    level: i16,
) -> WebResult<String> {
    let project = project(db, actor, name)
        .await?
        .filter(|project| project.id == project_id && project.writable)
        .ok_or_else(crate::access::missing)?;
    let grant = write_grant(db, project, name.to_owned(), vec!["delete"], level).await?;
    signer
        .token("forge-registry-cleanup", vec![grant])
        .map_err(internal)
}

async fn write_grant(
    db: &mut sqlx::PgConnection,
    project: Project,
    name: String,
    actions: Vec<&'static str>,
    level: i16,
) -> WebResult<Grant> {
    use crate::v4::registry_repositories::rules;
    let rules = rules::read(db, project.id).await?;
    let mut meta = serde_json::to_value(project.meta).map_err(internal)?;
    if !rules.is_empty() {
        meta["tag_deny_access_patterns"] =
            serde_json::to_value(rules::denied(&rules, level, &actions)).map_err(internal)?;
    }
    Ok(Grant {
        kind: "repository",
        name,
        actions,
        meta,
    })
}

async fn issue(app: &App, headers: &HeaderMap, query: &str) -> WebResult<String> {
    let signer = app
        .registry_signer
        .as_ref()
        .ok_or(WebError(StatusCode::NOT_FOUND, "Registry not enabled"))?;
    let requested = requested(query)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    crate::v4::groups::lock_shared(&mut tx).await?;
    let deploy = crate::access_deploy::registry(&mut tx, headers).await?;
    let credential = if let Some(deploy) = &deploy {
        crate::access::RegistryCredential {
            actor: deploy.username.clone(),
            pull: deploy.scope("read_registry"),
            push: deploy.scope("read_registry") && deploy.scope("write_registry"),
            delete: false,
            project_id: None,
        }
    } else if !headers.contains_key(header::AUTHORIZATION) && !requested.is_empty() {
        crate::access::RegistryCredential {
            actor: String::new(),
            pull: true,
            push: false,
            delete: false,
            project_id: None,
        }
    } else {
        registry_token(&mut tx, headers).await?
    };
    let mut access = Vec::new();
    let mut push_projects = Vec::new();
    let mut push_names = Vec::new();
    for (name, ask) in requested {
        let can_pull = credential.pull && ask.pull;
        let can_push = credential.push && ask.push;
        let can_delete = credential.delete && ask.delete;
        if !can_pull && !can_push && !can_delete {
            continue;
        }
        let actor = if deploy.is_some() {
            ""
        } else {
            &credential.actor
        };
        let Some(project) = project(&mut tx, actor, &name).await? else {
            continue;
        };
        if credential.project_id.is_some_and(|id| id != project.id) {
            continue;
        }
        if let Some(deploy) = &deploy
            && !deploy.contains(&mut tx, project.id).await?
        {
            continue;
        }
        let role = project
            .role
            .as_deref()
            .map(Permission::from_role)
            .transpose()?
            .or_else(|| deploy.as_ref().map(|_| Permission::Write));
        let mut actions = Vec::new();
        if can_pull && (project.readable || deploy.is_some()) {
            actions.push("pull");
        }
        if can_push && project.writable && role.is_some_and(|r| r >= Permission::Write) {
            actions.push("push");
            let relative = name
                .strip_prefix(&project.meta.project_path)
                .ok_or_else(|| internal("registry repository path mismatch"))?;
            push_projects.push(project.id);
            push_names.push(relative.trim_start_matches('/').to_owned());
        }
        if can_delete && project.writable && role.is_some_and(|r| r >= Permission::Maintain) {
            actions.push("delete");
        }
        if !actions.is_empty() {
            access.push(
                write_grant(
                    &mut tx,
                    project,
                    name,
                    actions,
                    role.map_or(0, |r| i16::from(r.level())),
                )
                .await?,
            );
        }
    }
    let token = signer.token(&credential.actor, access).map_err(internal)?;
    if !push_projects.is_empty() {
        sqlx::query(
            "INSERT INTO container_registry_repositories(project_id,name)
             SELECT input.project_id,input.name
             FROM unnest($1::uuid[],$2::text[]) AS input(project_id,name)
             JOIN forge_projects p ON p.id=input.project_id
             WHERE p.ready AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
             ON CONFLICT(project_id,name) DO NOTHING",
        )
        .bind(push_projects)
        .bind(push_names)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(token)
}

pub(crate) async fn auth(
    State(app): State<App>,
    headers: HeaderMap,
    RawQuery(query): RawQuery,
) -> Response {
    let mut response = match issue(&app, &headers, query.as_deref().unwrap_or_default()).await {
        Ok(token) => Json(serde_json::json!({"token": token})).into_response(),
        Err(WebError(status, message)) => {
            let code = match (status, message) {
                (StatusCode::UNAUTHORIZED, _) => "UNAUTHORIZED",
                (StatusCode::FORBIDDEN, _) => "DENIED",
                (StatusCode::NOT_FOUND, "Registry not enabled") => "UNAVAILABLE",
                (StatusCode::NOT_FOUND | StatusCode::BAD_REQUEST, _) => "UNSUPPORTED",
                _ => "UNKNOWN",
            };
            let mut response = (
                status,
                Json(serde_json::json!({"errors": [{"code": code, "message": message}]})),
            )
                .into_response();
            if status == StatusCode::UNAUTHORIZED {
                response.headers_mut().insert(
                    header::WWW_AUTHENTICATE,
                    axum::http::HeaderValue::from_static("Basic realm=\"Container registry\""),
                );
            }
            response
        }
    };
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        axum::http::HeaderValue::from_static("no-store"),
    );
    response
}
