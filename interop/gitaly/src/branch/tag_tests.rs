use super::{
    CREATE_TAG, CREATE_TAG_ERROR, CreateBranch, CreateTag, CreatedTag, DELETE_TAG, ReceiveHook,
    ReferenceOperationError, TagCreated, TagDeleted,
    fixture::{Fixture, finish, git, repository, timestamp, user},
};
use crate::payload;
use prost::Message;
use std::sync::{Arc, Mutex};

const REFERENCE: &str = "refs/tags/release";
const MESSAGE: &[u8] = b"Release fixture\n";

fn create(target: &str, message: &[u8]) -> CreateTag {
    CreateTag {
        repository: Some(repository()),
        name: b"release".to_vec(),
        user: Some(user()),
        revision: target.as_bytes().to_vec(),
        message: message.to_vec(),
        timestamp: Some(timestamp()),
    }
}

fn delete(expected: &str) -> CreateBranch {
    CreateBranch {
        repository: Some(repository()),
        branch_name: b"release".to_vec(),
        user: Some(user()),
        start_point: expected.as_bytes().to_vec(),
    }
}

async fn publish(repo: &Fixture, message: &[u8]) -> CreatedTag {
    let response = repo.unary(CREATE_TAG, create(&repo.main, message)).await;
    let tag = finish(response, "0")
        .await
        .decode::<TagCreated>()
        .tag
        .unwrap();
    assert_eq!(tag.name, b"release");
    assert_eq!(tag.target_commit.as_ref().unwrap().id, repo.main);
    assert_eq!(tag.message, message);
    assert_eq!(tag.message_size, message.len() as i64);
    assert_eq!(repo.git(&["rev-parse", REFERENCE]), tag.id);
    assert_eq!(repo.git(&["rev-parse", "refs/tags/release^{}"]), repo.main);
    tag
}

#[tokio::test]
async fn lightweight_tag_points_directly_to_the_commit() {
    let repo = Fixture::new();
    let tag = publish(&repo, b"").await;
    assert_eq!(tag.id, repo.main);
    assert_eq!(repo.git(&["cat-file", "-t", REFERENCE]), "commit");
}

#[tokio::test]
async fn duplicate_and_stale_delete_preserve_the_tag_until_the_expected_oid_matches() {
    let repo = Fixture::new();
    let tag = publish(&repo, MESSAGE).await;
    let duplicate = repo.unary(CREATE_TAG, create(&repo.topic, b"")).await;
    let existing = finish(duplicate, "6")
        .await
        .error::<ReferenceOperationError>(CREATE_TAG_ERROR)
        .reference_exists
        .unwrap();
    assert_eq!(existing.reference_name, REFERENCE.as_bytes());
    assert_eq!(existing.oid, tag.id);
    assert_eq!(repo.git(&["rev-parse", REFERENCE]), tag.id);
    // The target commit exists but is not the object stored in the annotated ref.
    let stale = repo.unary(DELETE_TAG, delete(&repo.main)).await;
    assert_eq!(
        finish(stale, "9").await.headers["grpc-message"],
        "Tag reference changed before deletion"
    );
    assert_eq!(repo.git(&["rev-parse", REFERENCE]), tag.id);
    let response = repo.unary(DELETE_TAG, delete(&tag.id)).await;
    assert!(
        finish(response, "0")
            .await
            .decode::<TagDeleted>()
            .pre_receive_error
            .is_empty()
    );
    assert!(
        repo.git(&["for-each-ref", "--format=%(objectname)", REFERENCE])
            .is_empty()
    );
    assert!(repo.visible(&tag.id));
}

async fn annotation(reject: Option<&'static str>) {
    let mut repo = Fixture::new();
    let seen = Arc::new(Mutex::new(None));
    let observation = seen.clone();
    let raw = format!(
        "object {}\ntype commit\ntag release\ntagger Fixture User <fixture@example.invalid> 1700000000 +0000\n\nRelease fixture\n",
        repo.main
    );
    let expected = raw.clone();
    repo.on_hook(move |path, method, bytes| {
        if method == "PreReceiveHook" {
            // The first gRPC frame carries the quarantine environment, the second the ref change.
            let boundary = 5 + u32::from_be_bytes(bytes[1..5].try_into().unwrap()) as usize;
            let info = ReceiveHook::decode(payload(&bytes[..boundary]).unwrap())
                .unwrap()
                .repository
                .unwrap();
            let change = ReceiveHook::decode(payload(&bytes[boundary..]).unwrap()).unwrap();
            let change = std::str::from_utf8(&change.pre_receive_input).unwrap();
            let fields = change.split_whitespace().collect::<Vec<_>>();
            assert_eq!(fields[0], "0".repeat(40));
            assert_eq!(fields[2], REFERENCE);
            let oid = fields[1];
            assert_eq!(info.alternate_object_directories, ["objects"]);
            assert!(info.object_directory.starts_with("objects/incoming-forge-"));
            let directory = path.join(info.object_directory);
            assert!(directory.is_dir());
            assert!(
                !git(path)
                    .args(["cat-file", "-e", oid])
                    .output()
                    .unwrap()
                    .status
                    .success()
            );
            let object = git(path)
                .env("GIT_OBJECT_DIRECTORY", &directory)
                .env("GIT_ALTERNATE_OBJECT_DIRECTORIES", path.join("objects"))
                .args(["cat-file", "tag", oid])
                .output()
                .unwrap();
            assert!(object.status.success());
            assert_eq!(object.stdout, expected.as_bytes());
            *observation.lock().unwrap() = Some((oid.to_owned(), directory));
        }
        i32::from(reject == Some(method))
    });
    let response = repo.unary(CREATE_TAG, create(&repo.main, MESSAGE)).await;
    let (oid, directory) = seen
        .lock()
        .unwrap()
        .take()
        .expect("pre-receive inspected the tag");
    assert!(!directory.exists(), "quarantine retained after completion");
    if let Some(method) = reject {
        let custom = finish(response, "7")
            .await
            .error::<ReferenceOperationError>(CREATE_TAG_ERROR)
            .custom_hook
            .unwrap();
        assert_eq!(
            custom.hook_type,
            if method == "PreReceiveHook" { 1 } else { 2 }
        );
        assert!(
            repo.git(&["for-each-ref", "--format=%(objectname)", REFERENCE])
                .is_empty()
        );
        // The update hook runs after object promotion; rejection only prevents ref publication.
        assert_eq!(repo.visible(&oid), method == "UpdateHook");
    } else {
        let tag = finish(response, "0")
            .await
            .decode::<TagCreated>()
            .tag
            .unwrap();
        assert_eq!(tag.id, oid);
        assert_eq!(repo.git(&["rev-parse", REFERENCE]), oid);
        assert!(repo.visible(&oid));
        assert_eq!(repo.git(&["cat-file", "-t", REFERENCE]), "tag");
        assert_eq!(repo.git(&["cat-file", "tag", REFERENCE]), raw.trim_end());
        assert_eq!(repo.git(&["rev-parse", "refs/tags/release^{}"]), repo.main);
    }
}

#[tokio::test]
async fn annotated_tag_is_quarantined_then_promoted_with_fixed_tagger_and_message() {
    annotation(None).await;
}

#[tokio::test]
async fn rejected_pre_receive_discards_annotation_and_quarantine() {
    annotation(Some("PreReceiveHook")).await;
}

#[tokio::test]
async fn rejected_update_leaves_promoted_object_without_tag_ref() {
    annotation(Some("UpdateHook")).await;
}
