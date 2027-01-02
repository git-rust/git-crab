use crate::{
    App,
    access::{WebResult, internal},
    ci::inputs::compile_untrusted_full_regexp,
};
use sqlx::{FromRow, PgConnection, PgExecutor};
use uuid::Uuid;

#[derive(Clone, Copy)]
pub(crate) enum Forwarding {
    Npm,
    Pypi,
}

impl Forwarding {
    // Closed list of SQL identifiers. Only values are supplied by the caller.
    fn column(self) -> &'static str {
        match self {
            Self::Npm => "npm_package_requests_forwarding",
            Self::Pypi => "pypi_package_requests_forwarding",
        }
    }

    fn instance(self, app: &App) -> (bool, bool) {
        match self {
            Self::Npm => (
                app.npm_package_requests_forwarding,
                app.lock_npm_package_requests_forwarding,
            ),
            Self::Pypi => (
                app.pypi_package_requests_forwarding,
                app.lock_pypi_package_requests_forwarding,
            ),
        }
    }
}

pub(crate) async fn npm_forwarding<'c>(
    app: &App,
    db: impl PgExecutor<'c>,
    namespace: Option<i64>,
) -> WebResult<bool> {
    forwarding(app, db, namespace, Forwarding::Npm).await
}

pub(super) async fn forwarding<'c>(
    app: &App,
    db: impl PgExecutor<'c>,
    namespace: Option<i64>,
    kind: Forwarding,
) -> WebResult<bool> {
    let (default, locked) = kind.instance(app);
    let Some(namespace) = namespace.filter(|_| !locked) else {
        return Ok(default);
    };
    let column = kind.column();
    sqlx::query_scalar(&format!(
        "SELECT s.{column} FROM namespaces n
         JOIN namespace_package_settings s ON s.namespace_id=ANY(n.traversal_ids)
         WHERE n.id=$1 AND s.{column} IS NOT NULL
         ORDER BY s.lock_{column} DESC,
                  array_position(n.traversal_ids,s.namespace_id) DESC LIMIT 1"
    ))
    .bind(namespace)
    .fetch_optional(db)
    .await
    .map(|found| found.unwrap_or(default))
    .map_err(internal)
}

pub(crate) async fn npm_multi_project<'c>(
    app: &App,
    db: impl PgExecutor<'c>,
    namespace: Option<i64>,
) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT npm_allow_packages_in_multiple_projects FROM namespace_package_settings
         WHERE namespace_id=$1 AND npm_allow_packages_in_multiple_projects IS NOT NULL",
    )
    .bind(namespace)
    .fetch_optional(db)
    .await
    .map(|found| found.unwrap_or(app.npm_allow_packages_in_multiple_projects))
    .map_err(internal)
}

pub(super) async fn generic_duplicates_allowed(
    db: &mut PgConnection,
    project: Uuid,
    name: &str,
    version: &str,
) -> WebResult<bool> {
    let policy: Option<(bool, String)> = sqlx::query_as(
        "SELECT s.generic_duplicates_allowed,s.generic_duplicate_exception_regex
         FROM forge_projects p JOIN namespace_package_settings s ON s.namespace_id=p.namespace_id
         WHERE p.id=$1 FOR SHARE OF s",
    )
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    let Some((allowed, pattern)) = policy else {
        return Ok(true);
    };
    let pattern = compile_untrusted_full_regexp(&pattern)
        .ok_or_else(|| internal("invalid package rule regexp"))?;
    let exception = pattern.is_match(name.as_bytes()) || pattern.is_match(version.as_bytes());
    Ok(allowed != exception)
}

#[derive(FromRow)]
pub(crate) struct Flags {
    pub generic_duplicates_allowed: bool,
    pub generic_duplicate_exception_regex: String,
    pub npm_package_requests_forwarding: Option<bool>,
    pub lock_npm_package_requests_forwarding: bool,
    pub pypi_package_requests_forwarding: Option<bool>,
    pub lock_pypi_package_requests_forwarding: bool,
}

impl Default for Flags {
    fn default() -> Self {
        Self {
            generic_duplicates_allowed: true,
            generic_duplicate_exception_regex: String::new(),
            npm_package_requests_forwarding: None,
            lock_npm_package_requests_forwarding: false,
            pypi_package_requests_forwarding: None,
            lock_pypi_package_requests_forwarding: false,
        }
    }
}

#[derive(Clone, Copy)]
pub(crate) enum SettingsScope {
    Namespace(i64),
    Project { id: Uuid, parent: i64 },
}

impl SettingsScope {
    fn key(self) -> (Option<i64>, Option<Uuid>) {
        match self {
            Self::Namespace(id) => (Some(id), None),
            Self::Project { id, .. } => (None, Some(id)),
        }
    }
}

pub(crate) async fn flags<'c>(db: impl PgExecutor<'c>, scope: SettingsScope) -> WebResult<Flags> {
    let (namespace, project) = scope.key();
    sqlx::query_as(
        "SELECT generic_duplicates_allowed,generic_duplicate_exception_regex,
                npm_package_requests_forwarding,lock_npm_package_requests_forwarding,
                pypi_package_requests_forwarding,lock_pypi_package_requests_forwarding
         FROM namespace_package_settings WHERE namespace_id=$1 OR project_id=$2",
    )
    .bind(namespace)
    .bind(project)
    .fetch_optional(db)
    .await
    .map(|flags| flags.unwrap_or_default())
    .map_err(internal)
}

pub(crate) async fn forwarding_locked<'c>(
    app: &App,
    db: impl PgExecutor<'c>,
    scope: SettingsScope,
    kind: Forwarding,
) -> WebResult<bool> {
    if kind.instance(app).1 {
        return Ok(true);
    }
    let (parent, include_self) = match scope {
        SettingsScope::Namespace(id) => (id, false),
        SettingsScope::Project { parent, .. } => (parent, true),
    };
    let column = kind.column();
    sqlx::query_scalar(&format!(
        "SELECT EXISTS(SELECT FROM namespaces n JOIN namespace_package_settings s
           ON s.namespace_id=ANY(n.traversal_ids)
         WHERE n.id=$1 AND ($2 OR s.namespace_id<>n.id) AND s.lock_{column})"
    ))
    .bind(parent)
    .bind(include_self)
    .fetch_one(db)
    .await
    .map_err(internal)
}

pub(crate) async fn configured_forwarding(
    app: &App,
    db: &mut PgConnection,
    scope: SettingsScope,
    kind: Forwarding,
    configured: Option<bool>,
    locked: bool,
) -> WebResult<bool> {
    let namespace = match scope {
        SettingsScope::Namespace(id) => id,
        SettingsScope::Project { parent, .. } => {
            if let Some(value) = configured.filter(|_| !locked) {
                return Ok(value);
            }
            parent
        }
    };
    forwarding(app, db, Some(namespace), kind).await
}

pub(crate) async fn save_flags(
    db: &mut PgConnection,
    scope: SettingsScope,
    flags: &Flags,
) -> WebResult<()> {
    let (namespace, project) = scope.key();
    sqlx::query(
        "INSERT INTO namespace_package_settings(namespace_id,project_id,generic_duplicates_allowed,
          generic_duplicate_exception_regex,npm_package_requests_forwarding,lock_npm_package_requests_forwarding,
          pypi_package_requests_forwarding,lock_pypi_package_requests_forwarding)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(namespace_id,project_id) DO UPDATE SET
          generic_duplicates_allowed=EXCLUDED.generic_duplicates_allowed,
          generic_duplicate_exception_regex=EXCLUDED.generic_duplicate_exception_regex,
          npm_package_requests_forwarding=EXCLUDED.npm_package_requests_forwarding,
          lock_npm_package_requests_forwarding=EXCLUDED.lock_npm_package_requests_forwarding,
          pypi_package_requests_forwarding=EXCLUDED.pypi_package_requests_forwarding,
          lock_pypi_package_requests_forwarding=EXCLUDED.lock_pypi_package_requests_forwarding",
    )
    .bind(namespace)
    .bind(project)
    .bind(flags.generic_duplicates_allowed)
    .bind(&flags.generic_duplicate_exception_regex)
    .bind(flags.npm_package_requests_forwarding)
    .bind(flags.lock_npm_package_requests_forwarding)
    .bind(flags.pypi_package_requests_forwarding)
    .bind(flags.lock_pypi_package_requests_forwarding)
    .execute(&mut *db)
    .await
    .map_err(internal)?;
    let npm = flags.lock_npm_package_requests_forwarding;
    let pypi = flags.lock_pypi_package_requests_forwarding;
    if let Some(namespace) = namespace.filter(|_| npm || pypi) {
        sqlx::query(
            "UPDATE namespace_package_settings s SET
                 lock_npm_package_requests_forwarding=s.lock_npm_package_requests_forwarding AND NOT $2,
                 lock_pypi_package_requests_forwarding=s.lock_pypi_package_requests_forwarding AND NOT $3
             WHERE (($2 AND s.lock_npm_package_requests_forwarding) OR
                    ($3 AND s.lock_pypi_package_requests_forwarding)) AND (
                 s.namespace_id IN (SELECT id FROM namespaces WHERE id<>$1 AND $1=ANY(traversal_ids))
                 OR s.project_id IN (SELECT p.id FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
                                     WHERE $1=ANY(n.traversal_ids)))",
        )
        .bind(namespace)
        .bind(npm)
        .bind(pypi)
        .execute(db)
        .await
        .map_err(internal)?;
    }
    Ok(())
}
