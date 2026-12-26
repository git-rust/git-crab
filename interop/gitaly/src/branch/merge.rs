use super::{
    BranchUpdate, Hooks, MergeConflict, ReferenceOperationError, ReferenceState,
    ReferenceUpdateError, User, denied, detailed_error, eligible, existing_ref, failure,
    hook_context, hook_environment, update_reference,
};
use crate::{
    Body, BodyError, Route, commit, frame, grpc_response, payload,
    quarantine::{MergeTree, Quarantine},
    tag::Identity,
    wire,
};
use anyhow::{Context, Result};
use http_body_util::BodyExt;
use hyper::{
    HeaderMap, Response,
    body::{Body as HttpBody, Bytes, Frame, Incoming},
    header::{CONTENT_TYPE, HeaderValue},
};
use hyper_util::client::legacy::{Client, connect::Connect};
use prost::Message;
use std::{
    pin::Pin,
    sync::Arc,
    task::{Context as TaskContext, Poll},
    time::Duration,
};
use tokio::sync::mpsc;

pub(crate) const RPC: &str = "/gitaly.OperationService/UserMergeBranch";
pub(super) const ERROR: &str = "type.googleapis.com/gitaly.UserMergeBranchError";
const MAX_MESSAGE: usize = 64 * 1024;
const APPLY_TIMEOUT: Duration = Duration::from_secs(30);
type OutputFrame = std::result::Result<Frame<Bytes>, BodyError>;

#[derive(Message)]
struct Request {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(message, optional, tag = "2")]
    user: Option<User>,
    #[prost(string, tag = "3")]
    source: String,
    #[prost(bytes, tag = "4")]
    branch: Vec<u8>,
    #[prost(bytes, tag = "5")]
    message: Vec<u8>,
    #[prost(bool, tag = "6")]
    apply: bool,
    #[prost(message, optional, tag = "7")]
    timestamp: Option<wire::Timestamp>,
    #[prost(string, tag = "8")]
    expected_old_oid: String,
    #[prost(bool, tag = "9")]
    squash: bool,
}

#[derive(Message)]
struct Reply {
    #[prost(string, tag = "1")]
    commit_id: String,
    #[prost(message, optional, tag = "3")]
    branch_update: Option<BranchUpdate>,
}

#[derive(Message)]
struct MergeError {
    #[prost(message, optional, tag = "4")]
    conflict: Option<MergeConflict>,
}

struct Merge {
    repository: wire::Repository,
    user: User,
    reference: String,
    source: String,
    expected_old_oid: String,
    message: Vec<u8>,
    identity: Identity,
    squash: bool,
    client_context: String,
    hook_headers: HeaderMap,
}

impl Merge {
    fn from_first(route: &Route, headers: &HeaderMap, bytes: &[u8]) -> Option<Self> {
        let request = Request::decode(payload(bytes)?).ok()?;
        let repository = request.repository?;
        let user = request.user?;
        if !eligible(route, headers, &repository, &user)
            || !commit::object_id(request.source.as_bytes())
            || request.message.is_empty()
            || request.message.contains(&0)
            || user.name.contains(&0)
            || user.email.contains(&0)
            || (!request.expected_old_oid.is_empty()
                && (!commit::object_id(request.expected_old_oid.as_bytes())
                    || request.expected_old_oid.len() != request.source.len()
                    || request.expected_old_oid.bytes().all(|byte| byte == b'0')))
        {
            return None;
        }
        let identity = Identity::new(&user.name, &user.email, &user.timezone, request.timestamp)?;
        if identity.name.is_empty() || identity.email.is_empty() || identity.date.starts_with('-') {
            return None;
        }
        let branch = commit::supported_revision(&request.branch)?;
        let (client_context, hook_headers) = hook_context(headers)?;
        Some(Self {
            repository,
            user,
            reference: format!("refs/heads/{branch}"),
            source: request.source.to_ascii_lowercase(),
            expected_old_oid: request.expected_old_oid.to_ascii_lowercase(),
            message: request.message,
            identity,
            squash: request.squash,
            client_context,
            hook_headers,
        })
    }
}

/// Read one request before deciding whether to intercept. Preserve all bytes if the upstream owns it.
struct Requests {
    incoming: Incoming,
    buffered: Vec<u8>,
}

#[derive(Debug)]
struct OversizedRequest;

impl std::fmt::Display for OversizedRequest {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("merge request exceeds 64 KiB")
    }
}

impl std::error::Error for OversizedRequest {}

impl Requests {
    async fn read(&mut self) -> Result<Bytes> {
        let size = loop {
            if let Some(header) = self.buffered.get(..5) {
                let size = u32::from_be_bytes(header[1..].try_into()?) as usize;
                if size > MAX_MESSAGE {
                    return Err(OversizedRequest.into());
                }
                if self.buffered.len() >= size + 5 {
                    break size + 5;
                }
            }
            let frame = self
                .incoming
                .frame()
                .await
                .context("merge request ended")??;
            let data = frame
                .into_data()
                .map_err(|_| anyhow::anyhow!("merge request ended"))?;
            self.buffered.extend_from_slice(&data);
        };
        Ok(self.buffered.drain(..size).collect::<Vec<_>>().into())
    }

    fn forward(mut self, first: Bytes) -> Body {
        let mut bytes = first.to_vec();
        bytes.append(&mut self.buffered);
        Forward {
            first: Some(bytes.into()),
            incoming: self.incoming,
        }
        .boxed_unsync()
    }
}

struct Forward {
    first: Option<Bytes>,
    incoming: Incoming,
}

impl HttpBody for Forward {
    type Data = Bytes;
    type Error = BodyError;

    fn poll_frame(mut self: Pin<&mut Self>, cx: &mut TaskContext<'_>) -> Poll<Option<OutputFrame>> {
        if let Some(bytes) = self.first.take() {
            return Poll::Ready(Some(Ok(Frame::data(bytes))));
        }
        Pin::new(&mut self.incoming)
            .poll_frame(cx)
            .map(|frame| frame.map(|value| value.map_err(Into::into)))
    }
}

struct Output(mpsc::Receiver<OutputFrame>);

impl HttpBody for Output {
    type Data = Bytes;
    type Error = BodyError;

    fn poll_frame(mut self: Pin<&mut Self>, cx: &mut TaskContext<'_>) -> Poll<Option<OutputFrame>> {
        self.0.poll_recv(cx)
    }
}

pub(crate) async fn serve<C: Connect + Clone + Send + Sync + 'static>(
    route: &Arc<Route>,
    upstream: &Client<C, Body>,
    headers: &HeaderMap,
    incoming: Incoming,
) -> std::result::Result<Response<Body>, Body> {
    let mut requests = Requests {
        incoming,
        buffered: Vec::new(),
    };
    let first = match tokio::time::timeout(APPLY_TIMEOUT, requests.read()).await {
        Ok(Ok(first)) => first,
        Ok(Err(error)) if error.is::<OversizedRequest>() => {
            return Err(requests.forward(Bytes::new()));
        }
        Err(_) => return Ok(failure("4", "First merge request timed out")),
        _ => return Ok(failure("3", "Invalid first merge request")),
    };
    let Some(merge) = Merge::from_first(route, headers, &first) else {
        return Err(requests.forward(first));
    };
    let route = route.clone();
    let upstream = upstream.clone();
    let (sender, receiver) = mpsc::channel(2);
    tokio::spawn(async move {
        let response = match execute(&route, &upstream, merge, &mut requests, &sender).await {
            Ok(response) => response,
            Err(error) => {
                eprintln!("Native merge failed: {error:#}");
                failure("13", "Native merge could not complete")
            }
        };
        let (parts, mut body) = response.into_parts();
        // Error replies with no payload carry status in their headers. After a preview has
        // already been sent, that status must travel in the final gRPC trailers instead.
        let mut status = HeaderMap::new();
        for key in ["grpc-status", "grpc-message", "grpc-status-details-bin"] {
            if let Some(value) = parts.headers.get(key) {
                status.insert(key, value.clone());
            }
        }
        if !status.is_empty() {
            let _ = sender.send(Ok(Frame::trailers(status))).await;
        } else {
            while let Some(next) = body.frame().await {
                if sender.send(next).await.is_err() {
                    break;
                }
            }
        }
    });
    let mut response = Response::new(Output(receiver).boxed_unsync());
    response
        .headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static("application/grpc"));
    response
        .headers_mut()
        .insert("x-forge-gitaly", HeaderValue::from_static("rust"));
    Ok(response)
}

async fn execute<C: Connect + Clone + Send + Sync + 'static>(
    route: &Route,
    upstream: &Client<C, Body>,
    merge: Merge,
    requests: &mut Requests,
    output: &mpsc::Sender<OutputFrame>,
) -> Result<Response<Body>> {
    let _permit = route
        .processes
        .try_acquire()
        .context("native Git workers are busy")?;
    let valid_ref = commit::git_command(&route.git, &route.repository)
        .args(["check-ref-format", &merge.reference])
        .status()
        .await?;
    if !valid_ref.success() {
        return Ok(failure("3", "Invalid merge target branch"));
    }
    let old = if merge.expected_old_oid.is_empty() {
        let Some(old) = existing_ref(route, &merge.reference).await? else {
            return Ok(failure("5", "Merge target branch not found"));
        };
        old
    } else {
        merge.expected_old_oid.clone()
    };
    let quarantine = Quarantine::create(&route.repository)?;
    let tree = match quarantine.merge_tree(route, &old, &merge.source).await? {
        MergeTree::Clean(tree) => tree,
        MergeTree::Conflicts(mut files) => {
            files.truncate(256);
            return Ok(detailed_error(
                "9",
                9,
                "Merge has conflicting files",
                ERROR,
                MergeError {
                    conflict: Some(MergeConflict {
                        conflicting_files: files,
                        conflicting_commit_ids: vec![old, merge.source],
                    }),
                },
            ));
        }
    };
    let parents = [old.as_str(), merge.source.as_str()];
    let parents = if merge.squash {
        &parents[..1]
    } else {
        &parents[..]
    };
    let oid = quarantine
        .write_unsigned_commit(
            route,
            &tree,
            parents,
            &merge.identity,
            &merge.identity,
            &merge.message,
        )
        .await?;
    let preview = frame(Reply {
        commit_id: oid.clone(),
        branch_update: None,
    })
    .context("encode merge preview")?;
    if output.send(Ok(Frame::data(preview))).await.is_err() {
        return Ok(failure("1", "Merge client disconnected"));
    }
    let confirmation = match tokio::time::timeout(APPLY_TIMEOUT, requests.read()).await {
        Ok(Ok(value)) => payload(&value).and_then(|value| Request::decode(value).ok()),
        _ => None,
    };
    if !confirmation.is_some_and(|confirmation| confirmation.apply) {
        return Ok(failure("9", "Merge aborted by client"));
    }

    let format = if oid.len() == 64 { "sha256" } else { "sha1" };
    let quarantined_repo = quarantine.repository(&merge.repository);
    let quarantine_payload = hook_environment(
        &quarantined_repo,
        format,
        &merge.user,
        &merge.client_context,
    );
    let hooks = Hooks {
        client: upstream,
        key: route.key.as_ref().context("signed merge requires a key")?,
        environment: hook_environment(
            &merge.repository,
            format,
            &merge.user,
            &merge.client_context,
        ),
        repository: merge.repository,
        headers: merge.hook_headers,
        change: format!("{old} {oid} {}\n", merge.reference).into_bytes(),
    };
    let pre = hooks
        .receive(true, Some((&quarantined_repo, &quarantine_payload)))
        .await?;
    if pre.code != 0 {
        return Ok(denied(pre, 1, RPC, &merge.user.id, &hooks.change));
    }
    quarantine.publish(&route.repository).await?;
    let update = hooks.update(&merge.reference, &old, &oid).await?;
    if update.code != 0 {
        return Ok(denied(update, 2, RPC, &merge.user.id, &hooks.change));
    }
    let command = format!("update {} {oid} {old}", merge.reference);
    if !update_reference(route, &hooks, &command).await? {
        return Ok(detailed_error(
            "9",
            9,
            "Reference changed before merge",
            ERROR,
            ReferenceOperationError {
                reference_update: Some(ReferenceUpdateError {
                    reference_name: merge.reference.into_bytes(),
                    old_oid: old,
                    new_oid: oid,
                }),
                ..Default::default()
            },
        ));
    }
    hooks.reference(ReferenceState::Committed).await?;
    let post = hooks.receive(false, None).await?;
    if post.service_error {
        return Ok(failure(
            "13",
            "Reference updated, but the post-receive hook failed",
        ));
    }
    if route.report_native {
        eprintln!("Resolved UserMergeBranch in Rust");
    }
    let data = frame(Reply {
        commit_id: String::new(),
        branch_update: Some(BranchUpdate { commit_id: oid }),
    })
    .context("encode merge response")?;
    Ok(grpc_response(data, "0", true))
}

#[cfg(test)]
mod tests;
