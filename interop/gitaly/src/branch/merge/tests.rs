use super::*;
use crate::branch::fixture::{Fixture, finish, repository, timestamp, user};

fn request(source: &str) -> Request {
    Request {
        repository: Some(repository()),
        user: Some(user()),
        source: source.into(),
        branch: b"main".to_vec(),
        message: b"Merge topic\n".to_vec(),
        timestamp: Some(timestamp()),
        ..Default::default()
    }
}

async fn start(repo: &Fixture, source: &str) -> (mpsc::Sender<OutputFrame>, Response<Incoming>) {
    let (sender, receiver) = mpsc::channel(2);
    sender
        .send(Ok(Frame::data(frame(request(source)).unwrap())))
        .await
        .unwrap();
    let response = repo.call(RPC, Output(receiver).boxed_unsync()).await;
    (sender, response)
}

async fn preview(repo: &Fixture) -> (mpsc::Sender<OutputFrame>, Response<Incoming>, String) {
    let (sender, mut response) = start(repo, &repo.topic).await;
    let mut buffer = Vec::new();
    let reply = loop {
        let data = response
            .body_mut()
            .frame()
            .await
            .unwrap()
            .unwrap()
            .into_data()
            .expect("expected merge preview");
        buffer.extend(data);
        if let Some(message) = payload(&buffer) {
            break Reply::decode(message).unwrap();
        }
    };
    assert!(reply.branch_update.is_none());
    assert!(commit::object_id(reply.commit_id.as_bytes()));
    assert_eq!(repo.head(), repo.main);
    assert!(!repo.visible(&reply.commit_id));
    assert!(repo.calls().is_empty());
    (sender, response, reply.commit_id)
}

async fn confirm(sender: mpsc::Sender<OutputFrame>, apply: bool) {
    let confirmation = frame(Request {
        apply,
        ..Default::default()
    })
    .unwrap();
    sender.send(Ok(Frame::data(confirmation))).await.unwrap();
}

#[tokio::test]
async fn confirmed_preview_publishes_the_merged_tree_with_ordered_parents() {
    let repo = Fixture::new();
    let (sender, response, preview) = preview(&repo).await;
    confirm(sender, true).await;
    let reply = finish(response, "0").await.decode::<Reply>();
    assert!(reply.commit_id.is_empty());
    assert_eq!(reply.branch_update.unwrap().commit_id, preview);
    assert_eq!(repo.head(), preview);
    repo.check_commit(&preview, &format!("{} {}", repo.main, repo.topic));
    assert_eq!(
        repo.calls(),
        [
            "PreReceiveHook",
            "UpdateHook",
            "ReferenceTransactionHook",
            "ReferenceTransactionHook",
            "ReferenceTransactionHook",
            "PostReceiveHook"
        ]
    );
}

#[tokio::test]
async fn declining_the_preview_keeps_the_target_and_discards_the_commit() {
    let repo = Fixture::new();
    let (sender, response, preview) = preview(&repo).await;
    confirm(sender, false).await;
    let reply = finish(response, "9").await;
    assert_eq!(reply.headers["grpc-message"], "Merge aborted by client");
    assert!(reply.bytes.is_empty());
    assert_eq!(repo.head(), repo.main);
    assert!(!repo.visible(&preview));
    assert!(repo.calls().is_empty());
}

#[tokio::test]
async fn conflicting_merge_reports_paths_and_both_commits_without_preview() {
    let repo = Fixture::new();
    let (_sender, response) = start(&repo, &repo.conflict).await;
    let reply = finish(response, "9").await;
    assert_eq!(reply.headers["grpc-message"], "Merge has conflicting files");
    let conflict = reply.error::<MergeError>(ERROR).conflict.unwrap();
    assert_eq!(conflict.conflicting_files, [b"shared.txt".to_vec()]);
    assert_eq!(
        conflict.conflicting_commit_ids,
        [repo.main.clone(), repo.conflict.clone()]
    );
    assert_eq!(repo.head(), repo.main);
    assert!(repo.calls().is_empty());
}

#[tokio::test]
async fn target_moved_after_preview_is_not_overwritten() {
    let repo = Fixture::new();
    let (sender, response, preview) = preview(&repo).await;
    // The preview is the synchronization point. Replace the ref before the
    // confirmation is even enqueued, then let the real Git transaction run.
    repo.git(&["update-ref", "refs/heads/main", &repo.topic, &repo.main]);
    confirm(sender, true).await;
    let reply = finish(response, "9").await;
    assert_eq!(
        reply.headers["grpc-message"],
        "Reference changed before merge"
    );
    let update = reply
        .error::<ReferenceOperationError>(ERROR)
        .reference_update
        .unwrap();
    assert_eq!(update.reference_name, b"refs/heads/main");
    assert_eq!(update.old_oid, repo.main);
    assert_eq!(update.new_oid, preview);
    assert_eq!(repo.head(), repo.topic);
    // Promotion precedes the compare-and-swap. Visibility is independent of ref success.
    assert!(repo.visible(&preview));
    assert!(!repo.calls().iter().any(|name| name == "PostReceiveHook"));
}
