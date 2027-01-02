use super::{ApiRequest, DENIED, graphql_error};
use crate::{
    App,
    access::{authenticated_v4, internal, lock_token},
    ci::inputs::compile_untrusted_full_regexp,
    v4::{groups, packages::settings},
};
use async_graphql::{
    Context, Error, ID, InputObject, InputValueError, InputValueResult, MaybeUndefined, Result,
    Scalar, ScalarType, SimpleObject, Value,
};
use settings::Forwarding;
pub(super) use settings::SettingsScope;
use sqlx::{PgConnection, PgExecutor};
use uuid::Uuid;

#[derive(Clone)]
struct PackageRegexp(String);

#[Scalar(name = "UntrustedRegexp")]
impl ScalarType for PackageRegexp {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(pattern) = value else {
            return Err(InputValueError::expected_type(value));
        };
        if pattern.chars().count() > 255 || compile_untrusted_full_regexp(&pattern).is_none() {
            return Err(InputValueError::custom(
                "Invalid package exception regular expression",
            ));
        }
        Ok(Self(pattern))
    }

    fn to_value(&self) -> Value {
        Value::String(self.0.clone())
    }
}

#[derive(InputObject)]
#[graphql(name = "UpdateNamespacePackageSettingsInput")]
pub(super) struct SettingsInput {
    namespace_path: ID,
    generic_duplicates_allowed: Option<bool>,
    generic_duplicate_exception_regex: MaybeUndefined<PackageRegexp>,
    npm_package_requests_forwarding: MaybeUndefined<bool>,
    lock_npm_package_requests_forwarding: Option<bool>,
    pypi_package_requests_forwarding: MaybeUndefined<bool>,
    lock_pypi_package_requests_forwarding: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(name = "UpdateNamespacePackageSettingsPayload")]
pub(super) struct SettingsPayload {
    package_settings: Option<Settings>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(name = "PackageSettings")]
pub(super) struct Settings {
    maven_package_requests_forwarding: Option<bool>,
    generic_duplicates_allowed: bool,
    generic_duplicate_exception_regex: Option<PackageRegexp>,
    npm_package_requests_forwarding: Option<bool>,
    lock_npm_package_requests_forwarding: bool,
    npm_package_requests_forwarding_locked: bool,
    pypi_package_requests_forwarding: Option<bool>,
    lock_pypi_package_requests_forwarding: bool,
    pypi_package_requests_forwarding_locked: bool,
}

async fn membership<'c>(
    db: impl PgExecutor<'c>,
    scope: SettingsScope,
    actor: &str,
) -> Result<bool> {
    let allowed = match scope {
        SettingsScope::Namespace(id) => {
            sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM namespace_access WHERE namespace_id=$1 AND actor=$2
               AND access_level=50 AND NOT forge_group_archived(namespace_id)
               AND NOT forge_group_pending_deletion(namespace_id))",
            )
            .bind(id)
            .bind(actor)
            .fetch_one(db)
            .await
        }
        SettingsScope::Project { id, parent } => {
            sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM project_access a JOIN forge_projects p ON p.id=a.id
               WHERE a.id=$1 AND a.actor=$2 AND p.namespace_id=$3
                 AND greatest(a.direct_level,a.group_level)>=40
                 AND p.packages_enabled AND p.package_registry_level<>'disabled'
                 AND NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
                 AND NOT forge_group_archived(p.namespace_id) FOR SHARE OF p)",
            )
            .bind(id)
            .bind(actor)
            .bind(parent)
            .fetch_one(db)
            .await
        }
    };
    allowed.map_err(internal).map_err(graphql_error)
}

async fn resource(app: &App, db: &mut PgConnection, scope: SettingsScope) -> Result<Settings> {
    let flags = settings::flags(&mut *db, scope)
        .await
        .map_err(graphql_error)?;
    let locked = settings::forwarding_locked(app, &mut *db, scope, Forwarding::Npm)
        .await
        .map_err(graphql_error)?;
    let npm = settings::configured_forwarding(
        app,
        db,
        scope,
        Forwarding::Npm,
        flags.npm_package_requests_forwarding,
        locked,
    )
    .await
    .map_err(graphql_error)?;
    let pypi_locked = settings::forwarding_locked(app, &mut *db, scope, Forwarding::Pypi)
        .await
        .map_err(graphql_error)?;
    let pypi = settings::configured_forwarding(
        app,
        db,
        scope,
        Forwarding::Pypi,
        flags.pypi_package_requests_forwarding,
        pypi_locked,
    )
    .await
    .map_err(graphql_error)?;
    Ok(Settings {
        maven_package_requests_forwarding: None,
        generic_duplicates_allowed: flags.generic_duplicates_allowed,
        generic_duplicate_exception_regex: Some(PackageRegexp(
            flags.generic_duplicate_exception_regex,
        )),
        npm_package_requests_forwarding: Some(npm),
        lock_npm_package_requests_forwarding: flags.lock_npm_package_requests_forwarding,
        npm_package_requests_forwarding_locked: locked,
        pypi_package_requests_forwarding: Some(pypi),
        lock_pypi_package_requests_forwarding: flags.lock_pypi_package_requests_forwarding,
        pypi_package_requests_forwarding_locked: pypi_locked,
    })
}

pub(super) async fn read(ctx: &Context<'_>, scope: SettingsScope) -> Result<Option<Settings>> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() {
        return Ok(None);
    }
    let mut tx = request
        .app
        .db
        .begin()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    groups::lock_shared(&mut tx).await.map_err(graphql_error)?;
    if !membership(&mut *tx, scope, &request.actor).await? {
        return Ok(None);
    }
    let value = resource(&request.app, &mut tx, scope).await?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(Some(value))
}

pub(super) async fn update(ctx: &Context<'_>, input: SettingsInput) -> Result<SettingsPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let app = &request.app;
    let (actor, token) = authenticated_v4(&app.db, &request.headers)
        .await
        .map_err(graphql_error)?;
    let mut tx = app
        .db
        .begin()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    groups::lock(&mut tx).await.map_err(graphql_error)?;
    lock_token(&mut tx, &actor, &token)
        .await
        .map_err(graphql_error)?;
    let route: Option<(i64, Option<Uuid>)> = sqlx::query_as(
        "SELECT coalesce(r.namespace_id,p.namespace_id),p.id
         FROM namespace_routes r LEFT JOIN forge_projects p ON p.id=r.project_id
         WHERE r.full_path=$1 AND (r.namespace_id IS NOT NULL OR p.ready)",
    )
    .bind(input.namespace_path.as_str())
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let scope = match route.ok_or_else(|| Error::new(DENIED))? {
        (id, None) => SettingsScope::Namespace(id),
        (parent, Some(id)) => SettingsScope::Project { id, parent },
    };
    if !membership(&mut *tx, scope, &actor).await? {
        return Err(Error::new(DENIED));
    }
    let mut flags = settings::flags(&mut *tx, scope)
        .await
        .map_err(graphql_error)?;
    for (kind, requested, lock, current, current_lock) in [
        (
            Forwarding::Npm,
            input.npm_package_requests_forwarding,
            input.lock_npm_package_requests_forwarding,
            &mut flags.npm_package_requests_forwarding,
            &mut flags.lock_npm_package_requests_forwarding,
        ),
        (
            Forwarding::Pypi,
            input.pypi_package_requests_forwarding,
            input.lock_pypi_package_requests_forwarding,
            &mut flags.pypi_package_requests_forwarding,
            &mut flags.lock_pypi_package_requests_forwarding,
        ),
    ] {
        let configured = match requested {
            MaybeUndefined::Value(value) => Some(value),
            MaybeUndefined::Null => None,
            MaybeUndefined::Undefined => *current,
        };
        let locking = lock.unwrap_or(*current_lock);
        if configured == *current && locking == *current_lock {
            continue;
        }
        let locked = settings::forwarding_locked(app, &mut *tx, scope, kind)
            .await
            .map_err(graphql_error)?;
        if locked {
            let name = match kind {
                Forwarding::Npm => "Npm",
                Forwarding::Pypi => "Pypi",
            };
            return Ok(SettingsPayload {
                package_settings: None,
                errors: vec![format!(
                    "{name} package requests forwarding cannot be changed because it is locked by an ancestor"
                )],
                client_mutation_id: input.client_mutation_id,
            });
        }
        *current = if locking && configured.is_none() {
            Some(
                settings::configured_forwarding(app, &mut tx, scope, kind, None, locked)
                    .await
                    .map_err(graphql_error)?,
            )
        } else {
            configured
        };
        *current_lock = locking;
    }
    if let Some(allowed) = input.generic_duplicates_allowed {
        flags.generic_duplicates_allowed = allowed;
    }
    match input.generic_duplicate_exception_regex {
        MaybeUndefined::Null => flags.generic_duplicate_exception_regex.clear(),
        MaybeUndefined::Value(pattern) => flags.generic_duplicate_exception_regex = pattern.0,
        MaybeUndefined::Undefined => {}
    }
    settings::save_flags(&mut tx, scope, &flags)
        .await
        .map_err(graphql_error)?;
    let mut value = resource(app, &mut tx, scope).await?;
    // CE returns null for an explicit reset in this mutation. A subsequent
    // registry request resolves the inherited setting from the namespace.
    if input.pypi_package_requests_forwarding.is_null()
        && flags.pypi_package_requests_forwarding.is_none()
    {
        value.pypi_package_requests_forwarding = None;
    }
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(SettingsPayload {
        package_settings: Some(value),
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}
