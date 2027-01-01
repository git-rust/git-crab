// A private socketpair binds a receive-pack child to the identity authorized by its
// parent. No client-supplied identity or database credential crosses the hook boundary.
use crate::access::{
    Permission, WebError, WebResult, internal, lock_git_repository, missing, require_git_code,
};
use anyhow::{Context, Result, ensure};
use axum::http::StatusCode;
use sqlx::{PgPool, Postgres, Transaction};
use std::{
    collections::BTreeSet,
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::net::UnixStream,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    time::timeout,
};
use uuid::Uuid;

const REQUEST: u8 = 1;
const DEPLOY_WRITE: u8 = 2;

pub(crate) struct Authority {
    pub(crate) level: u8,
    pub(crate) deploy_keys: BTreeSet<i64>,
}

impl Authority {
    pub(crate) fn is_deploy(&self) -> bool {
        self.level == DEPLOY_WRITE
    }
}

#[derive(Clone, Copy)]
pub enum Credential {
    Token([u8; 32]),
    SshKey(Uuid),
    DeployKey(Uuid),
}
impl Credential {
    pub(crate) async fn valid(
        self,
        db: &mut sqlx::PgConnection,
        actor: &str,
    ) -> Result<bool, sqlx::Error> {
        match self {
            Self::Token(digest) => Ok(crate::access::lock_token(db, actor, &digest).await.is_ok()),
            Self::SshKey(key) => Ok(sqlx::query_scalar::<_, Uuid>(
                "SELECT id FROM authenticating_ssh_keys WHERE id=$1 AND username=$2 FOR KEY SHARE",
            )
            .bind(key)
            .bind(actor)
            .fetch_optional(db)
            .await?
            .is_some()),
            Self::DeployKey(_) => Ok(false),
        }
    }
}
pub fn attach(
    command: &mut Command,
    app: &crate::App,
    project: Uuid,
    actor: &str,
    initial: Permission,
    credential: Credential,
) -> io::Result<()> {
    let (parent, child) = UnixStream::pair()?;
    parent.set_nonblocking(true)?;
    let mut socket = tokio::net::UnixStream::from_std(parent)?;
    let repo = app.repos.join(format!("{project}.git"));
    let gate = crate::push_events::publication::gate(&repo)?;
    let inherited_gate = gate.try_clone()?;
    let metadata = tempfile::tempfile()?;
    command.env("FORGE_ACCESS_FD", child.as_raw_fd().to_string());
    command.env(
        crate::push_events::publication::METADATA_FD,
        metadata.as_raw_fd().to_string(),
    );
    // SAFETY: fcntl(F_SETFD) is async-signal-safe. The command owns these descriptors until exec.
    unsafe {
        command.pre_exec(move || {
            rustix::io::fcntl_setfd(&child, rustix::io::FdFlags::empty())?;
            rustix::io::fcntl_setfd(&inherited_gate, rustix::io::FdFlags::empty())?;
            rustix::io::fcntl_setfd(&metadata, rustix::io::FdFlags::empty())?;
            Ok(())
        });
    }
    let app = app.clone();
    let actor = actor.to_owned();
    tokio::spawn(async move {
        if socket.read_u8().await.ok() != Some(REQUEST) {
            return;
        }
        let result = timeout(Duration::from_secs(12), async {
            let mut tx = app.db.begin().await.map_err(internal)?;
            // Keep code settings stable from receive-pack authorization through ref publication.
            lock_git_repository(&mut tx, project).await?;
            let level = match credential {
                Credential::DeployKey(_) => {
                    // CE authorizes the writable key with the creator's current read access.
                    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR SHARE")
                        .bind(&actor)
                        .fetch_optional(&mut *tx)
                        .await
                        .map_err(internal)?
                        .ok_or_else(missing)?;
                    crate::v4::lifecycle::writable(&mut tx, project).await?;
                    require_git_code(&mut *tx, project, &actor, Permission::Read).await?;
                    DEPLOY_WRITE
                }
                credential => {
                    let level = lock_level(&mut tx, project, &actor, initial).await?;
                    require_git_code(&mut *tx, project, &actor, Permission::Write).await?;
                    if !credential.valid(&mut tx, &actor).await.map_err(internal)? {
                        return Err(missing());
                    }
                    level.level()
                }
            };
            let keys = project_deploy_keys(&mut tx, project, &actor).await?;
            if let Credential::DeployKey(key) = credential
                && !keys.iter().any(|(id, _)| *id == key)
            {
                return Err(missing());
            }
            let count = u32::try_from(keys.len()).map_err(internal)?;
            let mut response = Vec::with_capacity(5 + keys.len() * 8);
            response.push(level);
            response.extend_from_slice(&count.to_be_bytes());
            for (_, id) in keys {
                response.extend_from_slice(&id.to_be_bytes());
            }
            let gate = crate::push_events::publication::lock(repo, gate)
                .await
                .map_err(|error| {
                    eprintln!("project {project} push publication: {error:#}");
                    internal(error)
                })?;
            Ok((tx, response, gate))
        })
        .await;
        let Ok(Ok((tx, response, gate))) = result else {
            let _ = socket.write_u8(0).await;
            return;
        };
        if socket.write_all(&response).await.is_ok() {
            // receive-pack retains its copy through ref publication. EOF follows process exit.
            let mut byte = [0];
            while matches!(socket.read(&mut byte).await, Ok(1)) {}
        }
        drop(gate);
        let _ = tx.rollback().await;
        if let Err(error) = crate::push_events::drain(&app, project).await {
            eprintln!("pending push for project {project}: {error:#}");
        }
    });
    Ok(())
}
async fn project_deploy_keys(
    tx: &mut sqlx::PgConnection,
    project: Uuid,
    actor: &str,
) -> WebResult<Vec<(Uuid, i64)>> {
    // CE grants protected ref access through a writable key owned by the authenticated actor.
    // Lock the keys and attachments so a concurrent revoke cannot outlive this authorization.
    sqlx::query_as(
        "WITH owned AS MATERIALIZED (
            SELECT k.id,k.api_id,k.expires_at FROM ssh_keys k
            JOIN project_deploy_keys g ON g.key_id=k.id
            WHERE g.project_id=$1 AND g.can_push AND k.deploy AND k.username=$2
            ORDER BY k.id FOR SHARE OF k,g
        ) SELECT id,api_id FROM owned WHERE expires_at IS NULL OR expires_at>clock_timestamp()",
    )
    .bind(project)
    .bind(actor)
    .fetch_all(tx)
    .await
    .map_err(internal)
}

pub(crate) async fn lease(
    db: &PgPool,
    project: Uuid,
    actor: &str,
    initial: Permission,
) -> WebResult<(Transaction<'static, Postgres>, Permission)> {
    let mut tx = db.begin().await.map_err(internal)?;
    let level = lock_level(&mut tx, project, actor, initial).await?;
    Ok((tx, level))
}

pub(crate) async fn lock_level(
    tx: &mut sqlx::PgConnection,
    project: Uuid,
    actor: &str,
    initial: Permission,
) -> WebResult<Permission> {
    let granted = lock_membership(tx, project, actor, initial).await?;
    crate::v4::lifecycle::writable(tx, project).await?;
    if granted < Permission::Write {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Write access is no longer available",
        ));
    }
    Ok(granted)
}

pub(crate) async fn lock_membership(
    tx: &mut sqlx::PgConnection,
    project: Uuid,
    actor: &str,
    initial: Permission,
) -> WebResult<Permission> {
    sqlx::query("SET LOCAL lock_timeout='10s'")
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    // KEY SHARE coexists with metadata imports. Transfers explicitly take FOR UPDATE.
    sqlx::query("SELECT id FROM forge_projects WHERE id=$1 AND ready FOR KEY SHARE")
        .bind(project)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    // Direct and inherited role changes acquire a conflicting account lock before writing.
    sqlx::query("SELECT username FROM accounts WHERE username=$1 AND NOT blocked FOR SHARE")
        .bind(actor)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    let role: Option<String> =
        sqlx::query_scalar("SELECT role FROM project_access WHERE id=$1 AND actor=$2")
            .bind(project)
            .bind(actor)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?;
    let role = role.ok_or(WebError(
        StatusCode::FORBIDDEN,
        "Project access is no longer available",
    ))?;
    Ok(Permission::from_role(&role)?.min(initial))
}
pub(crate) fn authority() -> Result<Authority> {
    let fd: i32 = std::env::var("FORGE_ACCESS_FD")
        .context("missing server authorization channel")?
        .parse()?;
    ensure!(fd >= 3, "invalid server authorization channel");
    // SAFETY: fcntl takes an integer and returns EBADF for an invalid descriptor.
    let copy = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if copy < 0 {
        return Err(io::Error::last_os_error().into());
    }
    // SAFETY: the successful duplication created a fresh descriptor, owned here.
    let mut socket = unsafe { UnixStream::from_raw_fd(copy) };
    socket
        .peer_addr()
        .context("invalid server authorization socket")?;
    socket.set_read_timeout(Some(Duration::from_secs(15)))?;
    socket.write_all(&[REQUEST])?;
    let mut level = [0];
    socket
        .read_exact(&mut level)
        .context("server authorization ended")?;
    ensure!(
        matches!(level[0], DEPLOY_WRITE | 30 | 40 | 50),
        "write access is no longer available"
    );
    let mut count = [0; 4];
    socket.read_exact(&mut count)?;
    let mut deploy_keys = BTreeSet::new();
    for _ in 0..u32::from_be_bytes(count) {
        let mut id = [0; 8];
        socket.read_exact(&mut id)?;
        deploy_keys.insert(i64::from_be_bytes(id));
    }
    Ok(Authority {
        level: level[0],
        deploy_keys,
    })
}
