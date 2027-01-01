use super::super::issues;
use crate::package_policy::Level;
use crate::v4::ci_job_token_scope;
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
};
use axum::http::{HeaderMap, StatusCode, header};
use base64::{Engine, engine::general_purpose::STANDARD};
use sha2::{Digest, Sha256};
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

#[derive(sqlx::FromRow)]
pub(super) struct RegistryProject {
    pub id: Uuid,
    pub api_id: i64,
    visibility: String,
    packages_enabled: bool,
    package_registry_level: Level,
    role: Option<String>,
}
pub(super) struct Grant {
    pub project: RegistryProject,
    pub actor: String,
    pub pipeline_id: Option<i64>,
    pub role: Option<Permission>,
    pub tx: Transaction<'static, Postgres>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum JobScope {
    Catalog,
    Generic,
    Npm,
}

#[derive(Clone, Copy)]
enum Address<'a> {
    Project(&'a str),
    Group {
        id: &'a str,
        package: &'a str,
        candidate: Option<i64>,
    },
    Instance {
        namespace: &'a str,
        package: &'a str,
        candidate: Option<i64>,
    },
}

const PROJECT: &str =
    "SELECT p.id,p.api_id,p.visibility,p.packages_enabled,p.package_registry_level,a.role
    FROM forge_projects p LEFT JOIN project_membership a ON a.id=p.id AND a.actor=$1 WHERE p.ready";
pub(super) const NPM_CATALOG_MISS: &str = "No installable npm package in this namespace";
pub(super) const NPM_GROUP_HIDDEN: &str = "npm group is unavailable";

fn invalid() -> WebError {
    WebError(StatusCode::UNAUTHORIZED, "Invalid package credential")
}

pub(super) fn bearer_job_token(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split_once(' '))
        .filter(|(scheme, token)| {
            scheme.eq_ignore_ascii_case("bearer") && token.starts_with("glcbt-")
        })
        .map(|(_, token)| token)
}

pub(super) fn with_bearer_job(mut headers: HeaderMap) -> HeaderMap {
    if let Some(token) = bearer_job_token(&headers) {
        let token = token.parse().expect("bearer token came from a header");
        // npm and Terraform use Bearer for both personal and CI job tokens.
        headers.insert("job-token", token);
    }
    headers
}

fn job_token(headers: &HeaderMap) -> WebResult<Option<Vec<u8>>> {
    if let Some(value) = headers.get("job-token") {
        return Ok(Some(value.as_bytes().to_vec()));
    }
    if let Some((scheme, raw)) = headers
        .get(header::AUTHORIZATION)
        .and_then(|h| h.to_str().ok())
        .and_then(|s| s.split_once(' '))
        && scheme.eq_ignore_ascii_case("basic")
    {
        let decoded = STANDARD.decode(raw).map_err(|_| invalid())?;
        if let Some(token) = decoded.strip_prefix(b"gitlab-ci-token:") {
            return Ok(Some(token.to_vec()));
        }
    }
    Ok(None)
}

pub(super) async fn grant(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    required: Permission,
) -> WebResult<Grant> {
    grant_for(
        app,
        headers,
        Address::Project(id),
        required,
        JobScope::Catalog,
    )
    .await
}

pub(super) async fn named_download(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Grant> {
    grant_for(
        app,
        headers,
        Address::Project(id),
        Permission::Read,
        JobScope::Generic,
    )
    .await
}

pub(super) async fn named_upload(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Grant> {
    grant_for(
        app,
        headers,
        Address::Project(id),
        Permission::Write,
        JobScope::Generic,
    )
    .await
}

pub(super) async fn npm_project(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    required: Permission,
) -> WebResult<Grant> {
    grant_for(app, headers, Address::Project(id), required, JobScope::Npm).await
}

pub(super) async fn group_package(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    package: &str,
    required: Permission,
) -> WebResult<Grant> {
    namespace_package(
        app,
        headers,
        Address::Group {
            id,
            package,
            candidate: None,
        },
        required,
    )
    .await
}

pub(super) async fn instance_package(
    app: &App,
    headers: &HeaderMap,
    namespace: &str,
    package: &str,
    required: Permission,
) -> WebResult<Grant> {
    namespace_package(
        app,
        headers,
        Address::Instance {
            namespace,
            package,
            candidate: None,
        },
        required,
    )
    .await
}

pub(super) async fn npm_catalog_project(
    app: &App,
    headers: &HeaderMap,
    group: Option<&str>,
    namespace: &str,
    package: &str,
    candidate: i64,
) -> WebResult<Grant> {
    let candidate = Some(candidate);
    let address = match group {
        Some(id) => Address::Group {
            id,
            package,
            candidate,
        },
        None => Address::Instance {
            namespace,
            package,
            candidate,
        },
    };
    namespace_package(app, headers, address, Permission::Read).await
}

pub(super) async fn group_namespace<'c>(
    db: impl sqlx::PgExecutor<'c>,
    path: &str,
) -> WebResult<Option<i64>> {
    sqlx::query_scalar("SELECT id FROM namespaces WHERE kind='group' AND (id=$1 OR full_path=$2)")
        .bind(path.parse::<i64>().ok())
        .bind(path)
        .fetch_optional(db)
        .await
        .map_err(internal)
}

pub(super) async fn instance_namespace<'c>(
    db: impl sqlx::PgExecutor<'c>,
    path: &str,
) -> WebResult<Option<i64>> {
    sqlx::query_scalar("SELECT id FROM namespaces WHERE parent_id IS NULL AND full_path=$1")
        .bind(path.to_ascii_lowercase())
        .fetch_optional(db)
        .await
        .map_err(internal)
}

async fn namespace_package(
    app: &App,
    headers: &HeaderMap,
    address: Address<'_>,
    required: Permission,
) -> WebResult<Grant> {
    grant_for(app, headers, address, required, JobScope::Npm).await
}

struct Credentials {
    actor: String,
    account_digest: Option<[u8; 32]>,
    job: Option<(i64, Uuid, Vec<u8>)>,
    deploy_credential: Option<crate::access_deploy::PackageCredential>,
}

async fn credentials(
    app: &App,
    headers: &HeaderMap,
    allow_deploy: bool,
    allow_anonymous: bool,
) -> WebResult<Credentials> {
    let mut account_digest = None;
    let mut job = None;
    let job_credential = job_token(headers)?;
    let deploy_credential = if job_credential.is_none() {
        crate::access_deploy::package_credential(headers)
    } else {
        None
    };
    let actor = if let Some(raw) = job_credential {
        if raw.is_empty() || raw.len() > 512 {
            return Err(invalid());
        }
        let digest = Sha256::digest(&raw).to_vec();
        let (job_id,project,user):(i64,Uuid,String)=sqlx::query_as(
            "SELECT j.id,c.project_id,coalesce(j.retry_actor,c.actor) FROM ci_jobs j
             JOIN ci_pipelines c ON c.id=j.pipeline_id
             WHERE j.job_token_digest=$1 AND NOT EXISTS(SELECT FROM accounts WHERE username=coalesce(j.retry_actor,c.actor) AND blocked) AND j.status='running' AND j.deadline_at>clock_timestamp()")
            .bind(&digest).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(invalid)?;
        job = Some((job_id, project, digest));
        user
    } else if deploy_credential.is_some()
        && (allow_deploy || !headers.contains_key("private-token"))
    {
        String::new()
    } else if headers.contains_key(header::AUTHORIZATION)
        || headers.contains_key("private-token")
        || headers.contains_key("deploy-token")
    {
        let (user, digest) = access::authenticated_v4(&app.db, headers).await?;
        account_digest = Some(digest);
        user
    } else if allow_anonymous {
        String::new()
    } else {
        return Err(invalid());
    };
    Ok(Credentials {
        actor,
        account_digest,
        job,
        deploy_credential: deploy_credential.filter(|_| allow_deploy),
    })
}

pub(super) async fn require_registry_identity(
    app: &App,
    headers: &HeaderMap,
    group: Option<&str>,
) -> WebResult<()> {
    let Credentials {
        actor,
        account_digest,
        deploy_credential,
        ..
    } = credentials(app, headers, true, false).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    if let Some(digest) = account_digest {
        access::lock_token(&mut tx, &actor, &digest).await?;
    }
    let deploy = if let Some(credential) = deploy_credential {
        Some(crate::access_deploy::package(&mut tx, credential).await?)
    } else {
        None
    };
    if let Some(group) = group {
        if let Some(deploy) = deploy {
            if !deploy.contains_group(&mut tx, group).await? {
                return Err(missing());
            }
        } else {
            super::super::groups::planning(&mut tx, &actor, group).await?;
        }
    }
    tx.commit().await.map_err(internal)
}

async fn grant_for(
    app: &App,
    headers: &HeaderMap,
    address: Address<'_>,
    required: Permission,
    scope: JobScope,
) -> WebResult<Grant> {
    let Credentials {
        actor,
        account_digest,
        job,
        deploy_credential,
    } = credentials(
        app,
        headers,
        scope != JobScope::Catalog,
        required == Permission::Read,
    )
    .await?;
    let unlisted = || {
        if scope != JobScope::Catalog && required == Permission::Read && actor.is_empty() {
            WebError(StatusCode::UNAUTHORIZED, "Package authentication required")
        } else {
            missing()
        }
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    if !matches!(address, Address::Project(_)) || job.is_some() || deploy_credential.is_some() {
        // Keep the source project's group ancestry stable until the request is authorized.
        super::super::groups::lock_shared(&mut tx).await?;
    }
    let deploy = if let Some(credential) = deploy_credential {
        Some(crate::access_deploy::package(&mut tx, credential).await?)
    } else {
        None
    };
    let p: RegistryProject = match address {
        Address::Project(id) => {
            let (owner, name) = id.rsplit_once('/').unwrap_or(("", ""));
            sqlx::query_as(&format!(
                "{PROJECT} AND (p.api_id=$2 OR p.id=forge_project_for_route($3,$4)) FOR SHARE OF p"
            ))
            .bind(&actor)
            .bind(id.parse::<i64>().ok())
            .bind(owner)
            .bind(name)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(unlisted)?
        }
        Address::Group {
            id,
            package,
            candidate,
        } => {
            let namespace: i64 = sqlx::query_scalar(
                "SELECT n.id FROM namespaces n WHERE n.kind='group' AND (n.id=$2 OR n.full_path=$3)
                 AND (n.visibility='public' OR (n.visibility='internal' AND forge_can_read_internal($1))
                     OR $4 OR EXISTS(SELECT FROM namespace_membership WHERE namespace_id=n.id AND actor=$1)
                     OR EXISTS(SELECT FROM project_membership a JOIN namespaces pn ON pn.id=a.namespace_id
                               WHERE a.actor=$1 AND n.id=ANY(pn.traversal_ids)))",
            )
            .bind(&actor).bind(id.parse::<i64>().ok()).bind(id).bind(deploy.is_some())
            .fetch_optional(&mut *tx).await.map_err(internal)?
            .ok_or_else(|| if required == Permission::Read {
                WebError(if actor.is_empty() {StatusCode::UNAUTHORIZED} else {StatusCode::NOT_FOUND}, NPM_GROUP_HIDDEN)
            } else { missing() })?;
            last_published_project(&mut tx, &actor, namespace, package, candidate).await?
        }
        Address::Instance {
            namespace,
            package,
            candidate,
        } => {
            let root = instance_namespace(&mut *tx, namespace)
                .await?
                .ok_or_else(missing)?;
            last_published_project(&mut tx, &actor, root, package, candidate).await?
        }
    };
    let internal_reader = p.visibility == "internal"
        && !actor.is_empty()
        && sqlx::query_scalar(
            "SELECT external IS DISTINCT FROM true FROM accounts WHERE username=$1 FOR SHARE",
        )
        .bind(&actor)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .unwrap_or(false);
    let project_visible = p.visibility == "public" || internal_reader;
    let job_denied = || match scope {
        JobScope::Catalog => issues::forbidden(),
        JobScope::Npm if p.role.is_some() => issues::forbidden(),
        JobScope::Generic
            if required == Permission::Read
                && project_visible
                && p.package_registry_level == Level::Private =>
        {
            issues::forbidden()
        }
        _ => missing(),
    };
    let public_job_read = required == Permission::Read
        && project_visible
        && p.packages_enabled
        && matches!(p.package_registry_level, Level::Enabled | Level::Public);
    if let Some((_, job_project, _)) = job.as_ref()
        && *job_project != p.id
        && !public_job_read
    {
        ci_job_token_scope::require_link(&mut tx, p.id, *job_project)
            .await
            .map_err(|error| {
                if error.0 == StatusCode::NOT_FOUND {
                    job_denied()
                } else {
                    error
                }
            })?;
    }
    let role = if let Some(deploy) = deploy {
        if !deploy.contains(&mut tx, p.id).await? {
            return Err(missing());
        }
        if !(deploy.scope("write_package_registry")
            || (required == Permission::Read && deploy.scope("read_package_registry")))
        {
            return Err(issues::forbidden());
        }
        Some(required)
    } else if let Some(level) = p.role.as_deref().map(Permission::from_role).transpose()?
        && level >= Permission::Read
    {
        Some(crate::push_access::lock_membership(&mut tx, p.id, &actor, level).await?)
    } else {
        None
    };
    // Namespace aggregation uses the caller's visible projects, even when a
    // private project allows direct downloads from its public registry.
    let aggregating = matches!(
        address,
        Address::Group {
            candidate: Some(_),
            ..
        } | Address::Instance {
            candidate: Some(_),
            ..
        }
    );
    // Guest and Planner can see the project, but cannot pull private packages.
    // The catalog additionally requires project visibility, even for public packages.
    let member = p.role.is_some();
    let public_pull = (member || (scope != JobScope::Catalog && !aggregating))
        && required == Permission::Read
        && p.package_registry_level == Level::Public
        && p.packages_enabled;
    if role.is_none() {
        if job.is_some() && !public_job_read {
            return Err(job_denied());
        }
        if !project_visible && !public_pull {
            return Err(if member {
                issues::forbidden()
            } else {
                unlisted()
            });
        }
    }
    if !p.packages_enabled
        || p.package_registry_level == Level::Disabled
        || (required > Permission::Read && role.is_none_or(|level| level < required))
    {
        return Err(issues::forbidden());
    }
    if required > Permission::Read {
        super::super::lifecycle::writable(&mut tx, p.id).await?;
    }
    if let Some(digest) = account_digest {
        access::lock_token(&mut tx, &actor, &digest).await?;
    }
    let pipeline_id = if let Some((jid, _, digest)) = job {
        Some(
            sqlx::query_scalar(
                "SELECT j.pipeline_id FROM ci_jobs j JOIN accounts u ON u.username=$3 AND NOT u.blocked
             WHERE j.id=$1 AND j.job_token_digest=$2 AND j.status='running'
             AND j.deadline_at>clock_timestamp() FOR SHARE OF j,u",
            )
            .bind(jid)
            .bind(digest)
            .bind(&actor)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(invalid)?,
        )
    } else {
        None
    };
    Ok(Grant {
        pipeline_id,
        project: p,
        actor,
        role,
        tx,
    })
}

async fn last_published_project(
    tx: &mut Transaction<'_, Postgres>,
    actor: &str,
    namespace: i64,
    package: &str,
    candidate: Option<i64>,
) -> WebResult<RegistryProject> {
    // The default CE flag selects the most recently published installable
    // package's project before applying its registry permissions.
    sqlx::query_as(&format!(
        "{PROJECT} AND p.id=(
            SELECT pkg.project_id FROM generic_packages pkg
            JOIN forge_projects candidate ON candidate.id=pkg.project_id AND candidate.ready
            JOIN namespaces pn ON pn.id=candidate.namespace_id
            WHERE $2=ANY(pn.traversal_ids) AND pkg.package_type='npm' AND pkg.status IN ('default','hidden','deprecated')
              AND pkg.name=$3 AND ($4::bigint IS NULL OR candidate.api_id=$4)
              AND EXISTS(SELECT FROM generic_package_files WHERE package_id=pkg.id AND pending_delete_at IS NULL)
            ORDER BY pkg.id DESC LIMIT 1
         ) FOR SHARE OF p"
    ))
    .bind(actor)
    .bind(namespace)
    .bind(package)
    .bind(candidate)
    .fetch_optional(&mut **tx)
    .await
    .map_err(internal)?
    .ok_or(WebError(StatusCode::NOT_FOUND, NPM_CATALOG_MISS))
}

pub(super) async fn npm_catalog_projects<'c>(
    db: impl sqlx::PgExecutor<'c>,
    namespace: i64,
    name: &str,
) -> WebResult<Vec<i64>> {
    sqlx::query_scalar(
        "SELECT DISTINCT candidate.api_id FROM generic_packages pkg
         JOIN forge_projects candidate ON candidate.id=pkg.project_id AND candidate.ready
         JOIN namespaces n ON n.id=candidate.namespace_id
         WHERE $1=ANY(n.traversal_ids) AND pkg.package_type='npm' AND pkg.status IN ('default','hidden','deprecated')
           AND pkg.name=$2 AND EXISTS(SELECT FROM generic_package_files WHERE package_id=pkg.id AND pending_delete_at IS NULL)
         ORDER BY candidate.api_id",
    )
    .bind(namespace)
    .bind(name)
    .fetch_all(db)
    .await
    .map_err(internal)
}
