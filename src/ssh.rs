use crate::{
    App,
    access::{Permission, authorize_repository, require_git_code, valid_name},
    projects::pack_git,
};
use anyhow::{Context, Result, ensure};
use russh::{
    Channel, ChannelId, ChannelOpenFailure, MethodKind,
    keys::{Algorithm, HashAlg, PrivateKey, ssh_key::LineEnding},
    server::{self, Auth, Msg, Session, VerifiedPublicKey},
};
use std::{
    collections::HashMap,
    fs,
    io::{self, Write},
    net::SocketAddr,
    path::Path,
    process::Stdio,
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    process::Child,
    sync::Semaphore,
    task::AbortHandle,
    time::timeout,
};
use uuid::Uuid;

pub const HOST_KEY: &str = ".forge-ssh-host-key";

fn host_key(storage: &Path) -> Result<PrivateKey> {
    let path = storage.join(HOST_KEY);
    if !path.try_exists()? {
        let key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519)?;
        let mut file = tempfile::NamedTempFile::new_in(storage)?;
        file.write_all(key.to_openssh(LineEnding::LF)?.as_bytes())?;
        file.as_file().sync_all()?;
        file.persist_noclobber(&path)?;
        fs::File::open(storage)?.sync_all()?;
    }
    russh::keys::load_secret_key(path, None).context("load SSH host key")
}

#[derive(Clone, serde::Serialize)]
pub struct Info {
    pub port: u16,
    pub fingerprint: String,
}

pub struct Endpoint {
    socket: TcpListener,
    config: Arc<server::Config>,
    pub info: Info,
}

pub async fn bind(
    storage: &Path,
    address: Option<SocketAddr>,
    public_port: Option<u16>,
) -> Result<Option<Endpoint>> {
    let Some(address) = address else {
        return Ok(None);
    };
    let key = host_key(storage)?;
    let fingerprint = key.public_key().fingerprint(HashAlg::Sha256).to_string();
    let config = Arc::new(server::Config {
        methods: (&[MethodKind::PublicKey][..]).into(),
        // OpenSSH probes methods with "none". Keep the normal delay for failed keys.
        auth_rejection_time_initial: Some(Duration::ZERO),
        keys: vec![key],
        inactivity_timeout: Some(Duration::from_secs(300)),
        ..Default::default()
    });
    let socket = TcpListener::bind(address).await?;
    let addr = socket.local_addr()?;
    eprintln!("SSH listening on {addr} ({fingerprint})");
    Ok(Some(Endpoint {
        socket,
        config,
        info: Info {
            port: public_port.unwrap_or(addr.port()),
            fingerprint,
        },
    }))
}
pub async fn listen(app: App, endpoint: Option<Endpoint>) -> Result<()> {
    let Some(Endpoint { socket, config, .. }) = endpoint else {
        return std::future::pending().await;
    };
    let connections = Arc::new(Semaphore::new(64));
    loop {
        let (socket, _) = socket.accept().await?;
        let Ok(permit) = connections.clone().try_acquire_owned() else {
            continue;
        };
        let handler = Connection {
            app: app.clone(),
            key: None,
            sessions: HashMap::new(),
        };
        let config = config.clone();
        tokio::spawn(async move {
            let _permit = permit;
            if let Ok(Ok(session)) = timeout(
                Duration::from_secs(20),
                server::run_stream(config, socket, handler),
            )
            .await
            {
                let _ = session.await;
            }
        });
    }
}

struct CommandPath<'a> {
    write: bool,
    lfs: bool,
    wiki: bool,
    owner: &'a str,
    project: &'a str,
    snippet: Option<(i64, Option<&'a str>)>,
}
fn command_path(raw: &[u8]) -> Option<CommandPath<'_>> {
    let (service, path) = std::str::from_utf8(raw).ok()?.split_once(' ')?;
    let (write, lfs, path) = match service {
        "git-upload-pack" => (false, false, path),
        "git-receive-pack" => (true, false, path),
        "git-lfs-authenticate" => {
            let (repo, operation) = path.rsplit_once(' ')?;
            match operation {
                "download" => (false, true, repo),
                "upload" => (true, true, repo),
                _ => return None,
            }
        }
        _ => return None,
    };
    let path = path
        .strip_prefix('\'')
        .and_then(|p| p.strip_suffix('\''))
        .unwrap_or(path);
    let path = path.strip_prefix('/').unwrap_or(path);
    let (owner, project) = path.rsplit_once('/')?;
    if !lfs && let Some(number) = crate::git_http::snippet_number(project) {
        let container = if owner == "snippets" {
            Some(None)
        } else {
            owner
                .strip_suffix("/snippets")
                .filter(|path| path.contains('/') && crate::namespaces::valid_path(path))
                .map(Some)
        };
        if let Some(container) = container {
            return Some(CommandPath {
                write,
                lfs,
                wiki: false,
                owner,
                project,
                snippet: Some((number, container)),
            });
        }
    }
    let project = project.strip_suffix(".git").unwrap_or(project);
    let (project, wiki) = project
        .strip_suffix(".wiki")
        .map_or((project, false), |p| (p, true));
    (crate::namespaces::valid_path(owner) && valid_name(project) && !(lfs && wiki)).then_some(
        CommandPath {
            wiki,
            write,
            lfs,
            owner,
            project,
            snippet: None,
        },
    )
}

struct Slot {
    channel: Option<Channel<Msg>>,
    protocol: Option<String>,
    worker: Option<AbortHandle>,
}
impl Drop for Slot {
    fn drop(&mut self) {
        if let Some(task) = self.worker.take() {
            task.abort();
        }
    }
}
#[derive(Clone, Copy)]
enum SshKey {
    Account(Uuid),
    Deploy(Uuid),
}

impl SshKey {
    fn account_id(self) -> Option<Uuid> {
        match self {
            Self::Account(id) => Some(id),
            Self::Deploy(_) => None,
        }
    }
}

struct Connection {
    app: App,
    key: Option<SshKey>,
    sessions: HashMap<ChannelId, Slot>,
}

impl server::Handler for Connection {
    type Error = anyhow::Error;
    async fn auth_publickey(
        &mut self,
        user: &str,
        verified: VerifiedPublicKey<'_>,
    ) -> Result<Auth> {
        if user != "git"
            || !crate::ssh_keys::supported(verified.public_key)
            || matches!(verified.algorithm, Algorithm::Rsa { hash: None })
        {
            return Ok(Auth::reject());
        }
        let fingerprint = verified.public_key.fingerprint(HashAlg::Sha256).to_string();
        let public = crate::ssh_keys::material(verified.public_key)
            .map_err(|_| anyhow::anyhow!("cannot encode verified public key"))?;
        let key: Option<(Uuid, bool)> = sqlx::query_as(
            "UPDATE ssh_keys AS stored
             SET last_used_at=clock_timestamp(), public_key=coalesce(stored.public_key,$2)
             WHERE stored.fingerprint=$1 AND (
                 (NOT stored.deploy AND EXISTS (
                     SELECT FROM authenticating_ssh_keys active WHERE active.id=stored.id
                 )) OR (
                     stored.deploy AND stored.usage_type IN ('auth','auth_and_signing')
                     AND (stored.expires_at IS NULL OR stored.expires_at>clock_timestamp())
                     AND EXISTS (SELECT FROM project_deploy_keys grant_row WHERE grant_row.key_id=stored.id)
                 )
             )
             RETURNING stored.id, stored.deploy",
        )
        .bind(fingerprint)
        .bind(public)
        .fetch_optional(&self.app.db)
        .await?;
        self.key = key.map(|(id, deploy)| {
            if deploy {
                SshKey::Deploy(id)
            } else {
                SshKey::Account(id)
            }
        });
        Ok(if self.key.is_some() {
            Auth::Accept
        } else {
            Auth::reject()
        })
    }
    async fn channel_open_session(
        &mut self,
        channel: Channel<Msg>,
        reply: server::ChannelOpenHandle,
        _: &mut Session,
    ) -> Result<()> {
        if self.sessions.len() >= 8 {
            reply.reject(ChannelOpenFailure::ResourceShortage).await;
        } else {
            self.sessions.insert(
                channel.id(),
                Slot {
                    channel: Some(channel),
                    protocol: None,
                    worker: None,
                },
            );
            reply.accept().await;
        }
        Ok(())
    }
    async fn channel_close(&mut self, id: ChannelId, _: &mut Session) -> Result<()> {
        self.sessions.remove(&id);
        Ok(())
    }
    async fn env_request(
        &mut self,
        id: ChannelId,
        name: &str,
        value: &str,
        session: &mut Session,
    ) -> Result<()> {
        if let Some(slot) = self.sessions.get_mut(&id)
            && slot.channel.is_some()
            && name == "GIT_PROTOCOL"
            && matches!(value, "version=1" | "version=2")
        {
            slot.protocol = Some(value.to_owned());
            session.channel_success(id)?;
        } else {
            session.channel_failure(id)?;
        }
        Ok(())
    }
    async fn pty_request(
        &mut self,
        id: ChannelId,
        _: &str,
        _: u32,
        _: u32,
        _: u32,
        _: u32,
        _: &[(russh::Pty, u32)],
        session: &mut Session,
    ) -> Result<()> {
        session.channel_failure(id)?;
        Ok(())
    }
    async fn shell_request(&mut self, id: ChannelId, session: &mut Session) -> Result<()> {
        session.channel_failure(id)?;
        session.close(id)?;
        Ok(())
    }
    async fn subsystem_request(
        &mut self,
        id: ChannelId,
        _: &str,
        session: &mut Session,
    ) -> Result<()> {
        session.channel_failure(id)?;
        session.close(id)?;
        Ok(())
    }
    async fn exec_request(
        &mut self,
        id: ChannelId,
        data: &[u8],
        session: &mut Session,
    ) -> Result<()> {
        let Some(cmd) = command_path(data) else {
            session.channel_failure(id)?;
            session.close(id)?;
            return Ok(());
        };
        let Some(slot) = self.sessions.get_mut(&id) else {
            session.channel_failure(id)?;
            return Ok(());
        };
        let Some(channel) = slot.channel.take() else {
            session.channel_failure(id)?;
            return Ok(());
        };
        let Some(key) = self.key else {
            session.channel_failure(id)?;
            session.close(id)?;
            return Ok(());
        };
        // An SSH connection can outlive the account key or a deploy grant.
        let account: Option<String> = match key {
            SshKey::Account(id) => {
                sqlx::query_scalar("SELECT username FROM authenticating_ssh_keys WHERE id=$1")
                    .bind(id)
                    .fetch_optional(&self.app.db)
                    .await?
            }
            SshKey::Deploy(_) => None,
        };
        if let Some((snippet, project)) = cmd.snippet {
            let (SshKey::Account(key), Some(username)) = (key, account) else {
                session.channel_failure(id)?;
                session.close(id)?;
                return Ok(());
            };
            let Ok(permit) = self.app.transfers.clone().try_acquire_owned() else {
                session.channel_failure(id)?;
                session.close(id)?;
                return Ok(());
            };
            let app = self.app.clone();
            let project = project.map(str::to_owned);
            let protocol = slot.protocol.clone();
            let write = cmd.write;
            session.channel_success(id)?;
            slot.worker = Some(
                tokio::spawn(async move {
                    let _permit = permit;
                    let (mut rx, tx) = channel.split();
                    let result = async {
                        if write {
                            let stage = crate::v4::snippets::receive::Stage::new(
                                &app,
                                snippet,
                                &username,
                                project.as_deref(),
                            )
                            .await
                            .map_err(|error| anyhow::anyhow!(error.1))?;
                            let status = staged_receive(&app, stage.path(), &mut rx, &tx).await?;
                            stage
                                .finish(&app, crate::push_access::Credential::SshKey(key))
                                .await
                                .map_err(|error| anyhow::anyhow!(error.1))?;
                            let mut output = tx.make_writer();
                            output.write_all(&status).await?;
                            output.flush().await?;
                            Ok::<_, anyhow::Error>(0)
                        } else {
                            let (repo, guard) = crate::v4::snippets::git_read(
                                &app,
                                snippet,
                                &username,
                                project.as_deref(),
                            )
                            .await
                            .map_err(|error| anyhow::anyhow!(error.1))?;
                            let mut command = crate::projects::read_pack_git();
                            if let Some(protocol) = protocol {
                                command.env("GIT_PROTOCOL", protocol);
                            }
                            let child = command
                                .arg("upload-pack")
                                .arg(app.repos.join(format!("{repo}.git")))
                                .stdin(Stdio::piped())
                                .stdout(Stdio::piped())
                                .stderr(Stdio::piped())
                                .spawn()?;
                            let result = pipe_git(child, &mut rx, &tx).await;
                            drop(guard);
                            result
                        }
                    };
                    let code = match timeout(Duration::from_secs(300), result).await {
                        Ok(Ok(code)) => code,
                        Ok(Err(_)) => {
                            let _ = tx
                                .make_writer_ext(Some(1))
                                .write_all(b"Snippet Git operation failed\n")
                                .await;
                            1
                        }
                        Err(_) => 1,
                    };
                    let _ = tx.exit_status(code).await;
                    let _ = tx.eof().await;
                    let _ = tx.close().await;
                })
                .abort_handle(),
            );
            return Ok(());
        }
        let permission = if cmd.write {
            Permission::Write
        } else {
            Permission::Read
        };
        let access = match key {
            SshKey::Account(_) => {
                if let Some(username) = account {
                    let access = if !cmd.write && !cmd.lfs {
                        crate::access::readable_git_project(
                            &self.app.db,
                            &username,
                            cmd.owner,
                            cmd.project,
                            cmd.wiki,
                        )
                        .await
                        .map(|project| (project, Permission::Read))
                    } else {
                        authorize_repository(
                            &self.app.db,
                            &username,
                            cmd.owner,
                            cmd.project,
                            permission,
                            cmd.lfs,
                        )
                        .await
                    };
                    access
                        .ok()
                        .map(|(project, granted)| (project, username, granted))
                } else {
                    None
                }
            }
            SshKey::Deploy(key_id) if !cmd.wiki && !cmd.lfs => {
                let grant: Option<(Uuid, String)> = sqlx::query_as(
                    "SELECT project.id, stored.username
                     FROM ssh_keys stored
                     JOIN project_deploy_keys grant_row ON grant_row.key_id=stored.id
                     JOIN forge_projects project ON project.id=grant_row.project_id
                     WHERE stored.id=$1 AND stored.deploy
                       AND stored.usage_type IN ('auth','auth_and_signing')
                       AND (stored.expires_at IS NULL OR stored.expires_at>clock_timestamp())
                       AND project.id=forge_project_for_route($2,$3) AND project.ready
                       AND forge_repository_code_enabled(project.id)
                       AND (NOT $4 OR (
                           grant_row.can_push AND NOT project.archived
                           AND project.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(project.namespace_id)
                       ))",
                )
                .bind(key_id)
                .bind(cmd.owner)
                .bind(cmd.project)
                .bind(cmd.write)
                .fetch_optional(&self.app.db)
                .await?;
                grant.map(|(project, username)| (project, username, permission))
            }
            SshKey::Deploy(_) => None,
        };
        let Some((project_id, username, granted)) = access else {
            session.channel_failure(id)?;
            session.close(id)?;
            return Ok(());
        };
        if !cmd.wiki
            && (cmd.write || cmd.lfs)
            && require_git_code(&self.app.db, project_id, &username, permission)
                .await
                .is_err()
        {
            session.channel_failure(id)?;
            session.close(id)?;
            return Ok(());
        }
        if cmd.lfs {
            let href = format!(
                "{}{}/{}.git/info/lfs",
                self.app.origin, cmd.owner, cmd.project
            );
            let key = key.account_id().context("missing account SSH key")?;
            let reply = self
                .app
                .lfs_signer
                .authentication(href, key, project_id, cmd.write)?;
            session.channel_success(id)?;
            session.data(id, reply)?;
            session.exit_status_request(id, 0)?;
            session.eof(id)?;
            session.close(id)?;
            return Ok(());
        }
        let Ok(permit) = self.app.transfers.clone().try_acquire_owned() else {
            session.channel_failure(id)?;
            session.close(id)?;
            return Ok(());
        };
        if cmd.wiki && cmd.write {
            let key = key.account_id().context("missing account SSH key")?;
            let app = self.app.clone();
            session.channel_success(id)?;
            slot.worker = Some(
                tokio::spawn(async move {
                    let _permit = permit;
                    let (mut rx, tx) = channel.split();
                    let request =
                        wiki_receive(&app, project_id, &username, granted, key, &mut rx, &tx);
                    let code = match timeout(Duration::from_secs(300), request).await {
                        Ok(Ok(())) => 0,
                        Ok(Err(error)) => {
                            let _ = tx
                                .make_writer_ext(Some(1))
                                .write_all(format!("Wiki push rejected: {error}\n").as_bytes())
                                .await;
                            1
                        }
                        Err(_) => 1,
                    };
                    let _ = tx.exit_status(code).await;
                    let _ = tx.eof().await;
                    let _ = tx.close().await;
                })
                .abort_handle(),
            );
            return Ok(());
        }
        let (mut command, path) = if cmd.wiki {
            if crate::v4::wiki::git_read(&self.app, project_id, &username)
                .await
                .is_err()
            {
                session.channel_failure(id)?;
                session.close(id)?;
                return Ok(());
            }
            (
                crate::projects::read_pack_git(),
                crate::v4::wiki::storage::path(&self.app.repos, project_id),
            )
        } else {
            (
                pack_git(
                    &self.app,
                    project_id,
                    cmd.write,
                    &username,
                    granted,
                    match key {
                        SshKey::Account(id) => crate::push_access::Credential::SshKey(id),
                        SshKey::Deploy(id) => crate::push_access::Credential::DeployKey(id),
                    },
                )?,
                self.app.repos.join(format!("{project_id}.git")),
            )
        };
        if let Some(protocol) = &slot.protocol {
            command.env("GIT_PROTOCOL", protocol);
        }
        let child = command
            .arg(if cmd.write {
                "receive-pack"
            } else {
                "upload-pack"
            })
            .arg(path)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        session.channel_success(id)?;
        slot.worker = Some(
            tokio::spawn(async move {
                let _permit = permit;
                let (mut rx, tx) = channel.split();
                let code =
                    match timeout(Duration::from_secs(300), pipe_git(child, &mut rx, &tx)).await {
                        Ok(Ok(code)) => code,
                        _ => 1,
                    };
                let _ = tx.exit_status(code).await;
                let _ = tx.eof().await;
                let _ = tx.close().await;
            })
            .abort_handle(),
        );
        Ok(())
    }
}

async fn write_pack_input(
    rx: &mut russh::ChannelReadHalf,
    mut stdin: tokio::process::ChildStdin,
    limit: u64,
) -> Result<()> {
    let mut input = rx.make_reader();
    let mut bytes = [0u8; 32768];
    let mut total = 0u64;
    loop {
        let count = input.read(&mut bytes).await?;
        if count == 0 {
            break;
        }
        total += count as u64;
        ensure!(total <= limit, "SSH request too large");
        if let Err(error) = stdin.write_all(&bytes[..count]).await {
            if error.kind() == io::ErrorKind::BrokenPipe {
                break;
            }
            return Err(error.into());
        }
    }
    Ok(())
}

// SSH Git clients wait for the initial advertisement before sending their pack. Keep the
// final report-status packets private until SQL and Git both record the accepted head.
async fn wiki_receive(
    app: &App,
    project: Uuid,
    actor: &str,
    permission: Permission,
    key: Uuid,
    rx: &mut russh::ChannelReadHalf,
    tx: &russh::ChannelWriteHalf<Msg>,
) -> Result<()> {
    use crate::v4::wiki::receive::Stage;
    let stage = Stage::new(app, project, actor)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let status = staged_receive(app, stage.path(), rx, tx).await?;
    stage
        .finish(app, permission, crate::push_access::Credential::SshKey(key))
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let mut output = tx.make_writer();
    output.write_all(&status).await?;
    output.flush().await?;
    Ok(())
}

async fn staged_receive(
    app: &App,
    path: &std::path::Path,
    rx: &mut russh::ChannelReadHalf,
    tx: &russh::ChannelWriteHalf<Msg>,
) -> Result<Vec<u8>> {
    use crate::v4::wiki::receive::pack_command;
    let mut adv = pack_command();
    let advertisement = adv
        .args(["receive-pack", "--advertise-refs"])
        .arg(path)
        .stdin(Stdio::null())
        .output()
        .await?;
    ensure!(
        advertisement.status.success(),
        "could not advertise Git branch"
    );
    let mut output = tx.make_writer();
    output.write_all(&advertisement.stdout).await?;
    output.flush().await?;
    let mut child = pack_command()
        .arg("-c")
        .arg(format!(
            "receive.maxInputSize={}",
            app.max_git_request_bytes
        ))
        .args(["receive-pack", "--stateless-rpc"])
        .arg(path)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let stdin = child.stdin.take().context("missing Git stdin")?;
    let stdout = child.stdout.take().context("missing Git stdout")?;
    let read = write_pack_input(rx, stdin, app.max_git_request_bytes);
    let done = async {
        let mut status = Vec::new();
        stdout.take(1048577).read_to_end(&mut status).await?;
        ensure!(status.len() <= 1048576, "oversized Git response");
        ensure!(child.wait().await?.success(), "Git receive failed");
        Ok::<_, anyhow::Error>(status)
    };
    tokio::pin!(done);
    tokio::select! { result=read=>{result?;done.await},result=&mut done=>result }
}

async fn pipe_git(
    mut child: Child,
    rx: &mut russh::ChannelReadHalf,
    tx: &russh::ChannelWriteHalf<Msg>,
) -> Result<u32> {
    let stdin = child.stdin.take().context("missing Git stdin")?;
    let mut stdout = child.stdout.take().context("missing Git stdout")?;
    let mut stderr = child.stderr.take().context("missing Git stderr")?;
    let read = write_pack_input(rx, stdin, 128 * 1024 * 1024);
    let write = async {
        let mut output = tx.make_writer();
        let mut errors = tx.make_writer_ext(Some(1));
        let (_, _, status) = tokio::try_join!(
            tokio::io::copy(&mut stdout, &mut output),
            tokio::io::copy(&mut stderr, &mut errors),
            child.wait()
        )?;
        Ok(status.code().unwrap_or(1) as u32)
    };
    tokio::pin!(write);
    tokio::select! { result=read=>{ result?;write.await }, result=&mut write=>result }
}

#[tokio::test]
async fn openssh_method_probe_skips_only_the_initial_delay() -> Result<()> {
    let storage = tempfile::tempdir()?;
    let endpoint = bind(storage.path(), Some("127.0.0.1:0".parse()?), None)
        .await?
        .unwrap();
    assert_eq!(
        endpoint.config.auth_rejection_time_initial,
        Some(Duration::ZERO)
    );
    assert_eq!(
        endpoint.config.auth_rejection_time,
        server::Config::default().auth_rejection_time
    );
    Ok(())
}
