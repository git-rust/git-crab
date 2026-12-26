//! Exercise the real HTTP/2 proxy using private socket pairs. Only HookService
//! is available upstream, so a supported RPC cannot pass by falling back.
use super::{ExitStatus, HookResponse, Status, User, signed_token};
use crate::{Body, Route, frame, full, grpc_response, payload, serve, wire};
use base64::{Engine, engine::general_purpose::STANDARD};
use http_body_util::BodyExt;
use hyper::{
    HeaderMap, Request, Response, Uri,
    body::{Bytes, Incoming},
    server::conn::http2,
    service::service_fn,
};
use hyper_util::{
    client::legacy::Client,
    rt::{TokioExecutor, TokioIo},
};
use prost::Message;
use ring::{
    hmac,
    rand::{SecureRandom, SystemRandom},
};
use std::{
    convert::Infallible,
    fs,
    io::Write,
    os::unix::fs::DirBuilderExt,
    path::Path,
    process::{Command, Stdio},
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{net::UnixStream, sync::Semaphore, time::timeout};

pub(super) fn repository() -> wire::Repository {
    wire::Repository {
        storage_name: "test".into(),
        relative_path: "fixture.git".into(),
        gl_repository: "project-7".into(),
        gl_project_path: "fixture/project".into(),
        ..Default::default()
    }
}

pub(super) fn user() -> User {
    User {
        id: "user-1".into(),
        name: b"Fixture User".to_vec(),
        email: b"fixture@example.invalid".to_vec(),
        username: "fixture".into(),
        timezone: "UTC".into(),
    }
}

pub(super) fn timestamp() -> wire::Timestamp {
    wire::Timestamp {
        seconds: 1_700_000_000,
        nanos: 0,
    }
}

pub(super) fn git(path: &Path) -> Command {
    let mut command = Command::new("git");
    command
        .env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap())
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .arg("--git-dir")
        .arg(path);
    for role in ["AUTHOR", "COMMITTER"] {
        command
            .env(format!("GIT_{role}_NAME"), "Fixture User")
            .env(format!("GIT_{role}_EMAIL"), "fixture@example.invalid")
            .env(format!("GIT_{role}_DATE"), "@1600000000 +0000");
    }
    command
}

type Hook = Arc<dyn Fn(&Path, &str, &[u8]) -> i32 + Send + Sync>;

pub(super) struct Fixture {
    hook: Hook,
    route: Arc<Route>,
    calls: Arc<Mutex<Vec<String>>>,
    pub main: String,
    pub topic: String,
    pub conflict: String,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.route.repository);
    }
}

impl Fixture {
    pub fn new() -> Self {
        let mut nonce = [0u8; 16];
        SystemRandom::new().fill(&mut nonce).unwrap();
        let directory =
            std::env::temp_dir().join(format!("gitaly-{:032x}", u128::from_be_bytes(nonce)));
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&directory)
            .unwrap();
        let repo = repository();
        let route = Arc::new(Route {
            storage: repo.storage_name,
            relative_path: repo.relative_path,
            repository: directory,
            git: "git".into(),
            key: Some(hmac::Key::new(hmac::HMAC_SHA256, b"test hook fixture")),
            native_branch_project_id: Some(7),
            native_unsigned_merge: true,
            report_native: false,
            processes: Semaphore::new(4),
        });
        let mut fixture = Self {
            route,
            hook: Arc::new(|_, _, _| 0),
            calls: Default::default(),
            main: String::new(),
            topic: String::new(),
            conflict: String::new(),
        };
        fixture.git(&[
            "init",
            "--bare",
            "--initial-branch=main",
            "--object-format=sha1",
        ]);
        let base = fixture.commit("base", "original", None);
        fixture.main = fixture.commit("main", "destination", Some(&base));
        fixture.topic = fixture.commit("topic", "original", Some(&base));
        fixture.conflict = fixture.commit("conflict", "competing", Some(&base));
        fixture
    }

    fn input(&self, args: &[&str], data: &str) -> String {
        let mut process = git(&self.route.repository)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        process
            .stdin
            .take()
            .unwrap()
            .write_all(data.as_bytes())
            .unwrap();
        let output = process.wait_with_output().unwrap();
        assert!(
            output.status.success(),
            "git {args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout)
            .unwrap()
            .trim_end()
            .to_owned()
    }

    pub fn git(&self, args: &[&str]) -> String {
        self.input(args, "")
    }

    fn commit(&self, branch: &str, content: &str, parent: Option<&str>) -> String {
        let blob = self.input(&["hash-object", "-w", "--stdin"], content);
        let mut entries = format!("100644 blob {blob}\tshared.txt\n");
        if branch == "topic" {
            let topic = self.input(&["hash-object", "-w", "--stdin"], "topic");
            entries.push_str(&format!("100644 blob {topic}\ttopic.txt\n"));
        }
        let tree = self.input(&["mktree"], &entries);
        let mut args = vec!["commit-tree", &tree, "-m", branch];
        if let Some(parent) = parent {
            args.extend(["-p", parent]);
        }
        let oid = self.git(&args);
        self.git(&["update-ref", &format!("refs/heads/{branch}"), &oid]);
        oid
    }

    pub fn head(&self) -> String {
        self.git(&["rev-parse", "refs/heads/main"])
    }

    pub fn visible(&self, oid: &str) -> bool {
        git(&self.route.repository)
            .args(["cat-file", "-e", oid])
            .output()
            .unwrap()
            .status
            .success()
    }

    pub fn check_commit(&self, oid: &str, parents: &str) {
        assert_eq!(self.git(&["cat-file", "-t", oid]), "commit");
        assert_eq!(self.git(&["show", "-s", "--format=%P", oid]), parents);
        let main = self.git(&["ls-tree", &self.main]);
        let topic = self.git(&["ls-tree", &self.topic, "--", "topic.txt"]);
        assert_eq!(self.git(&["ls-tree", oid]), format!("{main}\n{topic}"));
    }

    pub fn on_hook(&mut self, hook: impl Fn(&Path, &str, &[u8]) -> i32 + Send + Sync + 'static) {
        self.hook = Arc::new(hook);
    }

    pub fn calls(&self) -> Vec<String> {
        self.calls.lock().unwrap().clone()
    }

    pub async fn unary(&self, path: &str, message: impl Message) -> Response<Incoming> {
        self.call(path, full(frame(message).unwrap())).await
    }

    pub async fn call(&self, rpc: &str, body: Body) -> Response<Incoming> {
        let calls = self.calls.clone();
        let inspect = self.hook.clone();
        let path = self.route.repository.clone();
        let connector = tower::service_fn(move |_: Uri| {
            let calls = calls.clone();
            let inspect = inspect.clone();
            let path = path.clone();
            Box::pin(async move {
                let (client, server) = UnixStream::pair()?;
                let hook = service_fn(move |request: Request<Incoming>| {
                    let calls = calls.clone();
                    let inspect = inspect.clone();
                    let path = path.clone();
                    async move {
                        let method = request
                            .uri()
                            .path()
                            .strip_prefix("/gitaly.HookService/")
                            .expect("operation forwarded upstream")
                            .to_owned();
                        let bytes = request.into_body().collect().await.unwrap().to_bytes();
                        let value = inspect(&path, &method, &bytes);
                        calls.lock().unwrap().push(method);
                        let reply = HookResponse {
                            exit_status: Some(ExitStatus { value }),
                            ..Default::default()
                        };
                        Ok::<_, Infallible>(grpc_response(frame(reply).unwrap(), "0", false))
                    }
                });
                tokio::spawn(async move {
                    let _ = http2::Builder::new(TokioExecutor::new())
                        .serve_connection(TokioIo::new(server), hook)
                        .await;
                });
                Ok::<_, std::io::Error>(TokioIo::new(client))
            })
        });
        let upstream = Client::builder(TokioExecutor::new())
            .http2_only(true)
            .build(connector);
        let (client, server) = UnixStream::pair().unwrap();
        serve(server, self.route.clone(), upstream);
        let (mut sender, connection) =
            hyper::client::conn::http2::handshake(TokioExecutor::new(), TokioIo::new(client))
                .await
                .unwrap();
        tokio::spawn(connection);
        let request = Request::post(format!("http://fixture.local{rpc}"))
            .header(
                "authorization",
                signed_token(self.route.key.as_ref().unwrap()).unwrap(),
            )
            .header("content-type", "application/grpc")
            .header("te", "trailers")
            .body(body)
            .unwrap();
        let response = timeout(Duration::from_secs(15), sender.send_request(request))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(response.headers().get("x-forge-gitaly").unwrap(), "rust");
        response
    }
}

pub(super) struct ResponseData {
    pub headers: HeaderMap,
    pub bytes: Bytes,
}

pub(super) async fn finish(response: Response<Incoming>, status: &str) -> ResponseData {
    let (parts, body) = response.into_parts();
    let data = timeout(Duration::from_secs(15), body.collect())
        .await
        .unwrap()
        .unwrap();
    let mut headers = parts.headers;
    if let Some(trailers) = data.trailers() {
        headers.extend(trailers.clone());
    }
    assert_eq!(headers["grpc-status"], status, "{headers:?}");
    ResponseData {
        headers,
        bytes: data.to_bytes(),
    }
}

impl ResponseData {
    pub fn decode<T: Message + Default>(&self) -> T {
        T::decode(payload(&self.bytes).unwrap()).unwrap()
    }

    pub fn error<T: Message + Default>(&self, kind: &str) -> T {
        assert!(self.bytes.is_empty());
        let details = STANDARD
            .decode(self.headers["grpc-status-details-bin"].as_bytes())
            .unwrap();
        let status = Status::decode(details.as_slice()).unwrap();
        assert_eq!(
            status.code.to_string(),
            self.headers["grpc-status"].to_str().unwrap()
        );
        assert_eq!(status.details.len(), 1);
        assert_eq!(status.details[0].type_url, kind);
        T::decode(status.details[0].value.as_slice()).unwrap()
    }
}
