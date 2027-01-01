pub(crate) mod import;
pub(super) mod web;

use super::{
    Pagination, admin_accounts, bad_request, groups, input::NestedInput, issues, refs::write,
};
use crate::ci::secrets::Scope as SecretScope;
use crate::{
    App,
    access::{self, Permission, WebError, WebResult, internal, missing},
    ci::valid_variable_key,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection, Postgres, Transaction};
use std::collections::BTreeMap;
use uuid::Uuid;

pub(super) fn routes() -> Router<App> {
    Router::new()
        .merge(variable_routes(
            "/projects/{id}/variables",
            OwnerKind::Project,
        ))
        .merge(variable_routes("/groups/{id}/variables", OwnerKind::Group))
        .merge(variable_routes("/admin/ci/variables", OwnerKind::Instance))
}

fn variable_routes(path: &str, kind: OwnerKind) -> Router<App> {
    Router::new()
        .route(path, get(list).post(create))
        .route(
            &format!("{path}/{{key}}"),
            get(detail).put(update).delete(remove),
        )
        .layer(Extension(kind))
}

#[derive(Clone, Copy)]
enum OwnerKind {
    Instance,
    Project,
    Group,
}

#[derive(Clone, Copy)]
enum Owner {
    Instance,
    Project(Uuid),
    Group(i64),
}

impl Owner {
    fn store(self) -> (&'static str, &'static str, &'static str, String) {
        match self {
            Self::Instance => (
                "ci_instance_variables",
                "instance_owner",
                "boolean",
                "true".into(),
            ),
            Self::Project(id) => ("ci_project_variables", "project_id", "uuid", id.to_string()),
            Self::Group(id) => ("ci_group_variables", "group_id", "bigint", id.to_string()),
        }
    }

    fn scope(self, environment: &str) -> (Uuid, SecretScope<'_>) {
        match self {
            Self::Instance => (Uuid::nil(), SecretScope::Instance),
            Self::Project(id) => (id, SecretScope::Project(environment)),
            Self::Group(id) => (Uuid::nil(), SecretScope::Group(id, environment)),
        }
    }
}

#[derive(Deserialize)]
struct VariablePath {
    id: Option<String>,
    key: Option<String>,
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Changes {
    key: Option<String>,
    value: Option<String>,
    variable_type: Option<String>,
    protected: Option<bool>,
    masked: Option<bool>,
    masked_and_hidden: Option<bool>,
    raw: Option<bool>,
    description: Option<String>,
    environment_scope: Option<String>,
    filter: Option<Scope>,
}
#[derive(Deserialize, Default)]
struct Scope {
    environment_scope: Option<String>,
}
#[derive(Deserialize, Default)]
struct Filter {
    #[serde(rename = "filter[environment_scope]")]
    scope: Option<String>,
}

#[derive(FromRow)]
pub(super) struct Variable {
    id: i64,
    key: String,
    encrypted_value: Vec<u8>,
    variable_type: String,
    protected: bool,
    raw: bool,
    masked: bool,
    hidden: bool,
    description: Option<String>,
    environment_scope: String,
}
impl Variable {
    fn plain(&self, app: &App, owner: Owner) -> WebResult<String> {
        let (id, scope) = owner.scope(&self.environment_scope);
        app.ci_key
            .open(id, &self.key, scope, &self.encrypted_value)
            .map_err(internal)
    }
    fn encrypt(&mut self, app: &App, owner: Owner, value: &str) -> WebResult<()> {
        let (id, scope) = owner.scope(&self.environment_scope);
        self.encrypted_value = app
            .ci_key
            .seal(id, &self.key, scope, value)
            .map_err(internal)?;
        Ok(())
    }
    fn entity(&self, app: &App, owner: Owner) -> WebResult<Value> {
        let value = if self.hidden {
            None
        } else {
            Some(self.plain(app, owner)?)
        };
        let mut entity = json!({"key":self.key,"value":value,"protected":self.protected,"masked":self.masked,"raw":self.raw,
            "hidden":self.hidden,"variable_type":self.variable_type,"description":self.description});
        if !matches!(owner, Owner::Instance) {
            entity["environment_scope"] = json!(self.environment_scope);
        }
        Ok(entity)
    }
}

#[derive(Clone, Copy)]
pub(super) struct VariableScope<'a> {
    pub reference: &'a str,
    pub tag: bool,
    pub protected_at_creation: bool,
    pub environment: Option<&'a str>,
}

impl VariableScope<'_> {
    pub(super) async fn protected(
        self,
        repo: &crate::repository::Repo,
        permission: Permission,
    ) -> WebResult<bool> {
        if !self.protected_at_creation {
            return Ok(false);
        }
        let path = repo.path.clone();
        let name = self.reference.to_owned();
        let tag = self.tag;
        tokio::task::spawn_blocking(move || -> anyhow::Result<bool> {
            let name = name.as_bytes();
            if tag {
                let p = crate::protection::tags::Policy::load(&path)?;
                Ok(p.matches(name) && p.can_create(name, permission.level()))
            } else {
                let p = crate::protection::branches::Policy::load(&path)?;
                Ok(p.matches(name)
                    && (p.can_push(name, permission.level()) || p.can_merge(name, permission)))
            }
        })
        .await
        .map_err(internal)?
        .map_err(internal)
    }
}

const ENVIRONMENT_FILTER: &str = "(NOT protected OR $2)
     AND (environment_scope='*' OR $3::text=environment_scope OR $3::text LIKE
       replace(replace(replace(replace(environment_scope,chr(92),chr(92)||chr(92)),
         '%',chr(92)||'%'),'_',chr(92)||'_'),'*','%'))";
const ENVIRONMENT_ORDER: &str =
    "CASE WHEN environment_scope='*' THEN 0 WHEN environment_scope=$3 THEN 2 ELSE 1 END";

#[derive(FromRow)]
struct GroupVariable {
    group_id: i64,
    #[sqlx(flatten)]
    variable: Variable,
}

async fn inherited_variables(
    db: &mut PgConnection,
    repo: &crate::repository::Repo,
    actor: &str,
    scope: VariableScope<'_>,
) -> WebResult<Option<Vec<(Owner, Variable)>>> {
    let role: Option<String> =
        sqlx::query_scalar("SELECT role FROM project_access WHERE id=$1 AND actor=$2")
            .bind(repo.id)
            .bind(actor)
            .fetch_optional(&mut *db)
            .await
            .map_err(internal)?;
    let Some(permission) = role
        .as_deref()
        .map(Permission::from_role)
        .transpose()?
        .filter(|level| *level >= Permission::Write)
    else {
        return Ok(None);
    };
    let protected = scope.protected(repo, permission).await?;
    // CE builds variables in order: instance, outermost group, closest group, project.
    // Within a group or project it sends matching values from global to exact scope.
    let instance: Vec<Variable> =
        sqlx::query_as("SELECT * FROM ci_instance_variables WHERE NOT protected OR $1 ORDER BY id")
            .bind(protected)
            .fetch_all(&mut *db)
            .await
            .map_err(internal)?;
    let inherited: Vec<GroupVariable> = sqlx::query_as(&format!(
        "SELECT v.* FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
         CROSS JOIN LATERAL unnest(n.traversal_ids) WITH ORDINALITY a(id, ordinal)
         JOIN ci_group_variables v ON v.group_id=a.id
         WHERE p.id=$1 AND n.kind='group' AND {ENVIRONMENT_FILTER}
         ORDER BY a.ordinal,{ENVIRONMENT_ORDER},v.id"
    ))
    .bind(repo.id)
    .bind(protected)
    .bind(scope.environment)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    let rows: Vec<Variable> = sqlx::query_as(&format!(
        "SELECT * FROM ci_project_variables WHERE project_id=$1 AND {ENVIRONMENT_FILTER}
         ORDER BY {ENVIRONMENT_ORDER},id"
    ))
    .bind(repo.id)
    .bind(protected)
    .bind(scope.environment)
    .fetch_all(&mut *db)
    .await
    .map_err(internal)?;
    Ok(Some(
        instance
            .into_iter()
            .map(|row| (Owner::Instance, row))
            .chain(
                inherited
                    .into_iter()
                    .map(|row| (Owner::Group(row.group_id), row.variable)),
            )
            .chain(rows.into_iter().map(|row| (Owner::Project(repo.id), row)))
            .collect(),
    ))
}

pub(crate) async fn for_rules(
    app: &App,
    db: &mut PgConnection,
    repo: &crate::repository::Repo,
    revision: &crate::ci::Revision<'_>,
) -> WebResult<BTreeMap<String, String>> {
    inherited_variables(
        db,
        repo,
        revision.actor,
        VariableScope {
            reference: revision.name,
            tag: revision.tag,
            protected_at_creation: revision.protected,
            environment: None,
        },
    )
    .await?
    .unwrap_or_default()
    .into_iter()
    .map(|(owner, row)| {
        let value = row.plain(app, owner)?;
        Ok((row.key, value))
    })
    .collect()
}

pub(crate) enum ExpansionContext {
    Include,
    StaticIncludeRules,
    Bridge,
}

pub(crate) async fn for_expansion(
    app: &App,
    db: &mut PgConnection,
    repo: &crate::repository::Repo,
    actor: &str,
    revision: Option<&crate::ci::Revision<'_>>,
    context: ExpansionContext,
) -> WebResult<BTreeMap<String, crate::ci::ExpansionVariable>> {
    use crate::ci::ExpansionVariable;
    inherited_variables(
        db,
        repo,
        actor,
        VariableScope {
            reference: revision.map_or("", |ref_| ref_.name),
            tag: revision.is_some_and(|ref_| ref_.tag),
            protected_at_creation: revision.is_some_and(|ref_| ref_.protected),
            environment: None,
        },
    )
    .await?
    .unwrap_or_default()
    .into_iter()
    .map(|(owner, row)| {
        let opaque = row.masked
            || row.hidden
            // A bridge needs a Runner file reference. Static rules only use plain values.
            || (!matches!(context, ExpansionContext::Include) && row.variable_type == "file");
        let value = if opaque {
            ExpansionVariable::Masked
        } else {
            ExpansionVariable::Plain(row.plain(app, owner)?)
        };
        Ok((row.key, value))
    })
    .collect()
}

pub(super) async fn for_runner(
    app: &App,
    db: &mut PgConnection,
    repo: &crate::repository::Repo,
    pipeline: i64,
    schedule: Option<i64>,
    scope: VariableScope<'_>,
) -> WebResult<Vec<Value>> {
    let Some(rows) = inherited_variables(db, repo, &repo.actor, scope).await? else {
        return Ok(Vec::new());
    };
    let mut variables = Vec::with_capacity(rows.len());
    for (owner, row) in rows {
        variables.push(
            json!({"key":row.key,"value":row.plain(app, owner)?,"file":row.variable_type=="file",
            "masked":row.masked,"raw":row.raw,"public":false,"internal":false}),
        );
    }
    variables.extend(super::pipeline_variables::values(app, db, repo.id, pipeline, true).await?);
    if let Some(schedule) = schedule {
        variables
            .extend(super::pipeline_schedules::runner_variables(app, db, repo.id, schedule).await?);
    }
    Ok(variables)
}

async fn authorized(
    app: &App,
    headers: &HeaderMap,
    id: Option<&str>,
    kind: OwnerKind,
) -> WebResult<(Owner, Transaction<'static, Postgres>)> {
    if matches!(kind, OwnerKind::Instance) {
        return Ok((
            Owner::Instance,
            admin_accounts::admin_transaction(app, headers).await?,
        ));
    }
    let id = id.ok_or_else(missing)?;
    if matches!(kind, OwnerKind::Group) {
        let (actor, token) = access::authenticated_v4(&app.db, headers).await?;
        let mut tx = app.db.begin().await.map_err(internal)?;
        let group = groups::variable_owner(&mut tx, &actor, id).await?;
        access::lock_token(&mut tx, &actor, &token).await?;
        return Ok((Owner::Group(group), tx));
    }
    let (project, repo, token) = write::writable(app, headers, id).await?;
    let (mut tx, role) =
        crate::push_access::lease(&app.db, project.id, &repo.actor, repo.permission).await?;
    if role < Permission::Maintain {
        return Err(issues::forbidden());
    }
    access::lock_token(&mut tx, &repo.actor, &token).await?;
    Ok((Owner::Project(project.id), tx))
}

fn private(mut response: Response) -> Response {
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
}

async fn list(
    State(app): State<App>,
    Extension(kind): Extension<OwnerKind>,
    Path(VariablePath { id, .. }): Path<VariablePath>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Query(p): Query<Pagination>,
) -> WebResult<Response> {
    let (owner, mut tx) = authorized(&app, &headers, id.as_deref(), kind).await?;
    let (table, column, ty, id) = owner.store();
    let page = p.validate()?;
    let total: i64 = sqlx::query_scalar(&format!(
        "SELECT count(*) FROM {table} WHERE {column}=$1::text::{ty}"
    ))
    .bind(&id)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)?;
    let rows: Vec<Variable> = sqlx::query_as(&format!(
        "SELECT * FROM {table} WHERE {column}=$1::text::{ty} ORDER BY id LIMIT $2 OFFSET $3"
    ))
    .bind(id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    let data: Vec<Value> = rows
        .iter()
        .map(|v| v.entity(&app, owner))
        .collect::<WebResult<_>>()?;
    tx.commit().await.map_err(internal)?;
    Ok(private(page.response(
        &app.origin,
        &uri,
        data,
        total as u64,
    )?))
}

async fn find(
    db: &mut PgConnection,
    owner: Owner,
    key: &str,
    scope: Option<&str>,
) -> WebResult<Variable> {
    let scope = if matches!(owner, Owner::Instance) {
        None
    } else {
        scope
    };
    let (table, column, ty, id) = owner.store();
    let mut rows: Vec<Variable> = sqlx::query_as(&format!(
        "SELECT * FROM {table} WHERE {column}=$1::text::{ty} AND key=$2
         AND ($3::text IS NULL OR environment_scope=$3) ORDER BY id LIMIT 2 FOR UPDATE"
    ))
    .bind(id)
    .bind(key)
    .bind(scope)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    if rows.len() > 1 {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Select a variable by environment scope",
        ));
    }
    rows.pop().ok_or_else(|| match owner {
        Owner::Project(_) => WebError(StatusCode::NOT_FOUND, "404 Variable Not Found"),
        Owner::Group(_) => WebError(StatusCode::NOT_FOUND, "404 GroupVariable Not Found"),
        Owner::Instance => missing(),
    })
}
async fn detail(
    State(app): State<App>,
    Extension(kind): Extension<OwnerKind>,
    Path(VariablePath { id, key }): Path<VariablePath>,
    headers: HeaderMap,
    Query(f): Query<Filter>,
) -> WebResult<Response> {
    let (owner, mut tx) = authorized(&app, &headers, id.as_deref(), kind).await?;
    let result = find(
        &mut tx,
        owner,
        key.as_deref().ok_or_else(missing)?,
        f.scope.as_deref(),
    )
    .await?
    .entity(&app, owner)?;
    tx.commit().await.map_err(internal)?;
    Ok(private(Json(result).into_response()))
}
async fn remove(
    State(app): State<App>,
    Extension(kind): Extension<OwnerKind>,
    Path(VariablePath { id, key }): Path<VariablePath>,
    headers: HeaderMap,
    Query(f): Query<Filter>,
) -> WebResult<StatusCode> {
    let (owner, mut tx) = authorized(&app, &headers, id.as_deref(), kind).await?;
    let row = find(
        &mut tx,
        owner,
        key.as_deref().ok_or_else(missing)?,
        f.scope.as_deref(),
    )
    .await?;
    delete_row(&mut tx, owner, row.id).await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn delete_row(conn: &mut PgConnection, owner: Owner, id: i64) -> WebResult<()> {
    let (table, _, _, _) = owner.store();
    sqlx::query(&format!("DELETE FROM {table} WHERE id=$1"))
        .bind(id)
        .execute(conn)
        .await
        .map_err(internal)?;
    Ok(())
}

pub(super) fn maskable(value: &str, raw: bool) -> bool {
    value.chars().count() >= 8
        && !value.chars().any(char::is_whitespace)
        && (raw
            || value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_+=/@:.~-".contains(&b)))
}

fn validate(row: &Variable, value: &str, instance: bool) -> WebResult<()> {
    let value_too_long = if instance {
        let limit = if row.variable_type == "file" {
            50_000
        } else {
            10_000
        };
        value.chars().count() > limit
    } else {
        value.len() > 10_000
    };
    if !valid_variable_key(&row.key)
        || value_too_long
        || value.contains('\0')
        || !matches!(row.variable_type.as_str(), "file" | "env_var")
        || row.environment_scope.is_empty()
        || row.environment_scope.len() > 255
        || row.environment_scope.chars().any(char::is_control)
        || row
            .description
            .as_ref()
            .is_some_and(|s| s.chars().count() > 255 || s.contains('\0'))
    {
        return Err(bad_request(
            "Invalid variable key, value, type, scope or description",
        ));
    }
    if row.masked && !maskable(value, row.raw) {
        return Err(bad_request("Invalid masked variable value"));
    }
    Ok(())
}
async fn create(
    State(app): State<App>,
    Extension(kind): Extension<OwnerKind>,
    Path(VariablePath { id, .. }): Path<VariablePath>,
    headers: HeaderMap,
    NestedInput(data): NestedInput<Changes>,
) -> WebResult<Response> {
    let (owner, mut tx) = authorized(&app, &headers, id.as_deref(), kind).await?;
    let key = data.key.clone().unwrap_or_default();
    let Some(row) = create_row(&mut tx, &app, owner, data).await? else {
        if matches!(owner, Owner::Instance) {
            return Err(bad_request(DUPLICATE_KEY));
        }
        let message = json!({"message":{"key":[format!("({key}) has already been taken")]}});
        return Ok(private(
            (StatusCode::BAD_REQUEST, Json(message)).into_response(),
        ));
    };
    tx.commit().await.map_err(internal)?;
    Ok(private(
        (StatusCode::CREATED, Json(row.entity(&app, owner)?)).into_response(),
    ))
}

const DUPLICATE_KEY: &str = "Variable key already exists in this scope";

async fn create_row(
    conn: &mut PgConnection,
    app: &App,
    owner: Owner,
    data: Changes,
) -> WebResult<Option<Variable>> {
    let instance = matches!(owner, Owner::Instance);
    let hidden = !instance && data.masked_and_hidden.unwrap_or(false);
    let mut row = Variable {
        id: 0,
        key: data.key.ok_or_else(|| bad_request("Missing key"))?,
        encrypted_value: Vec::new(),
        protected: data.protected.unwrap_or(false),
        masked: hidden || data.masked.unwrap_or(false),
        hidden,
        raw: data.raw.unwrap_or(false),
        environment_scope: data
            .environment_scope
            .filter(|_| !instance)
            .unwrap_or_else(|| "*".into()),
        variable_type: data.variable_type.unwrap_or_else(|| "env_var".into()),
        description: data.description,
    };
    let value = data.value.ok_or_else(|| bad_request("Missing value"))?;
    validate(&row, &value, instance)?;
    row.encrypt(app, owner, &value)?;
    let (table, column, ty, id) = owner.store();
    let inserted=sqlx::query(&format!("INSERT INTO {table}({column},key,encrypted_value,variable_type,protected,raw,masked,hidden,description,environment_scope)
        VALUES($1::text::{ty},$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT DO NOTHING")).bind(id).bind(&row.key).bind(&row.encrypted_value).bind(&row.variable_type)
        .bind(row.protected).bind(row.raw).bind(row.masked).bind(row.hidden).bind(&row.description).bind(&row.environment_scope)
        .execute(conn).await.map_err(internal)?.rows_affected();
    Ok((inserted == 1).then_some(row))
}
fn write_error(error: sqlx::Error) -> WebError {
    if error
        .as_database_error()
        .is_some_and(|e| e.is_unique_violation())
    {
        bad_request(DUPLICATE_KEY)
    } else {
        internal(error)
    }
}
async fn update(
    State(app): State<App>,
    Extension(kind): Extension<OwnerKind>,
    Path(VariablePath { id, key }): Path<VariablePath>,
    headers: HeaderMap,
    Query(f): Query<Filter>,
    NestedInput(data): NestedInput<Changes>,
) -> WebResult<Response> {
    let (owner, mut tx) = authorized(&app, &headers, id.as_deref(), kind).await?;
    let mut data = data;
    // REST identifies variables by the URL key. Only the ID-based web editor can rename them.
    data.key = None;
    let scope = data
        .filter
        .take()
        .and_then(|v| v.environment_scope)
        .or(f.scope);
    let row = find(
        &mut tx,
        owner,
        key.as_deref().ok_or_else(missing)?,
        scope.as_deref(),
    )
    .await?;
    let row = update_row(&mut tx, &app, owner, row, data).await?;
    tx.commit().await.map_err(internal)?;
    Ok(private(Json(row.entity(&app, owner)?).into_response()))
}

async fn update_row(
    conn: &mut PgConnection,
    app: &App,
    owner: Owner,
    mut row: Variable,
    data: Changes,
) -> WebResult<Variable> {
    let instance = matches!(owner, Owner::Instance);
    if (!instance && data.masked_and_hidden.is_some()) || (row.hidden && data.masked == Some(false))
    {
        return Err(bad_request("Hidden variable visibility cannot be changed"));
    }
    let value = match data.value {
        Some(v) => v,
        None => row.plain(app, owner)?,
    };
    if !instance {
        row.key = data.key.unwrap_or(row.key);
        row.environment_scope = data.environment_scope.unwrap_or(row.environment_scope);
    }
    row.variable_type = data.variable_type.unwrap_or(row.variable_type);
    row.description = data.description.or(row.description);
    row.masked = data.masked.unwrap_or(row.masked);
    row.protected = data.protected.unwrap_or(row.protected);
    row.raw = data.raw.unwrap_or(row.raw);
    validate(&row, &value, instance)?;
    row.encrypt(app, owner, &value)?;
    let (table, _, _, _) = owner.store();
    sqlx::query(&format!("UPDATE {table} SET key=$2,encrypted_value=$3,variable_type=$4,protected=$5,raw=$6,masked=$7,description=$8,environment_scope=$9 WHERE id=$1"))
        .bind(row.id).bind(&row.key).bind(&row.encrypted_value).bind(&row.variable_type).bind(row.protected).bind(row.raw).bind(row.masked)
        .bind(&row.description).bind(&row.environment_scope).execute(conn).await.map_err(write_error)?;
    Ok(row)
}
