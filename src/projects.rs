use crate::{
    App,
    access::{Permission, WebError, WebResult, authorize, identify, internal, missing, valid_name},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use serde::{Deserialize, Serialize};
use std::ffi::OsStr;
use tokio::process::Command;
use uuid::Uuid;

pub(crate) const FULL_REPACK_TIMESTAMP: &str = ".gitaly-full-repack-timestamp";

#[derive(Deserialize)]
pub struct NewProject {
    name: String,
}

#[derive(Serialize, sqlx::FromRow)]
pub struct Project {
    owner: String,
    name: String,
}

pub fn git() -> Command {
    clean_command("git")
}

pub fn clean_command(program: impl AsRef<OsStr>) -> Command {
    let mut command = Command::new(program);
    command
        .env_clear()
        .env(
            "PATH",
            std::env::var_os("PATH").unwrap_or_else(|| OsStr::new("/usr/bin:/bin").into()),
        )
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("LC_ALL", "C")
        .kill_on_drop(true);
    command
}

pub async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Json(input): Json<NewProject>,
) -> WebResult<(StatusCode, Json<Project>)> {
    let owner = identify(&app.db, &headers).await?;
    let settings = Creation {
        path: input.name.clone(),
        name: input.name.clone(),
        description: String::new(),
        default_branch: "main".into(),
        readme: false,
        protect_default_branch: false,
        visibility: "private".into(),
        topics: Vec::new(),
        namespace_id: None,
        require_resolved_discussions: false,
        squash_option: Default::default(),
        merge_method: None,
        pipeline_variable_role: Default::default(),
        issues_access_level: crate::v4::ci_visibility::Level::Enabled,
        wiki_level: Default::default(),
        pages_level: crate::package_policy::Level::Private,
        snippets_level: Default::default(),
        lfs_enabled: None,
        shared_runners_enabled: None,
        remove_source_branch_after_merge: false,
        request_access_enabled: true,
        packages_enabled: true,
        package_registry_level: Default::default(),
        build_timeout: None,
        ci_separated_caches: true,
        ci_forward_deployment_enabled: true,
        ci_forward_deployment_rollback_allowed: true,
        ci_visibility: None,
        merge_requests_access_level: None,
        repository_access_level: crate::v4::ci_visibility::Level::Enabled,
        releases_access_level: crate::v4::ci_visibility::Level::Enabled,
        container_registry_access_level: crate::v4::ci_visibility::Level::Enabled,
    };
    let created = create_for(&app, &owner, &settings).await?;
    Ok((
        if created.reserved {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        Json(Project {
            owner,
            name: input.name,
        }),
    ))
}

pub struct Creation {
    pub path: String,
    pub name: String,
    pub description: String,
    pub default_branch: String,
    pub readme: bool,
    pub(crate) protect_default_branch: bool,
    pub visibility: String,
    pub topics: Vec<String>,
    pub namespace_id: Option<i64>,
    pub require_resolved_discussions: bool,
    pub squash_option: crate::squash::Policy,
    pub merge_method: Option<crate::merge_method::Method>,
    pub(crate) issues_access_level: crate::v4::ci_visibility::Level,
    pub wiki_level: crate::v4::wiki::Level,
    pub pages_level: crate::package_policy::Level,
    pub snippets_level: crate::v4::wiki::Level,
    pub lfs_enabled: Option<bool>,
    pub shared_runners_enabled: Option<bool>,
    pub remove_source_branch_after_merge: bool,
    pub request_access_enabled: bool,
    pub packages_enabled: bool,
    pub package_registry_level: crate::package_policy::Level,
    pub pipeline_variable_role: crate::ci::OverrideRole,
    pub build_timeout: Option<i32>,
    pub ci_separated_caches: bool,
    pub ci_forward_deployment_enabled: bool,
    pub ci_forward_deployment_rollback_allowed: bool,
    pub(crate) ci_visibility: Option<crate::v4::ci_visibility::Settings>,
    pub(crate) merge_requests_access_level: Option<crate::v4::ci_visibility::Level>,
    pub(crate) repository_access_level: crate::v4::ci_visibility::Level,
    pub(crate) releases_access_level: crate::v4::ci_visibility::Level,
    pub(crate) container_registry_access_level: crate::v4::ci_visibility::Level,
}

#[derive(sqlx::FromRow)]
struct Reservation {
    id: Uuid,
    ready: bool,
    importing: bool,
    display_name: String,
    description: String,
    default_branch: String,
    seed_readme: bool,
    visibility_matches: bool,
    topics: Vec<String>,
    require_resolved_discussions: bool,
    squash_option: crate::squash::Policy,
    merge_method: Option<crate::merge_method::Method>,
    issues_access_level: crate::v4::ci_visibility::Level,
    wiki_level: crate::v4::wiki::Level,
    pages_level: crate::package_policy::Level,
    snippets_level: crate::v4::wiki::Level,
    lfs_enabled: Option<bool>,
    shared_runners_enabled: bool,
    remove_source_branch_after_merge: bool,
    request_access_enabled: bool,
    packages_enabled: bool,
    package_registry_level: crate::package_policy::Level,
    pipeline_variable_role: crate::ci::OverrideRole,
    build_timeout: Option<i32>,
    ci_separated_caches: bool,
    ci_forward_deployment_enabled: bool,
    ci_forward_deployment_rollback_allowed: bool,
    public_jobs: Option<bool>,
    builds_access_level: Option<crate::v4::ci_visibility::Level>,
    merge_requests_access_level: Option<crate::v4::ci_visibility::Level>,
    repository_access_level: Option<crate::v4::ci_visibility::Level>,
    releases_access_level: crate::v4::ci_visibility::Level,
    container_registry_access_level: crate::v4::ci_visibility::Level,
}

pub struct CreationResult {
    // The native API returns 201 to the client that reserved the path.
    reserved: bool,
    // The GitLab API also returns 201 when a retry completes a pending project.
    pub initialized: bool,
}
pub(crate) fn validate_project(path: &str, name: &str, description: &str) -> WebResult<()> {
    if !valid_name(path)
        || name.trim().is_empty()
        || name.len() > 255
        || name.chars().any(char::is_control)
        || description.len() > 2000
        || description.contains('\0')
    {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Invalid project path, name or description",
        ));
    }
    Ok(())
}

pub(crate) async fn validate_branch(branch: &str) -> WebResult<()> {
    if branch.is_empty()
        || branch.len() > 255
        || branch.starts_with('-')
        || branch.starts_with("refs/")
        || branch == "HEAD"
        || branch.contains('\0')
        || !git()
            .args(["check-ref-format", &format!("refs/heads/{branch}")])
            .output()
            .await
            .map_err(internal)?
            .status
            .success()
    {
        return Err(WebError(StatusCode::BAD_REQUEST, "Invalid default branch"));
    }
    Ok(())
}

// The project-creation and fork-link entry points use the same namespace policy.
const CREATION_ACCESS: &str = "SELECT n.id,n.full_path,a.actor,n.kind='user' OR (NOT forge_group_archived(n.id) AND NOT forge_group_pending_deletion(n.id) AND a.access_level >=
    CASE n.project_creation_level WHEN 'owner' THEN 50 WHEN 'maintainer' THEN 40 WHEN 'developer' THEN 30 ELSE 51 END) AS allowed
    FROM namespaces n JOIN namespace_access a ON a.namespace_id=n.id";

pub(crate) async fn creation_permissions(
    conn: &mut sqlx::PgConnection,
    actor: &str,
    namespaces: &[i64],
) -> WebResult<std::collections::HashMap<i64, bool>> {
    let rows: Vec<(i64, bool)> = sqlx::query_as(&format!(
        "SELECT id,allowed AND forge_personal_project_allowed(full_path) FROM ({CREATION_ACCESS}) n WHERE actor=$1 AND id=ANY($2)"
    ))
    .bind(actor)
    .bind(namespaces)
    .fetch_all(conn)
    .await
    .map_err(internal)?;
    Ok(rows.into_iter().collect())
}

pub(crate) async fn creation_namespace(
    conn: &mut sqlx::PgConnection,
    actor: &str,
    id: Option<i64>,
    path: &str,
) -> WebResult<String> {
    let (path, allowed, pending): (String, bool, bool) = sqlx::query_as(&format!(
        "SELECT full_path,allowed,forge_group_pending_deletion(id) FROM ({CREATION_ACCESS}) n WHERE actor=$1 AND (id=$2 OR ($2 IS NULL AND full_path=$3))",
    ))
    .bind(actor)
    .bind(id)
    .bind(path)
    .fetch_optional(conn)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    if pending {
        return Err(WebError(StatusCode::BAD_REQUEST, "Namespace is not valid"));
    }
    if !allowed {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Project creation is restricted in this group",
        ));
    }
    Ok(path)
}

pub async fn create_for(app: &App, actor: &str, settings: &Creation) -> WebResult<CreationResult> {
    validate_project(&settings.path, &settings.name, &settings.description)?;
    let branch = &settings.default_branch;
    validate_branch(branch).await?;
    // Persist the full initialization recipe; a retry cannot publish a differently seeded repository.
    let mut reserve = app.db.begin().await.map_err(internal)?;
    crate::v4::groups::lock(&mut reserve).await?;
    let owner = creation_namespace(&mut reserve, actor, settings.namespace_id, actor).await?;
    crate::v4::admin_accounts::require_project_creation(&mut reserve, &owner, Some(&settings.path))
        .await?;
    let shared_runners_enabled = crate::v4::groups::shared_runners::for_new_project(
        &mut reserve,
        &owner,
        settings.shared_runners_enabled,
    )
    .await?;
    let public_jobs = settings.ci_visibility.map(|settings| settings.public_jobs);
    let builds_access_level = settings
        .ci_visibility
        .map(|settings| settings.builds_access_level);
    let inserted = sqlx::query(
        "INSERT INTO projects(storage_id,owner,path,name,description,default_branch,seed_readme,require_resolved_discussions,squash_option,merge_method,visibility,topics,pipeline_variable_role,packages_enabled,package_registry_level,wiki_access_level,build_timeout,ci_separated_caches,public_jobs,builds_access_level,merge_requests_access_level,snippets_access_level,repository_access_level,releases_access_level,container_registry_access_level,ci_forward_deployment_enabled,ci_forward_deployment_rollback_allowed,pages_access_level,issues_access_level,lfs_enabled,shared_runners_enabled,remove_source_branch_after_merge,request_access_enabled)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33) ON CONFLICT (owner,path) DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(&owner)
    .bind(&settings.path)
    .bind(&settings.name)
    .bind(&settings.description)
    .bind(&settings.default_branch)
    .bind(settings.readme)
    .bind(settings.require_resolved_discussions)
    .bind(settings.squash_option)
    .bind(settings.merge_method)
    .bind(&settings.visibility)
    .bind(&settings.topics)
    .bind(settings.pipeline_variable_role).bind(settings.packages_enabled).bind(settings.package_registry_level).bind(settings.wiki_level)
    .bind(settings.build_timeout)
    .bind(settings.ci_separated_caches)
    .bind(public_jobs)
    .bind(builds_access_level)
    .bind(settings.merge_requests_access_level)
    .bind(settings.snippets_level)
    .bind(settings.repository_access_level)
    .bind(settings.releases_access_level)
    .bind(settings.container_registry_access_level)
    .bind(settings.ci_forward_deployment_enabled)
    .bind(settings.ci_forward_deployment_rollback_allowed)
    .bind(settings.pages_level)
    .bind(settings.issues_access_level)
    .bind(settings.lfs_enabled)
    .bind(shared_runners_enabled)
    .bind(settings.remove_source_branch_after_merge)
    .bind(settings.request_access_enabled)
    .execute(&mut *reserve)
    .await
    .map_err(crate::v4::groups::route_error)?
    .rows_affected();
    reserve.commit().await.map_err(internal)?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let row:Reservation=sqlx::query_as("SELECT id,ready,(import_digest IS NOT NULL OR EXISTS(SELECT FROM project_forks WHERE project_id=projects.id)) AS importing,coalesce(display_name,name) AS display_name,description,default_branch,seed_readme,require_resolved_discussions,squash_option,merge_method,topics,pipeline_variable_role,packages_enabled,package_registry_level,lfs_enabled,shared_runners_enabled,remove_source_branch_after_merge,request_access_enabled,issues_access_level,wiki_access_level AS wiki_level,pages_access_level AS pages_level,snippets_access_level AS snippets_level,visibility=forge_project_visibility_for(owner,$3) AS visibility_matches,build_timeout,ci_separated_caches,public_jobs,builds_access_level,merge_requests_access_level,repository_access_level,releases_access_level,container_registry_access_level,ci_forward_deployment_enabled,ci_forward_deployment_rollback_allowed
        FROM forge_projects AS projects WHERE owner=$1 AND name=$2 FOR UPDATE").bind(&owner).bind(&settings.path).bind(&settings.visibility)
        .fetch_one(&mut *tx).await.map_err(internal)?;
    if row.ready {
        return Ok(CreationResult {
            reserved: inserted == 1,
            initialized: false,
        });
    }
    if row.importing {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Repository import in progress",
        ));
    }
    if row.display_name != settings.name
        || row.description != settings.description
        || row.default_branch != settings.default_branch
        || row.squash_option != settings.squash_option
        || row.merge_method != settings.merge_method
        || row.issues_access_level != settings.issues_access_level
        || row.wiki_level != settings.wiki_level
        || row.pages_level != settings.pages_level
        || row.snippets_level != settings.snippets_level
        || row.lfs_enabled != settings.lfs_enabled
        || row.shared_runners_enabled != shared_runners_enabled
        || row.remove_source_branch_after_merge != settings.remove_source_branch_after_merge
        || row.request_access_enabled != settings.request_access_enabled
        || row.packages_enabled != settings.packages_enabled
        || row.package_registry_level != settings.package_registry_level
        || row.pipeline_variable_role != settings.pipeline_variable_role
        || row.build_timeout != settings.build_timeout
        || row.ci_separated_caches != settings.ci_separated_caches
        || row.ci_forward_deployment_enabled != settings.ci_forward_deployment_enabled
        || row.ci_forward_deployment_rollback_allowed
            != settings.ci_forward_deployment_rollback_allowed
        || row.public_jobs != public_jobs
        || row.builds_access_level != builds_access_level
        || row.merge_requests_access_level != settings.merge_requests_access_level
        || row
            .repository_access_level
            .unwrap_or(crate::v4::ci_visibility::Level::Enabled)
            != settings.repository_access_level
        || row.releases_access_level != settings.releases_access_level
        || row.container_registry_access_level != settings.container_registry_access_level
        || row.topics != settings.topics
        || !row.visibility_matches
        || row.seed_readme != settings.readme
        || row.require_resolved_discussions != settings.require_resolved_discussions
    {
        return Err(WebError(
            StatusCode::CONFLICT,
            "Project initialization is pending with different settings",
        ));
    }
    let final_path = app.repos.join(format!("{}.git", row.id));
    if !tokio::fs::try_exists(&final_path).await.map_err(internal)? {
        let staging = tempfile::Builder::new()
            .prefix(".init-")
            .tempdir_in(&*app.repos)
            .map_err(internal)?;
        let command = git()
            .args(["init", "--bare", "--template=", "--object-format=sha1"])
            .arg(format!("--initial-branch={branch}"))
            .arg(staging.path())
            .output()
            .await
            .map_err(internal)?;
        if !command.status.success() {
            return Err(internal(String::from_utf8_lossy(&command.stderr)));
        }
        if settings.readme {
            initial_readme(staging.path(), actor, settings).await?;
        }
        if settings.protect_default_branch {
            let initial = settings.readme.then_some(branch.as_str());
            crate::protection::branches::initialize_default(staging.path(), initial)?;
        }
        // Gitaly starts the repack clock when it publishes a new repository.
        tokio::fs::File::create_new(staging.path().join(FULL_REPACK_TIMESTAMP))
            .await
            .map_err(internal)?;
        tokio::fs::rename(staging.path(), &final_path)
            .await
            .map_err(internal)?;
    }
    sqlx::query("UPDATE forge_projects SET ready=true WHERE id=$1")
        .bind(row.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(CreationResult {
        reserved: inserted == 1,
        initialized: true,
    })
}

async fn initial_readme(repo: &std::path::Path, owner: &str, settings: &Creation) -> WebResult<()> {
    let work = tempfile::tempdir().map_err(internal)?;
    let mut contents = format!("# {}\n", settings.name);
    if !settings.description.is_empty() {
        contents.push('\n');
        contents.push_str(&settings.description);
        contents.push('\n');
    }
    tokio::fs::write(work.path().join("README.md"), contents)
        .await
        .map_err(internal)?;
    // The temporary worktree and index stay outside the published bare repository.
    for args in [
        &["add", "--", "README.md"][..],
        &["commit", "--no-gpg-sign", "-m", "Initial commit"],
    ] {
        let output = git()
            .arg("--git-dir")
            .arg(repo)
            .arg("--work-tree")
            .arg(work.path())
            .current_dir(work.path())
            .env("GIT_INDEX_FILE", work.path().join("forge-index"))
            .env("GIT_AUTHOR_NAME", owner)
            .env("GIT_COMMITTER_NAME", owner)
            .env("GIT_AUTHOR_EMAIL", format!("{owner}@forge.local"))
            .env("GIT_COMMITTER_EMAIL", format!("{owner}@forge.local"))
            .args(args)
            .output()
            .await
            .map_err(internal)?;
        if !output.status.success() {
            return Err(internal(String::from_utf8_lossy(&output.stderr)));
        }
    }
    Ok(())
}

pub async fn list(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Vec<Project>>> {
    let user = identify(&app.db, &headers).await?;
    sqlx::query_as("SELECT owner,name FROM project_access WHERE actor=$1 ORDER BY owner,name")
        .bind(user)
        .fetch_all(&app.db)
        .await
        .map(Json)
        .map_err(internal)
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    #[serde(skip_deserializing)]
    Guest,
    #[serde(skip_deserializing)]
    Planner,
    Reader,
    Writer,
    Maintainer,
}
impl Role {
    pub(crate) fn from_level(level: i32) -> WebResult<Self> {
        match level {
            10 => Ok(Self::Guest),
            15 => Ok(Self::Planner),
            20 => Ok(Self::Reader),
            30 => Ok(Self::Writer),
            40 => Ok(Self::Maintainer),
            _ => Err(WebError(
                StatusCode::BAD_REQUEST,
                "Supported project levels are 10, 15, 20, 30 and 40",
            )),
        }
    }
    fn name(self) -> &'static str {
        match self {
            Self::Guest => "guest",
            Self::Planner => "planner",
            Self::Reader => "reader",
            Self::Writer => "writer",
            Self::Maintainer => "maintainer",
        }
    }
    fn level(&self) -> i32 {
        match self {
            Self::Guest => 10,
            Self::Planner => 15,
            Self::Reader => 20,
            Self::Writer => 30,
            Self::Maintainer => 40,
        }
    }
}
pub(crate) enum MemberChange {
    Grant(Role),
    Add(Role),
    Set(Role),
    Remove { required: bool },
}

#[derive(Deserialize)]
pub struct Grant {
    role: Role,
    #[serde(default, deserialize_with = "crate::membership::expiry")]
    expires_at: crate::membership::Expiry,
}

pub(crate) async fn change_member(
    db: &mut sqlx::PgConnection,
    actor: &str,
    owner: &str,
    project: &str,
    user: &str,
    change: MemberChange,
    expires_at: crate::membership::Expiry,
) -> WebResult<()> {
    crate::v4::groups::lock(db).await?;
    let (id, role, current_owner): (Uuid, String, String) = sqlx::query_as(
        "SELECT id,role,owner FROM project_access WHERE actor=$1 AND id=forge_project_for_route($2,$3)",
    )
    .bind(actor)
    .bind(owner)
    .bind(project)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let permission = Permission::from_role(&role)?;
    if permission < Permission::Maintain {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Insufficient project permissions",
        ));
    }
    if user == current_owner {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Owner already has permanent access",
        ));
    }
    let (direct, inherited) = sqlx::query_as::<_, (Option<i32>, Option<i32>)>(
        "SELECT direct_level,group_level FROM project_membership WHERE id=$1 AND actor=$2",
    )
    .bind(id)
    .bind(user)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    .unwrap_or_default();
    if direct
        .max(inherited)
        .is_some_and(|level| level > i32::from(permission.level()))
    {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Cannot manage a higher project role",
        ));
    }
    crate::membership::validate_expiry(db, expires_at).await?;
    let role_change = match &change {
        MemberChange::Add(role) if direct.is_none() => Some(role),
        MemberChange::Set(role) if direct.is_some() => Some(role),
        _ => None,
    };
    if role_change
        .zip(inherited)
        .is_some_and(|(role, level)| role.level() < level)
    {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Access level cannot be lower than inherited membership",
        ));
    }
    let upsert = matches!(&change, MemberChange::Grant(_));
    match change {
        MemberChange::Remove { required } => {
            let result = sqlx::query("DELETE FROM members WHERE project_id=$1 AND username=$2")
                .bind(id)
                .bind(user)
                .execute(db)
                .await
                .map_err(internal)?;
            if required && result.rows_affected() == 0 {
                return Err(missing());
            }
        }
        MemberChange::Set(role) => {
            let result =
                sqlx::query("UPDATE members SET role=$3,expires_at=CASE WHEN $4 THEN $5 ELSE expires_at END WHERE project_id=$1 AND username=$2 AND forge_membership_active(expires_at)")
                    .bind(id)
                    .bind(user)
                    .bind(role.name())
                    .bind(expires_at.is_some())
                    .bind(expires_at.flatten())
                    .execute(db)
                    .await
                    .map_err(internal)?;
            if result.rows_affected() == 0 {
                return Err(missing());
            }
        }
        MemberChange::Grant(role) | MemberChange::Add(role) => {
            let known: bool =
                sqlx::query_scalar("SELECT EXISTS(SELECT FROM accounts WHERE username=$1)")
                    .bind(user)
                    .fetch_one(&mut *db)
                    .await
                    .map_err(internal)?;
            if !known {
                return Err(missing());
            }
            let result = sqlx::query(
                "INSERT INTO members(project_id,username,role,expires_at,created_by_id)
                VALUES($1,$2,$3,$4,(SELECT api_id FROM accounts WHERE username=$7))
                ON CONFLICT(project_id,username) DO UPDATE SET role=excluded.role,
                created_by_id=CASE WHEN forge_membership_active(members.expires_at)
                                   THEN members.created_by_id ELSE excluded.created_by_id END,
                created_at=CASE WHEN forge_membership_active(members.expires_at)
                                THEN members.created_at ELSE excluded.created_at END,
                expires_at=CASE WHEN $5 OR NOT forge_membership_active(members.expires_at)
                                THEN excluded.expires_at ELSE members.expires_at END
                WHERE $6 OR NOT forge_membership_active(members.expires_at)",
            )
            .bind(id)
            .bind(user)
            .bind(role.name())
            .bind(expires_at.flatten())
            .bind(expires_at.is_some())
            .bind(upsert)
            .bind(actor)
            .execute(db)
            .await
            .map_err(internal)?;
            if result.rows_affected() == 0 {
                return Err(WebError(
                    StatusCode::CONFLICT,
                    "User is already a direct project member",
                ));
            }
        }
    }
    Ok(())
}

pub async fn grant(
    State(app): State<App>,
    Path((owner, project, user)): Path<(String, String, String)>,
    headers: HeaderMap,
    Json(grant): Json<Grant>,
) -> WebResult<StatusCode> {
    let actor = identify(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    change_member(
        &mut tx,
        &actor,
        &owner,
        &project,
        &user,
        MemberChange::Grant(grant.role),
        grant.expires_at,
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

pub async fn revoke(
    State(app): State<App>,
    Path((owner, project, user)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let actor = identify(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    change_member(
        &mut tx,
        &actor,
        &owner,
        &project,
        &user,
        MemberChange::Remove { required: false },
        None,
    )
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Serialize, sqlx::FromRow)]
pub struct Member {
    #[serde(skip_serializing_if = "Option::is_none")]
    expires_at: Option<chrono::NaiveDate>,
    #[serde(skip_serializing_if = "Option::is_none")]
    direct_expires_at: Option<chrono::NaiveDate>,
    #[serde(skip_serializing_if = "Option::is_none")]
    direct_role: Option<String>,
    inherited: bool,
    removable: bool,
    username: String,
    role: String,
}

pub async fn members(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Vec<Member>>> {
    let actor = identify(&app.db, &headers).await?;
    let (id, _) = authorize(&app.db, &actor, &owner, &project, Permission::Maintain).await?;
    let rows=sqlx::query_as("SELECT actor AS username,project_access.role,
        forge_project_member_expiry(id,actor,true) AS expires_at,
        membership.expires_at AS direct_expires_at,membership.role AS direct_role,
        group_level IS NOT NULL AS inherited,direct_level IS NOT NULL AND direct_level<>50 AS removable
        FROM project_access LEFT JOIN members membership ON membership.project_id=id AND membership.username=actor
        AND forge_membership_active(membership.expires_at) WHERE id=$1 ORDER BY actor")
        .bind(id).fetch_all(&app.db).await.map_err(internal)?;
    Ok(Json(rows))
}

pub fn locked_git(path: &std::path::Path) -> Command {
    let mut command = clean_command("flock");
    command.args(["--shared", "--no-fork"]).arg(path).arg("git");
    command
}

#[cfg(target_os = "linux")]
fn hook_executable(command: &mut Command) -> std::io::Result<()> {
    use std::os::fd::AsRawFd;
    // The executable may already have been unlinked by an atomic upgrade.
    // Pass the exact running inode through flock, receive-pack and the hook.
    let executable = std::fs::File::open("/proc/self/exe")?;
    command.env(
        "FORGE_EXECUTABLE",
        format!("/proc/self/fd/{}", executable.as_raw_fd()),
    );
    // SAFETY: fcntl(F_SETFD) is async-signal-safe. The command owns the FD up to exec.
    unsafe {
        command.pre_exec(move || {
            rustix::io::fcntl_setfd(&executable, rustix::io::FdFlags::empty()).map_err(Into::into)
        });
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn hook_executable(command: &mut Command) -> std::io::Result<()> {
    command.env("FORGE_EXECUTABLE", std::env::current_exe()?);
    Ok(())
}

/// Common transport configuration. Direct pushes hold a shared policy lock through every ref update.
pub fn pack_git(
    app: &App,
    id: Uuid,
    write: bool,
    actor: &str,
    granted: Permission,
    credential: crate::push_access::Credential,
) -> std::io::Result<Command> {
    let storage = &app.repos;
    let mut command = if write {
        let mut command = locked_git(&storage.join(format!("{id}.git")));
        let mut hook = std::ffi::OsString::from("core.hooksPath=");
        hook.push(crate::protection::hook_path(storage));
        hook_executable(&mut command)?;
        crate::push_access::attach(&mut command, app, id, actor, granted, credential)?;
        command.arg("-c").arg(hook).env("FORGE_PUSH_USER", actor);
        command
    } else {
        git()
    };
    configure_pack(&mut command);
    Ok(command)
}

pub fn read_pack_git() -> Command {
    let mut command = git();
    configure_pack(&mut command);
    command
}

fn configure_pack(command: &mut Command) {
    command.args([
        "-c",
        "receive.fsckObjects=true",
        "-c",
        "receive.advertisePushOptions=true",
        "-c",
        "transfer.hideRefs=refs/forge/",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-c",
        "receive.maxInputSize=134217728",
    ]);
}
