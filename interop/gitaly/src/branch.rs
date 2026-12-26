use crate::{Body, Route, commit, frame, full, grpc_response, tag, wire};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use http_body_util::{BodyExt, Limited};
use hyper::{HeaderMap, Request, Response, body::Bytes, header};
use hyper_util::client::legacy::{Client, connect::Connect};
use prost::Message;
use ring::hmac;
use serde_json::json;
use std::{fmt::Write, process::Stdio, sync::Arc, time::Duration};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

#[cfg(test)]
mod fixture;
pub(crate) mod merge;
pub(crate) mod squash;
#[cfg(test)]
mod tag_tests;

pub const CREATE: &str = "/gitaly.OperationService/UserCreateBranch";
pub const FAST_FORWARD: &str = "/gitaly.OperationService/UserFFBranch";
pub const DELETE: &str = "/gitaly.OperationService/UserDeleteBranch";
pub const CREATE_TAG: &str = "/gitaly.OperationService/UserCreateTag";
pub const DELETE_TAG: &str = "/gitaly.OperationService/UserDeleteTag";

const CREATE_TAG_ERROR: &str = "type.googleapis.com/gitaly.UserCreateTagError";
const DELETE_BRANCH_ERROR: &str = "type.googleapis.com/gitaly.UserDeleteBranchError";

fn eligible(
    route: &Route,
    headers: &HeaderMap,
    repository: &wire::Repository,
    user: &User,
) -> bool {
    route.native_branch_project_id.is_some_and(|project| {
        route.matches_repo(Some(repository))
            && repository.gl_repository == format!("project-{project}")
            && !repository.gl_project_path.is_empty()
            && user
                .id
                .strip_prefix("user-")
                .is_some_and(|id| id.parse::<u64>().is_ok_and(|id| id != 0))
            && !user.username.is_empty()
            && !headers
                .keys()
                .any(|name| name.as_str().starts_with("gitaly-transaction"))
    })
}

#[derive(Message)]
struct CreateBranch {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(bytes, tag = "2")]
    branch_name: Vec<u8>,
    #[prost(message, optional, tag = "3")]
    user: Option<User>,
    #[prost(bytes, tag = "4")]
    start_point: Vec<u8>,
}

#[derive(Message)]
struct CreateTag {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(bytes, tag = "2")]
    name: Vec<u8>,
    #[prost(message, optional, tag = "3")]
    user: Option<User>,
    #[prost(bytes, tag = "4")]
    revision: Vec<u8>,
    #[prost(bytes, tag = "5")]
    message: Vec<u8>,
    #[prost(message, optional, tag = "7")]
    timestamp: Option<wire::Timestamp>,
}

#[derive(Message)]
struct TagCreated {
    #[prost(message, optional, tag = "1")]
    tag: Option<CreatedTag>,
}

#[derive(Message)]
struct CreatedTag {
    #[prost(bytes, tag = "1")]
    name: Vec<u8>,
    #[prost(string, tag = "2")]
    id: String,
    #[prost(message, optional, tag = "3")]
    target_commit: Option<wire::Commit>,
    #[prost(bytes, tag = "4")]
    message: Vec<u8>,
    #[prost(int64, tag = "5")]
    message_size: i64,
}

#[derive(Message)]
struct FastForward {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(message, optional, tag = "2")]
    user: Option<User>,
    #[prost(string, tag = "3")]
    commit_id: String,
    #[prost(bytes, tag = "4")]
    name: Vec<u8>,
    #[prost(string, tag = "5")]
    expected_old_oid: String,
}

#[derive(Message)]
struct FastForwarded {
    #[prost(message, optional, tag = "1")]
    branch_update: Option<BranchUpdate>,
}

#[derive(Message)]
struct BranchUpdate {
    #[prost(string, tag = "1")]
    commit_id: String,
}

#[derive(Message)]
struct MergeConflict {
    #[prost(bytes, repeated, tag = "1")]
    conflicting_files: Vec<Vec<u8>>,
    #[prost(string, repeated, tag = "2")]
    conflicting_commit_ids: Vec<String>,
}

#[derive(Message)]
struct Deleted {}

#[derive(Message)]
struct TagDeleted {
    #[prost(string, tag = "1")]
    pre_receive_error: String,
}

#[derive(Message)]
struct User {
    #[prost(string, tag = "1")]
    id: String,
    #[prost(bytes, tag = "2")]
    name: Vec<u8>,
    #[prost(bytes, tag = "3")]
    email: Vec<u8>,
    #[prost(string, tag = "4")]
    username: String,
    #[prost(string, tag = "5")]
    timezone: String,
}

#[derive(Message)]
struct Created {
    #[prost(message, optional, tag = "1")]
    branch: Option<Branch>,
}

#[derive(Message)]
struct Branch {
    #[prost(bytes, tag = "1")]
    name: Vec<u8>,
    #[prost(message, optional, tag = "2")]
    target_commit: Option<wire::Commit>,
}

// HookService messages at 06829471. Streaming hooks take the repository and
// environment in the first message and read stdin from subsequent messages.
#[derive(Message)]
struct ReceiveHook {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(string, repeated, tag = "2")]
    environment_variables: Vec<String>,
    #[prost(bytes, tag = "3")]
    post_receive_input: Vec<u8>,
    #[prost(bytes, tag = "4")]
    pre_receive_input: Vec<u8>,
}

#[derive(Message)]
struct UpdateHook {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(string, repeated, tag = "2")]
    environment_variables: Vec<String>,
    #[prost(bytes, tag = "3")]
    reference: Vec<u8>,
    #[prost(string, tag = "4")]
    old_value: String,
    #[prost(string, tag = "5")]
    new_value: String,
}

#[derive(Message)]
struct ReferenceHook {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(string, repeated, tag = "2")]
    environment_variables: Vec<String>,
    #[prost(bytes, tag = "3")]
    input: Vec<u8>,
    #[prost(int32, tag = "4")]
    state: i32,
}

#[repr(i32)]
enum ReferenceState {
    Prepared = 0,
    Committed = 1,
    Aborted = 2,
    Preparing = 3,
}

#[derive(Message)]
struct HookResponse {
    #[prost(bytes, tag = "1")]
    stdout: Vec<u8>,
    #[prost(bytes, tag = "2")]
    stderr: Vec<u8>,
    #[prost(message, optional, tag = "3")]
    exit_status: Option<ExitStatus>,
}

#[derive(Message)]
struct ExitStatus {
    #[prost(int32, tag = "1")]
    value: i32,
}

#[derive(Message)]
struct CustomHookError {
    #[prost(bytes, tag = "1")]
    stdout: Vec<u8>,
    #[prost(bytes, tag = "2")]
    stderr: Vec<u8>,
    #[prost(int32, tag = "3")]
    hook_type: i32,
}

#[derive(Message)]
struct CreateBranchError {
    #[prost(message, optional, tag = "1")]
    custom_hook: Option<CustomHookError>,
}

#[derive(Message)]
struct ReferenceOperationError {
    #[prost(message, optional, tag = "1")]
    access_check: Option<AccessCheckError>,
    #[prost(message, optional, tag = "2")]
    reference_update: Option<ReferenceUpdateError>,
    #[prost(message, optional, tag = "3")]
    custom_hook: Option<CustomHookError>,
    #[prost(message, optional, tag = "4")]
    reference_exists: Option<ReferenceExistsError>,
}

#[derive(Message)]
struct ReferenceExistsError {
    #[prost(bytes, tag = "1")]
    reference_name: Vec<u8>,
    #[prost(string, tag = "2")]
    oid: String,
}

#[derive(Message)]
struct AccessCheckError {
    #[prost(string, tag = "1")]
    error_message: String,
    #[prost(string, tag = "2")]
    protocol: String,
    #[prost(string, tag = "3")]
    user_id: String,
    #[prost(bytes, tag = "4")]
    changes: Vec<u8>,
}

#[derive(Message)]
struct ReferenceUpdateError {
    #[prost(bytes, tag = "1")]
    reference_name: Vec<u8>,
    #[prost(string, tag = "2")]
    old_oid: String,
    #[prost(string, tag = "3")]
    new_oid: String,
}

#[derive(Message)]
struct StatusDetail {
    #[prost(string, tag = "1")]
    type_url: String,
    #[prost(bytes, tag = "2")]
    value: Vec<u8>,
}

#[derive(Message)]
struct Status {
    #[prost(int32, tag = "1")]
    code: i32,
    #[prost(string, tag = "2")]
    message: String,
    #[prost(message, repeated, tag = "3")]
    details: Vec<StatusDetail>,
}

struct HookResult {
    code: i32,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    service_error: bool,
}

struct ReferenceWrite {
    repository: wire::Repository,
    user: User,
    name: Vec<u8>,
    reference: String,
    method: &'static str,
    revision: String,
    tag_target: Option<TagTarget>,
    client_context: String,
    headers: HeaderMap,
    expected_old_oid: Option<String>,
}

struct TagTarget {
    object: String,
    commit: wire::Commit,
    annotation: Option<tag::Annotation>,
}

struct Hooks<'a, C> {
    client: &'a Client<C, Body>,
    key: &'a hmac::Key,
    repository: wire::Repository,
    environment: String,
    headers: HeaderMap,
    change: Vec<u8>,
}

impl<C: Connect + Clone + Send + Sync + 'static> Hooks<'_, C> {
    async fn run(
        &self,
        method: &'static str,
        data: impl IntoIterator<Item = Bytes>,
    ) -> Result<HookResult> {
        tokio::time::timeout(Duration::from_secs(15), async {
            let body: Vec<u8> = data.into_iter().flatten().collect();
            let mut request =
                Request::post(format!("http://gitaly.local/gitaly.HookService/{method}"))
                    .header(header::CONTENT_TYPE, "application/grpc")
                    .header(header::TE, "trailers")
                    .header(header::AUTHORIZATION, signed_token(self.key)?)
                    .body(full(body.into()))?;
            request.headers_mut().extend(self.headers.clone());
            let response = self
                .client
                .request(request)
                .await
                .context("connect to original HookService")?;
            ensure!(response.status().is_success(), "HookService HTTP error");
            let (parts, body) = response.into_parts();
            let data = Limited::new(body, 256 * 1024)
                .collect()
                .await
                .map_err(anyhow::Error::from_boxed)
                .context("read bounded hook output")?;
            let status = data
                .trailers()
                .and_then(|h| h.get("grpc-status"))
                .or_else(|| parts.headers.get("grpc-status"));
            ensure!(
                status.is_some_and(|status| status == "0"),
                "HookService returned gRPC status {status:?}"
            );
            decode_hook_reply(&data.to_bytes())
        })
        .await
        .context("HookService deadline exceeded")?
    }

    async fn receive(
        &self,
        before_write: bool,
        quarantine: Option<(&wire::Repository, &str)>,
    ) -> Result<HookResult> {
        let (repository, environment) = quarantine.unwrap_or((&self.repository, &self.environment));
        let first = ReceiveHook {
            repository: Some(repository.clone()),
            environment_variables: vec![environment.to_owned()],
            ..Default::default()
        };
        let data = if before_write {
            ReceiveHook {
                pre_receive_input: self.change.clone(),
                ..Default::default()
            }
        } else {
            ReceiveHook {
                post_receive_input: self.change.clone(),
                ..Default::default()
            }
        };
        let method = if before_write {
            "PreReceiveHook"
        } else {
            "PostReceiveHook"
        };
        self.run(method, [hook_frame(first)?, hook_frame(data)?])
            .await
    }

    async fn update(&self, reference: &str, old: &str, new: &str) -> Result<HookResult> {
        self.run(
            "UpdateHook",
            [hook_frame(UpdateHook {
                repository: Some(self.repository.clone()),
                environment_variables: vec![self.environment.clone()],
                reference: reference.as_bytes().to_vec(),
                old_value: old.to_owned(),
                new_value: new.to_owned(),
            })?],
        )
        .await
    }

    async fn reference(&self, state: ReferenceState) -> Result<()> {
        let first = ReferenceHook {
            repository: Some(self.repository.clone()),
            environment_variables: vec![self.environment.clone()],
            state: state as i32,
            ..Default::default()
        };
        let data = ReferenceHook {
            input: self.change.clone(),
            ..Default::default()
        };
        let reply = self
            .run(
                "ReferenceTransactionHook",
                [hook_frame(first)?, hook_frame(data)?],
            )
            .await?;
        ensure!(
            reply.code == 0,
            "reference transaction hook denied branch creation"
        );
        Ok(())
    }
}

fn hook_frame(message: impl Message) -> Result<Bytes> {
    frame(message).context("could not encode hook request")
}

fn signed_token(key: &hmac::Key) -> Result<String> {
    let issued = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_secs()
        .to_string();
    let checksum = hmac::sign(key, issued.as_bytes());
    let mut token = String::from("Bearer v2.");
    for byte in checksum.as_ref() {
        write!(token, "{byte:02x}")?;
    }
    write!(token, ".{issued}")?;
    Ok(token)
}

fn decode_hook_reply(mut bytes: &[u8]) -> Result<HookResult> {
    let mut code = None;
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    let mut service_error = false;
    while !bytes.is_empty() {
        let header = bytes.get(..5).context("incomplete hook message")?;
        let size = u32::from_be_bytes(header[1..5].try_into().expect("four-byte frame length"))
            as usize
            + 5;
        let data = bytes
            .get(..size)
            .and_then(crate::payload)
            .context("invalid hook frame")?;
        let message = HookResponse::decode(data)?;
        if let Some(status) = message.exit_status {
            ensure!(
                code.is_none_or(|previous| previous == status.value),
                "inconsistent hook status"
            );
            code = Some(status.value);
            service_error |= status.value != 0 && !message.stderr.is_empty();
        }
        stdout.extend(message.stdout);
        stderr.extend(message.stderr);
        bytes = &bytes[size..];
    }
    Ok(HookResult {
        code: code.context("missing hook exit status")?,
        stdout,
        stderr,
        service_error,
    })
}

fn denied(
    mut hook: HookResult,
    hook_type: i32,
    method: &'static str,
    user_id: &str,
    changes: &[u8],
) -> Response<Body> {
    let reference_error = match method {
        DELETE => Some(DELETE_BRANCH_ERROR),
        CREATE_TAG => Some(CREATE_TAG_ERROR),
        merge::RPC => Some(merge::ERROR),
        _ => None,
    };
    if hook.service_error {
        // The original HookService sends a Rails rejection in the same frame
        // as its exit status. Stderr from a custom hook arrives separately.
        let stderr = String::from_utf8_lossy(&hook.stderr);
        if let Some(type_url) = reference_error
            && let Some(message) = stderr.trim().strip_prefix("GitLab: ")
        {
            return detailed_error(
                "7",
                7,
                "Reference update denied by access checks",
                type_url,
                ReferenceOperationError {
                    access_check: Some(AccessCheckError {
                        error_message: message.chars().take(4096).collect(),
                        protocol: "web".to_owned(),
                        user_id: user_id.to_owned(),
                        changes: changes.to_vec(),
                    }),
                    ..Default::default()
                },
            );
        }
        let mut response = grpc_response(Bytes::new(), "13", true);
        let mut message = if method == FAST_FORWARD {
            String::from("updating ref with hooks: ")
        } else {
            String::new()
        };
        message.push_str("running pre-receive hooks: ");
        for byte in hook.stderr.into_iter().take(4096) {
            if (32..=126).contains(&byte) && byte != b'%' {
                message.push(char::from(byte));
            } else {
                write!(message, "%{byte:02X}").expect("writing to a String");
            }
        }
        if let Ok(value) = message.parse() {
            response.headers_mut().insert("grpc-message", value);
        }
        return response;
    }
    hook.stdout.truncate(4096);
    hook.stderr.truncate(4096);
    if method == DELETE_TAG {
        // This older RPC returns a custom hook rejection in the response body.
        let stderr = String::from_utf8_lossy(&hook.stderr);
        let stdout = String::from_utf8_lossy(&hook.stdout);
        let pre_receive_error = if !stderr.trim().is_empty() {
            stderr.into_owned()
        } else if !stdout.trim().is_empty() {
            stdout.into_owned()
        } else {
            format!("exit status {}", hook.code)
        };
        return match frame(TagDeleted { pre_receive_error }) {
            Some(body) => grpc_response(body, "0", true),
            None => failure("13", "Could not encode tag removal response"),
        };
    }
    let message = if method == CREATE_TAG {
        "Tag creation denied by GitLab hooks"
    } else {
        "Branch update denied by GitLab hooks"
    };
    let custom = CustomHookError {
        stdout: hook.stdout,
        stderr: hook.stderr,
        hook_type,
    };
    if let Some(type_url) = reference_error {
        return detailed_error(
            "7",
            7,
            message,
            type_url,
            ReferenceOperationError {
                custom_hook: Some(custom),
                ..Default::default()
            },
        );
    }
    detailed_error(
        "7",
        7,
        message,
        if method == FAST_FORWARD {
            "type.googleapis.com/gitaly.UserFFBranchError"
        } else {
            "type.googleapis.com/gitaly.UserCreateBranchError"
        },
        CreateBranchError {
            custom_hook: Some(custom),
        },
    )
}

fn detailed_error(
    code: &'static str,
    number: i32,
    message: &'static str,
    type_url: &str,
    detail: impl Message,
) -> Response<Body> {
    let mut response = failure(code, message);
    let status = Status {
        code: number,
        message: message.to_owned(),
        details: vec![StatusDetail {
            type_url: type_url.to_owned(),
            value: detail.encode_to_vec(),
        }],
    };
    if let Ok(value) = STANDARD.encode(status.encode_to_vec()).parse() {
        response
            .headers_mut()
            .insert("grpc-status-details-bin", value);
    }
    response
}

fn failure(code: &'static str, message: &'static str) -> Response<Body> {
    let mut response = grpc_response(Bytes::new(), code, true);
    response
        .headers_mut()
        .insert("grpc-message", header::HeaderValue::from_static(message));
    response
}

pub async fn write<C: Connect + Clone + Send + Sync + 'static>(
    route: &Arc<Route>,
    upstream: &Client<C, Body>,
    headers: &HeaderMap,
    method: &str,
    input: &[u8],
) -> Option<Response<Body>> {
    route.native_branch_project_id?;
    let method = match method {
        CREATE => CREATE,
        FAST_FORWARD => FAST_FORWARD,
        DELETE => DELETE,
        CREATE_TAG => CREATE_TAG,
        DELETE_TAG => DELETE_TAG,
        _ => return None,
    };
    let mut annotation = None;
    let (repository, user, name, revision, expected_old_oid) = if method == FAST_FORWARD {
        let request = FastForward::decode(input).ok()?;
        let old = request.expected_old_oid.as_bytes();
        let new = request.commit_id.as_bytes();
        if !commit::object_id(old)
            || !commit::object_id(new)
            || old.len() != new.len()
            || old.iter().all(|&byte| byte == b'0')
        {
            return None;
        }
        (
            request.repository?,
            request.user?,
            request.name,
            request.commit_id.into_bytes(),
            Some(request.expected_old_oid),
        )
    } else if method == CREATE_TAG {
        let request = CreateTag::decode(input).ok()?;
        let user = request.user?;
        if user.name.is_empty()
            || user.email.is_empty()
            || request.message.len() > 64 * 1024
            || request.message.contains(&0)
        {
            return None;
        }
        // The upstream Go regexp considers these ASCII characters whitespace.
        if request
            .message
            .iter()
            .any(|byte| !matches!(byte, b' ' | b'\t' | b'\n' | 0x0c | b'\r'))
        {
            annotation = Some(tag::Annotation::new(
                &user.name,
                &user.email,
                &user.timezone,
                request.timestamp,
                request.message,
            )?);
        } else if !request.message.is_empty()
            || !request.timestamp.is_some_and(|time| {
                time.nanos == 0 && (0..=253_402_300_799).contains(&time.seconds)
            })
        {
            return None;
        }
        (
            request.repository?,
            user,
            request.name,
            request.revision,
            None,
        )
    } else {
        // These requests share the repo, ref name and user wire fields. Delete's
        // field 4 is an expected full SHA with the same length-delimited encoding.
        let request = CreateBranch::decode(input).ok()?;
        if method == DELETE && !commit::object_id(&request.start_point) {
            return None;
        }
        if method == DELETE_TAG
            && !request.start_point.is_empty()
            && !commit::object_id(&request.start_point)
        {
            return None;
        }
        (
            request.repository?,
            request.user?,
            request.branch_name,
            request.start_point,
            None,
        )
    };
    if !eligible(route, headers, &repository, &user) {
        return None;
    }
    let name_text = commit::supported_revision(&name)?;
    let revision = if method == DELETE_TAG && revision.is_empty() {
        String::new()
    } else {
        commit::supported_revision(&revision)?.to_owned()
    };
    let namespace = if matches!(method, CREATE_TAG | DELETE_TAG) {
        "tags"
    } else {
        "heads"
    };
    let reference = format!("refs/{namespace}/{name_text}");
    let checked_ref = commit::git_command(&route.git, &route.repository)
        .args(["check-ref-format", &reference])
        .status()
        .await
        .ok()?;
    if !checked_ref.success() {
        return None;
    }
    let tag_target = if method == CREATE_TAG {
        let _permit = route.processes.try_acquire().ok()?;
        // Resolve the exact target once, before peeling. An annotated tag may point to another tag.
        let expression = format!("{revision}^{{object}}");
        let object = read_oid(
            route,
            &["rev-parse", "--verify", "--end-of-options", &expression],
        )
        .await
        .ok()??;
        let commit = commit::read(&route.git, &route.repository, &object)
            .await
            .ok()??;
        Some(TagTarget {
            object,
            commit,
            annotation,
        })
    } else {
        None
    };
    let (client_context, hook_headers) = hook_context(headers)?;
    let route = route.clone();
    let upstream = upstream.clone();
    let write = ReferenceWrite {
        repository,
        user,
        name,
        reference,
        method,
        revision,
        tag_target,
        client_context,
        headers: hook_headers,
        expected_old_oid,
    };
    // A disconnect cannot interrupt the post-receive callback after Git publishes the ref.
    let job = tokio::spawn(async move { execute(&route, &upstream, write).await });
    Some(match job.await {
        Ok(Ok(response)) => response,
        Ok(Err(error)) => {
            eprintln!("Native ref update failed: {error:#}");
            failure("13", "Native ref update could not complete")
        }
        Err(_) => failure("13", "Native ref update task failed"),
    })
}

fn hook_context(headers: &HeaderMap) -> Option<(String, HeaderMap)> {
    let client_context = headers
        .get("gitaly-client-context-bin")
        .and_then(|value| value.to_str().ok())
        .unwrap_or_default();
    let client_context = STANDARD.encode(STANDARD.decode(pad_base64(client_context)).ok()?);
    let hook_headers = headers
        .iter()
        .filter(|(name, _)| {
            name.as_str().starts_with("gitaly-feature-")
                || name.as_str() == "x-gitlab-correlation-id"
        })
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    Some((client_context, hook_headers))
}

fn pad_base64(value: &str) -> String {
    let mut padded = value.to_owned();
    padded.extend(std::iter::repeat_n('=', (4 - value.len() % 4) % 4));
    padded
}

fn hook_environment(
    repository: &wire::Repository,
    object_format: &str,
    user: &User,
    client_context: &str,
) -> String {
    let repository_json = json!({
        "storageName": repository.storage_name,
        "relativePath": repository.relative_path,
        "gitObjectDirectory": repository.object_directory,
        "gitAlternateObjectDirectories": repository.alternate_object_directories,
        "glRepository": repository.gl_repository,
        "glProjectPath": repository.gl_project_path,
    });
    let environment = json!({
        "repository": repository_json.to_string(),
        "object_format": object_format,
        "requested_hooks": 15,
        "user_details": {"userid": user.id, "username": user.username, "protocol": "web"},
        "gitaly_client_context": client_context,
    });
    format!(
        "GITALY_HOOKS_PAYLOAD={}",
        STANDARD.encode(environment.to_string())
    )
}

async fn execute<C: Connect + Clone + Send + Sync + 'static>(
    route: &Route,
    upstream: &Client<C, Body>,
    write: ReferenceWrite,
) -> Result<Response<Body>> {
    let ReferenceWrite {
        repository,
        user,
        name,
        reference,
        method,
        revision,
        tag_target,
        client_context,
        headers,
        expected_old_oid,
    } = write;
    let _permit = route
        .processes
        .try_acquire()
        .context("native Git workers are busy")?;
    let mut annotation = None;
    let mut prepared_tag = None;
    let (target_oid, target) = if method == DELETE_TAG {
        let oid = if revision.is_empty() {
            let Some(oid) = existing_ref(route, &reference).await? else {
                return Ok(failure("9", "Tag not found"));
            };
            oid
        } else {
            let expression = format!("{}^{{object}}", revision.to_ascii_lowercase());
            let Some(oid) = read_oid(
                route,
                &["rev-parse", "--verify", "--end-of-options", &expression],
            )
            .await?
            else {
                return Ok(failure("3", "Cannot resolve expected old object ID"));
            };
            if !oid.eq_ignore_ascii_case(&revision) {
                return Ok(failure("3", "Expected a full object ID"));
            }
            oid
        };
        (oid, None)
    } else if let Some(target) = tag_target {
        if let Some(oid) = existing_ref(route, &reference).await? {
            return Ok(tag_exists(&reference, oid));
        }
        annotation = target.annotation;
        if let Some(annotation) = &annotation {
            let kind = if target.object == target.commit.id {
                "commit"
            } else {
                "tag"
            };
            prepared_tag =
                Some(tag::Prepared::write(route, &name, &target.object, kind, annotation).await?);
        }
        let oid = prepared_tag
            .as_ref()
            .map_or(&target.commit.id, |tag| &tag.id)
            .clone();
        (oid, Some(target.commit))
    } else {
        let commit = commit::read(&route.git, &route.repository, &revision).await?;
        let Some(commit) = commit else {
            return Ok(failure("9", "Start point does not resolve to a commit"));
        };
        (commit.id.clone(), Some(commit))
    };
    let object_format = if target_oid.len() == 40 {
        "sha1"
    } else {
        "sha256"
    };
    let fast_forward = method == FAST_FORWARD;
    let delete = matches!(method, DELETE | DELETE_TAG);
    if (fast_forward || method == DELETE) && !target_oid.eq_ignore_ascii_case(&revision) {
        return Ok(failure("3", "Expected a commit ID"));
    }
    let old = if delete {
        target_oid.clone()
    } else if let Some(previous) = expected_old_oid {
        let status = tokio::time::timeout(
            Duration::from_secs(5),
            commit::git_command(&route.git, &route.repository)
                .args(["merge-base", "--is-ancestor", &previous, &target_oid])
                .status(),
        )
        .await
        .context("ancestry check timed out")??;
        match status.code() {
            Some(0) => previous,
            Some(1) => return Ok(failure("9", "not fast forward")),
            _ => return Ok(failure("3", "Cannot resolve expected old object ID")),
        }
    } else {
        "0".repeat(target_oid.len())
    };
    let target_id = if delete {
        "0".repeat(target_oid.len())
    } else {
        target_oid
    };
    let hooks = Hooks {
        client: upstream,
        key: route
            .key
            .as_ref()
            .context("signed ref operations require a key")?,
        environment: hook_environment(&repository, object_format, &user, &client_context),
        repository,
        headers,
        change: format!("{old} {target_id} {reference}\n").into_bytes(),
    };
    let response = if delete {
        hook_frame(Deleted {})?
    } else if fast_forward {
        hook_frame(FastForwarded {
            branch_update: Some(BranchUpdate {
                commit_id: target_id.clone(),
            }),
        })?
    } else if method == CREATE_TAG {
        let message = annotation
            .map(|annotation| annotation.message)
            .unwrap_or_default();
        hook_frame(TagCreated {
            tag: Some(CreatedTag {
                name,
                id: target_id.clone(),
                target_commit: target,
                message_size: message.len() as i64,
                message,
            }),
        })?
    } else {
        hook_frame(Created {
            branch: Some(Branch {
                name,
                target_commit: target,
            }),
        })?
    };
    let quarantine = prepared_tag.as_ref().map(|tag| {
        let repo = tag.repository(&hooks.repository);
        let environment = hook_environment(&repo, object_format, &user, &client_context);
        (repo, environment)
    });
    let pre = hooks
        .receive(
            true,
            quarantine.as_ref().map(|(repo, env)| (repo, env.as_str())),
        )
        .await
        .context("pre-receive hook")?;
    if pre.code != 0 {
        return Ok(denied(pre, 1, method, &user.id, &hooks.change));
    }
    if let Some(tag) = prepared_tag {
        tag.promote(route)
            .await
            .context("publish approved tag object")?;
    }
    let update = hooks
        .update(&reference, &old, &target_id)
        .await
        .context("update hook")?;
    if update.code != 0 {
        return Ok(denied(update, 2, method, &user.id, &hooks.change));
    }
    let command = if delete {
        format!("delete {reference} {old}")
    } else if fast_forward {
        format!("update {reference} {target_id} {old}")
    } else {
        format!("create {reference} {target_id}")
    };
    if !update_reference(route, &hooks, &command).await? {
        if method == DELETE_TAG {
            return Ok(failure("9", "Tag reference changed before deletion"));
        }
        if method == CREATE_TAG
            && let Some(oid) = existing_ref(route, &reference).await?
        {
            return Ok(tag_exists(&reference, oid));
        }
        if fast_forward || delete || method == CREATE_TAG {
            return Ok(detailed_error(
                "9",
                9,
                "Reference changed before update",
                match method {
                    DELETE => DELETE_BRANCH_ERROR,
                    CREATE_TAG => CREATE_TAG_ERROR,
                    _ => "type.googleapis.com/gitaly.UserFFBranchError",
                },
                ReferenceOperationError {
                    reference_update: Some(ReferenceUpdateError {
                        reference_name: reference.as_bytes().to_vec(),
                        old_oid: old,
                        new_oid: target_id,
                    }),
                    ..Default::default()
                },
            ));
        }
        return Ok(failure(
            "9",
            "Reference already exists or conflicts with another reference",
        ));
    }
    hooks
        .reference(ReferenceState::Committed)
        .await
        .context("committed reference hook")?;
    let post = hooks
        .receive(false, None)
        .await
        .context("post-receive hook")?;
    if post.service_error {
        return Ok(failure(
            "13",
            "Reference updated, but the post-receive hook failed",
        ));
    }
    if post.code != 0 {
        eprintln!("Original post-receive hook returned a failure after publishing a ref");
    }
    if route.report_native {
        let name = method
            .rsplit('/')
            .next()
            .expect("ref operation method name");
        eprintln!("Resolved {name} in Rust");
    }
    Ok(grpc_response(response, "0", true))
}

async fn existing_ref(route: &Route, reference: &str) -> Result<Option<String>> {
    read_oid(route, &["show-ref", "--verify", "--hash", reference]).await
}

async fn read_oid(route: &Route, args: &[&str]) -> Result<Option<String>> {
    let result = tokio::time::timeout(
        Duration::from_secs(3),
        commit::git_command(&route.git, &route.repository)
            .args(args)
            .output(),
    )
    .await
    .context("ref lookup timed out")??;
    if !result.status.success() {
        return Ok(None);
    }
    let oid = std::str::from_utf8(&result.stdout)?.trim();
    ensure!(commit::object_id(oid.as_bytes()), "invalid ref object ID");
    Ok(Some(oid.to_owned()))
}

fn tag_exists(reference: &str, oid: String) -> Response<Body> {
    detailed_error(
        "6",
        6,
        "tag reference exists already",
        CREATE_TAG_ERROR,
        ReferenceOperationError {
            reference_exists: Some(ReferenceExistsError {
                reference_name: reference.as_bytes().to_vec(),
                oid,
            }),
            ..Default::default()
        },
    )
}

async fn update_reference<C: Connect + Clone + Send + Sync + 'static>(
    route: &Route,
    hooks: &Hooks<'_, C>,
    command: &str,
) -> Result<bool> {
    let mut child = commit::git_command(&route.git, &route.repository)
        // The same original Gitaly hooks run explicitly around Git's ref transaction.
        .args([
            "-c",
            "core.hooksPath=/dev/null",
            "update-ref",
            "--stdin",
            "--no-deref",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut input = child
        .stdin
        .take()
        .context("missing ref transaction input")?;
    let mut output = BufReader::new(
        child
            .stdout
            .take()
            .context("missing ref transaction output")?,
    );
    let mut reply = String::new();
    let prepared = tokio::time::timeout(Duration::from_secs(20), async {
        input
            .write_all(format!("start\n{command}\n").as_bytes())
            .await?;
        output.read_line(&mut reply).await?;
        ensure!(
            reply == "start: ok\n",
            "Git did not start the reference transaction"
        );
        hooks.reference(ReferenceState::Preparing).await?;
        input.write_all(b"prepare\n").await?;
        reply.clear();
        output.read_line(&mut reply).await?;
        Ok::<_, anyhow::Error>(reply == "prepare: ok\n")
    })
    .await
    .context("preparing reference transaction timed out")??;
    if !prepared {
        ensure!(
            !child.wait().await?.success(),
            "unexpected successful prepare response"
        );
        hooks.reference(ReferenceState::Aborted).await?;
        return Ok(false);
    }
    if let Err(error) = hooks.reference(ReferenceState::Prepared).await {
        child.kill().await?;
        hooks.reference(ReferenceState::Aborted).await?;
        return Err(error);
    }
    input.write_all(b"commit\n").await?;
    drop(input);
    tokio::time::timeout(Duration::from_secs(5), async {
        reply.clear();
        output.read_line(&mut reply).await?;
        ensure!(
            reply == "commit: ok\n" && child.wait().await?.success(),
            "Git did not commit the reference update"
        );
        Ok::<_, anyhow::Error>(())
    })
    .await
    .context("committing reference transaction timed out")??;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fails_closed_without_an_exit_status() {
        let bytes = frame(HookResponse {
            stderr: b"GitLab: denied".to_vec(),
            ..Default::default()
        })
        .unwrap();
        assert!(decode_hook_reply(&bytes).is_err());
    }

    #[test]
    fn distinguishes_server_failures_from_custom_hook_output() {
        let code = ExitStatus { value: 1 };
        let service = frame(HookResponse {
            stderr: b"GitLab: refused".to_vec(),
            exit_status: Some(code),
            ..Default::default()
        })
        .unwrap();
        assert!(decode_hook_reply(&service).unwrap().service_error);

        let output = frame(HookResponse {
            stderr: b"GitLab: custom hook".to_vec(),
            ..Default::default()
        })
        .unwrap();
        let exit = frame(HookResponse {
            exit_status: Some(ExitStatus { value: 1 }),
            ..Default::default()
        })
        .unwrap();
        let reply = decode_hook_reply(&[output, exit].concat()).unwrap();
        assert_eq!(reply.code, 1);
        assert_eq!(reply.stderr, b"GitLab: custom hook");
        assert!(!reply.service_error);
    }

    #[tokio::test]
    async fn tag_deletion_returns_custom_hook_output_in_the_response_body() {
        let reject = |service_error| HookResult {
            code: 1,
            stdout: b"informational stdout".to_vec(),
            stderr: b"GL-HOOK-ERR: retain the tag\n".to_vec(),
            service_error,
        };
        let response = denied(reject(false), 1, DELETE_TAG, "user-1", b"");
        let body = response.into_body().collect().await.unwrap();
        assert_eq!(body.trailers().unwrap()["grpc-status"], "0");
        let outcome = TagDeleted::decode(crate::payload(&body.to_bytes()).unwrap()).unwrap();
        assert_eq!(outcome.pre_receive_error, "GL-HOOK-ERR: retain the tag\n");

        let response = denied(reject(true), 1, DELETE_TAG, "user-1", b"");
        assert_eq!(response.headers()["grpc-status"], "13");
    }
}
