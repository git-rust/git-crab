use super::{MergeConflict, User, detailed_error, eligible};
use crate::{
    Body, Route, commit, frame, grpc_response,
    quarantine::{MergeTree, Quarantine},
    tag::Identity,
    wire,
};
use hyper::{HeaderMap, Response};
use prost::Message;
use std::time::Duration;

pub(crate) const RPC: &str = "/gitaly.OperationService/UserSquash";
const ERROR: &str = "type.googleapis.com/gitaly.UserSquashError";

#[derive(Message)]
struct Request {
    #[prost(message, optional, tag = "1")]
    repository: Option<wire::Repository>,
    #[prost(message, optional, tag = "2")]
    user: Option<User>,
    #[prost(string, tag = "5")]
    start: String,
    #[prost(string, tag = "6")]
    end: String,
    #[prost(message, optional, tag = "7")]
    author: Option<User>,
    #[prost(bytes, tag = "8")]
    message: Vec<u8>,
    #[prost(message, optional, tag = "9")]
    timestamp: Option<wire::Timestamp>,
}

#[derive(Message)]
struct Reply {
    #[prost(string, tag = "1")]
    squash_sha: String,
}

#[derive(Message)]
struct SquashError {
    #[prost(message, optional, tag = "2")]
    rebase_conflict: Option<MergeConflict>,
}

pub(crate) async fn run(
    route: &Route,
    headers: &HeaderMap,
    input: &[u8],
) -> Option<Response<Body>> {
    let mut request = Request::decode(input).ok()?;
    let repository = request.repository.as_ref()?;
    let user = request.user.as_ref()?;
    let author = request.author.as_ref()?;
    // The opt-in requires an upstream without signing or committer overrides, including
    // for CE requests that set sign=true.
    if !eligible(route, headers, repository, user)
        || !commit::object_id(request.start.as_bytes())
        || !commit::object_id(request.end.as_bytes())
        || request.start.len() != request.end.len()
        || request.message.is_empty()
        || request.message.contains(&0)
    {
        return None;
    }
    let timestamp = request.timestamp?;
    if timestamp.seconds < 0 {
        return None;
    }
    let author = identity(author, timestamp)?;
    let committer = identity(user, timestamp)?;
    request.start.make_ascii_lowercase();
    request.end.make_ascii_lowercase();
    if !request.message.ends_with(b"\n") {
        request.message.push(b'\n');
    }
    let _permit = route.processes.try_acquire().ok()?;
    tokio::time::timeout(
        Duration::from_secs(4),
        resolve_commits(route, &request.start, &request.end),
    )
    .await
    .ok()??;
    let quarantine = Quarantine::create(&route.repository).ok()?;
    let tree = match quarantine
        .merge_tree(route, &request.start, &request.end)
        .await
        .ok()?
    {
        MergeTree::Clean(tree) => tree,
        MergeTree::Conflicts(files) => {
            let error = SquashError {
                rebase_conflict: Some(MergeConflict {
                    conflicting_files: files,
                    conflicting_commit_ids: vec![request.start, request.end],
                }),
            };
            // Oversized gRPC details remain the upstream server's responsibility.
            if error.encoded_len() > 4096 {
                return None;
            }
            return Some(detailed_error(
                "9",
                9,
                "squashing commits: merge: there are conflicting files",
                ERROR,
                error,
            ));
        }
    };
    let squash_sha = quarantine
        .write_unsigned_commit(
            route,
            &tree,
            &[&request.start],
            &author,
            &committer,
            &request.message,
        )
        .await
        .ok()?;
    quarantine.publish(&route.repository).await.ok()?;
    Some(grpc_response(frame(Reply { squash_sha })?, "0", true))
}

fn identity(user: &User, timestamp: wire::Timestamp) -> Option<Identity> {
    if user.name.contains(&0) || user.email.contains(&0) {
        return None;
    }
    let identity = Identity::new(&user.name, &user.email, &user.timezone, Some(timestamp))?;
    (!identity.name.is_empty() && !identity.email.is_empty()).then_some(identity)
}

async fn resolve_commits(route: &Route, start: &str, end: &str) -> Option<()> {
    let output = commit::git_command(&route.git, &route.repository)
        .args([
            "rev-parse",
            &format!("{start}^{{commit}}"),
            &format!("{end}^{{commit}}"),
        ])
        .output()
        .await
        .ok()?;
    let mut revisions = std::str::from_utf8(&output.stdout).ok()?.lines();
    (output.status.success() && revisions.next()? == start && revisions.next()? == end)
        .then_some(())
}

#[cfg(test)]
mod tests;
