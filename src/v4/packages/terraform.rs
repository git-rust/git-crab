use super::*;
use crate::ci::secrets::Scope;
use axum::{extract::OriginalUri, routing::put};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use semver::Version;
use uuid::Uuid;

const KIND: &str = "terraform_module";
pub(super) fn routes() -> Router<App> {
    let project = "/projects/{id}/packages/terraform/modules/{name}/{system}";
    let registry = "/packages/terraform/modules/v1/{namespace}/{name}/{system}";
    Router::new()
        .route(&format!("{project}/{{version}}/file"), put(publish))
        .route(project, get(project_file))
        .route(&format!("{project}/{{version}}"), get(project_file))
        .route(registry, get(registry_get))
        .route(&format!("{registry}/{{action}}"), get(registry_get))
        .route(
            &format!("{registry}/{{version}}/download"),
            get(registry_get),
        )
        .route(&format!("{registry}/{{version}}/file"), get(registry_file))
        .layer(axum::middleware::map_response(formats::challenge))
}

#[derive(Deserialize)]
struct Address {
    id: Option<String>,
    namespace: Option<String>,
    name: String,
    system: String,
    action: Option<String>,
    version: Option<String>,
}
impl Address {
    fn name(&self) -> WebResult<String> {
        for field in [&self.name, &self.system] {
            if field.is_empty()
                || field.len() > 255
                || !field
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))
            {
                return Err(bad_request("Invalid module name or system"));
            }
        }
        Ok(format!("{}/{}", self.name, self.system))
    }
    fn version(&self) -> WebResult<&str> {
        self.version
            .as_deref()
            .filter(|v| Version::parse(v).is_ok())
            .ok_or_else(|| bad_request("module_version is invalid"))
    }
    fn endpoint(&self, version: &str) -> WebResult<String> {
        let root = self.namespace.as_deref().ok_or_else(missing)?;
        if !root
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        {
            return Err(missing());
        }
        Ok(format!(
            "/api/v4/packages/terraform/modules/v1/{root}/{}/{version}",
            self.name()?
        ))
    }
}
async fn publish(
    State(app): State<App>,
    Path(address): Path<Address>,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    let name = address.name()?;
    let version = address.version()?;
    let id = address.id.as_deref().ok_or_else(missing)?;
    let (mut access, data) = formats::upload(&app, &headers, id, request).await?;
    if data.is_empty() {
        return Err(bad_request("file is missing"));
    }
    let path = format!("{}-{}-{version}.tgz", address.name, address.system);
    // Name ownership is shared by all projects under a root namespace.
    let root:i64=sqlx::query_scalar("SELECT n.traversal_ids[1] FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$1")
        .bind(access.project.id).fetch_one(&mut *access.tx).await.map_err(internal)?;
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1,$2))")
        .bind(&name)
        .bind(root)
        .execute(&mut *access.tx)
        .await
        .map_err(internal)?;
    let existing:Option<bool>=sqlx::query_scalar("SELECT p.project_id=$1 FROM generic_packages p JOIN forge_projects pr ON pr.id=p.project_id
        JOIN namespaces n ON n.id=pr.namespace_id WHERE p.package_type='terraform_module' AND p.name=$2
        AND n.traversal_ids[1]=$3 AND p.status<>'pending_destruction' AND (p.project_id<>$1 OR p.version=$4) LIMIT 1")
        .bind(access.project.id).bind(&name).bind(root).bind(version).fetch_optional(&mut *access.tx).await.map_err(internal)?;
    if let Some(same) = existing {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            if same {
                "A module with the same name & version already exists in the project."
            } else {
                "A module with the same name already exists in the namespace."
            },
        ));
    }
    formats::publish(
        &app,
        &mut access,
        formats::Artifact {
            kind: KIND,
            name: &name,
            version,
            path: &path,
            data: &data,
            metadata: &Value::Null,
            replace: false,
        },
    )
    .await?;
    access.tx.commit().await.map_err(internal)?;
    Ok((StatusCode::CREATED, Json(json!({"message":"201 Created"}))).into_response())
}

#[derive(Deserialize)]
struct Options {
    #[serde(rename = "terraform-get")]
    discovery: Option<String>,
    token: Option<String>,
}

async fn versions(access: &mut auth::Grant, name: &str) -> WebResult<Vec<Version>> {
    let rows: Vec<String> = sqlx::query_scalar("SELECT version FROM generic_packages p
        WHERE project_id=$1 AND package_type='terraform_module' AND name=$2 AND status='default'
        AND EXISTS(SELECT FROM generic_package_files WHERE package_id=p.id AND pending_delete_at IS NULL)")
        .bind(access.project.id).bind(name).fetch_all(&mut *access.tx).await.map_err(internal)?;
    let mut versions: Vec<_> = rows.iter().filter_map(|s| Version::parse(s).ok()).collect();
    versions.sort_unstable_by(|a, b| b.cmp(a));
    Ok(versions)
}
async fn serve(
    access: auth::Grant,
    address: &Address,
    version: &str,
    method: &Method,
    headers: &HeaderMap,
) -> WebResult<Response> {
    let path = format!("{}-{}-{version}.tgz", address.name, address.system);
    formats::download(
        access,
        KIND,
        &address.name()?,
        Some(version),
        &path,
        method,
        headers,
    )
    .await
}
async fn project_file(
    State(app): State<App>,
    Path(address): Path<Address>,
    Query(q): Query<Options>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    if headers.contains_key("private-token")
        || headers.contains_key("deploy-token")
        || headers.contains_key("job-token")
        || headers.get(header::AUTHORIZATION).is_some_and(|v| {
            !v.as_bytes()
                .get(..6)
                .is_some_and(|p| p.eq_ignore_ascii_case(b"Basic "))
        })
    {
        return Err(unauthorized());
    }
    let mut access =
        formats::read(&app, &headers, address.id.as_deref().ok_or_else(missing)?).await?;
    if let Some(flag) = q.discovery {
        if flag != "1" {
            return Err(bad_request("terraform-get is invalid"));
        }
        let url = format!(
            "{}{}?archive=tgz",
            app.origin,
            uri.path().trim_start_matches('/')
        );
        return Ok((StatusCode::NO_CONTENT, [("x-terraform-get", url)]).into_response());
    }
    let version = match address.version.as_deref() {
        Some(version) => version.to_owned(),
        None => versions(&mut access, &address.name()?)
            .await?
            .first()
            .ok_or_else(missing)?
            .to_string(),
    };
    serve(access, &address, &version, &method, &headers).await
}

fn unauthorized() -> WebError {
    WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized")
}

// A personal namespace cannot authorize a missing package on its own.
// For groups CE authorizes the namespace and can return an empty version list.
#[derive(sqlx::FromRow)]
struct Registry {
    is_group: bool,
    project: Option<Uuid>,
    api_id: Option<i64>,
    source: Option<String>,
}

impl Registry {
    fn absent(&self) -> WebError {
        if self.is_group {
            missing()
        } else {
            crate::v4::issues::forbidden()
        }
    }

    async fn lookup(app: &App, address: &Address) -> WebResult<Self> {
        let namespace = address.namespace.as_deref().ok_or_else(missing)?;
        sqlx::query_as("SELECT root.kind='group' AS is_group, found.* FROM namespaces root
            LEFT JOIN LATERAL (
                SELECT pr.id AS project, pr.api_id,pr.owner||'/'||pr.name AS source
                FROM generic_packages p JOIN forge_projects pr ON pr.id=p.project_id JOIN namespaces n ON n.id=pr.namespace_id
                WHERE n.traversal_ids[1]=root.id AND p.package_type='terraform_module' AND p.name=$2 AND p.status='default'
                ORDER BY p.id DESC LIMIT 1
            ) found ON true WHERE root.parent_id IS NULL AND root.full_path=$1")
            .bind(namespace.to_ascii_lowercase()).bind(address.name()?).fetch_optional(&app.db).await.map_err(internal)?.ok_or_else(missing)
    }

    async fn authorize(&self, app: &App, headers: &HeaderMap) -> WebResult<auth::Grant> {
        let api_id = self.api_id.ok_or_else(|| self.absent())?;
        let grant = formats::read(app, headers, &api_id.to_string()).await?;
        if Some(grant.project.id) != self.project {
            return Err(missing());
        }
        Ok(grant)
    }
}
async fn registry_get(
    State(app): State<App>,
    Path(address): Path<Address>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut auth_headers = HeaderMap::new();
    if let Some(bearer) = headers.get(header::AUTHORIZATION) {
        if !bearer
            .as_bytes()
            .get(..7)
            .is_some_and(|p| p.eq_ignore_ascii_case(b"Bearer "))
        {
            return Err(unauthorized());
        }
        auth_headers.insert(header::AUTHORIZATION, bearer.clone());
    }
    let auth_headers = auth::with_bearer_job(auth_headers);
    let registry = Registry::lookup(&app, &address).await?;
    if registry.project.is_none() {
        let group = registry
            .is_group
            .then_some(address.namespace.as_deref())
            .flatten();
        auth::require_registry_identity(&app, &auth_headers, group).await?;
        if registry.is_group && address.action.as_deref() == Some("versions") {
            return Ok(Json(json!({"modules":[{"versions":[]}]})).into_response());
        }
        return Err(registry.absent());
    }
    let mut access = registry.authorize(&app, &auth_headers).await?;
    let source = format!(
        "{}{}",
        app.origin,
        registry.source.as_deref().ok_or_else(missing)?
    );
    let versions = versions(&mut access, &address.name()?)
        .await?
        .into_iter()
        .map(|v| v.to_string())
        .collect::<Vec<_>>();
    let latest = versions.first().ok_or_else(missing)?;
    let system = &address.system;
    if address.version.is_some() {
        let version = address.version()?;
        if !versions.iter().any(|v| v == version) {
            return Err(registry.absent());
        }
        let base = address.endpoint(version)?;
        // Terraform fetches this file in a new request without Authorization.
        // Bind the short-lived capability to this exact project and module.
        let token = auth_headers
            .get(header::AUTHORIZATION)
            .map(|h| h.to_str())
            .transpose()
            .map_err(|_| unauthorized())?
            .unwrap_or("");
        let ticket = format!("{}\n{token}", Utc::now().timestamp() + 300);
        let sealed = app
            .ci_key
            .seal(access.project.id, &base, Scope::TerraformDownload, &ticket)
            .map_err(internal)?;
        let url = format!(
            "{base}/file?token={}&archive=tgz",
            URL_SAFE_NO_PAD.encode(sealed)
        );
        return Ok((
            StatusCode::NO_CONTENT,
            [
                ("x-terraform-get", url),
                (
                    header::CACHE_CONTROL.as_str(),
                    "private, no-store".to_owned(),
                ),
            ],
        )
            .into_response());
    }
    match address.action.as_deref() {
        Some("versions") => {
            let entries=versions.iter().map(|v|json!({"version":v,"submodules":[],"root":{"dependencies":[],"providers":[{"name":system,"version":""}]}})).collect::<Vec<_>>();
            Ok(Json(json!({"modules":[{"source":source,"versions":entries}]})).into_response())
        }
        Some("download") => Ok((
            StatusCode::FOUND,
            [(
                header::LOCATION,
                format!("{}/download", address.endpoint(latest)?),
            )],
        )
            .into_response()),
        requested => {
            let version = requested.unwrap_or(latest);
            if !versions.iter().any(|v| v == version) {
                return Err(registry.absent());
            }
            Ok(Json(json!({"name":address.name()?,"provider":system,"providers":[system],"root":{"dependencies":[]},"source":source,"submodules":[],"version":version,"versions":versions})).into_response())
        }
    }
}

async fn registry_file(
    State(app): State<App>,
    Path(address): Path<Address>,
    Query(q): Query<Options>,
    method: Method,
    headers: HeaderMap,
) -> WebResult<Response> {
    let mut auth_headers = HeaderMap::new();
    let version = address.version()?;
    let base = address.endpoint(version)?;
    let token = q
        .token
        .as_deref()
        .filter(|s| s.len() <= 1024)
        .ok_or_else(unauthorized)?;
    let sealed = URL_SAFE_NO_PAD.decode(token).map_err(|_| unauthorized())?;
    let registry = Registry::lookup(&app, &address).await?;
    let project = registry.project.ok_or_else(|| registry.absent())?;
    let ticket = app
        .ci_key
        .open(project, &base, Scope::TerraformDownload, &sealed)
        .map_err(|_| unauthorized())?;
    let (expires, credential) = ticket.split_once('\n').ok_or_else(unauthorized)?;
    if expires.parse::<i64>().map_err(|_| unauthorized())? <= Utc::now().timestamp() {
        return Err(unauthorized());
    }
    if !credential.is_empty() {
        auth_headers.insert(
            header::AUTHORIZATION,
            credential.parse().map_err(|_| unauthorized())?,
        );
    }
    let access = registry
        .authorize(&app, &auth::with_bearer_job(auth_headers))
        .await?;
    serve(access, &address, version, &method, &headers).await
}
