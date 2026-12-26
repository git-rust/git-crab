use super::*;
use crate::branch::fixture::{Fixture, finish, repository, timestamp, user};

fn request(repo: &Fixture, end: &str) -> Request {
    Request {
        repository: Some(repository()),
        user: Some(user()),
        start: repo.main.clone(),
        end: end.into(),
        author: Some(User {
            name: b"Topic Author".to_vec(),
            ..user()
        }),
        message: b"Squash topic".to_vec(),
        timestamp: Some(timestamp()),
    }
}

#[tokio::test]
async fn squash_publishes_a_single_parent_commit_without_moving_the_target() {
    let repo = Fixture::new();
    let response = repo.unary(RPC, request(&repo, &repo.topic)).await;
    let oid = finish(response, "0").await.decode::<Reply>().squash_sha;
    repo.check_commit(&oid, &repo.main);
    assert_eq!(
        repo.git(&["show", "-s", "--format=%an|%cn|%s", &oid]),
        "Topic Author|Fixture User|Squash topic"
    );
    assert_eq!(repo.head(), repo.main);
    assert!(repo.calls().is_empty());
}

#[tokio::test]
async fn squash_conflict_returns_the_path_and_leaves_the_target_unchanged() {
    let repo = Fixture::new();
    let response = repo.unary(RPC, request(&repo, &repo.conflict)).await;
    let reply = finish(response, "9").await;
    let conflict = reply.error::<SquashError>(ERROR).rebase_conflict.unwrap();
    assert_eq!(conflict.conflicting_files, [b"shared.txt".to_vec()]);
    assert_eq!(
        conflict.conflicting_commit_ids,
        [repo.main.clone(), repo.conflict.clone()]
    );
    assert_eq!(repo.head(), repo.main);
    assert!(repo.calls().is_empty());
}
