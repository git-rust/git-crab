use crate::{
    access::Permission,
    repository::{LIST_LIMIT, Repo},
    reviews::versions::Snapshot,
};
use std::{
    collections::VecDeque,
    sync::{Arc, Mutex},
};
use tokio::sync::OnceCell;
use uuid::Uuid;

const CAPACITY: usize = 128;
const MAX_FILES: usize = 1_000; // CE 19.6.2 default diff_max_files.

struct Entry {
    project: Uuid,
    base: String,
    head: String,
    count: Arc<OnceCell<String>>,
}

#[derive(Default)]
struct Counts(Mutex<VecDeque<Entry>>);

impl Counts {
    fn slot(&self, project: Uuid, base: &str, head: &str) -> Arc<OnceCell<String>> {
        let mut entries = self.0.lock().unwrap();
        let entry = if let Some(i) = entries
            .iter()
            .position(|e| e.project == project && e.base == base && e.head == head)
        {
            entries.remove(i).unwrap()
        } else {
            if entries.len() == CAPACITY {
                entries.pop_front();
            }
            Entry {
                project,
                base: base.into(),
                head: head.into(),
                count: Arc::default(),
            }
        };
        let count = Arc::clone(&entry.count);
        entries.push_back(entry);
        count
    }
}

// GitLab's file count is relative to the version's merge base, even after the
// target advances. The count is immutable across readers of this exact pair.
// Only the slot lookup holds a lock. Cancellation and errors permit a retry.
pub(super) async fn get(repo: &Repo, snapshot: &Snapshot) -> Option<String> {
    static COUNTS: Counts = Counts(Mutex::new(VecDeque::new()));
    let (base, head) = (&snapshot.base_sha, &snapshot.head_sha);
    if repo.permission < Permission::Read
        || base == head
        || ![base, head]
            .iter()
            .all(|sha| matches!(sha.len(), 40 | 64) && sha.bytes().all(|b| b.is_ascii_hexdigit()))
        || !tokio::fs::metadata(repo.path.join("HEAD"))
            .await
            .ok()?
            .is_file()
    {
        return None;
    }
    let slot = COUNTS.slot(repo.id, base, head);
    slot.get_or_try_init(|| count(repo, base, head))
        .await
        .ok()
        .cloned()
}

async fn count(repo: &Repo, base: &str, head: &str) -> Result<String, ()> {
    // Match /versions rename and path handling. Avoid materializing the full
    // path list for a large diff. A truncated path list is never an exact count.
    let mut files = 0;
    let mut scanned = 0;
    let paths = repo
        .git_prefix(
            &[
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--find-renames",
                "--name-only",
                "-z",
                base,
                head,
                "--",
            ],
            LIST_LIMIT,
            |prefix| {
                files += prefix[scanned..].iter().filter(|b| **b == 0).count();
                scanned = prefix.len();
                files > MAX_FILES
            },
        )
        .await
        .map_err(|_| ())?;
    size(files, paths.len() as u64).ok_or(())
}

fn size(files: usize, bytes: u64) -> Option<String> {
    if files > MAX_FILES {
        Some(format!("{MAX_FILES}+"))
    } else {
        (bytes < LIST_LIMIT).then(|| files.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_proven_file_overflow_gets_a_plus_suffix() {
        assert_eq!(size(0, 0).as_deref(), Some("0"));
        assert_eq!(size(1_000, 2_000).as_deref(), Some("1000"));
        assert_eq!(size(1_001, 2_002).as_deref(), Some("1000+"));
        assert_eq!(size(1_001, LIST_LIMIT).as_deref(), Some("1000+"));
        assert_eq!(size(999, LIST_LIMIT), None);
    }

    #[tokio::test]
    async fn concurrent_readers_share_only_successful_counts_for_the_same_project_and_diff() {
        let cache = Counts::default();
        let project = Uuid::new_v4();
        let first = cache.slot(project, "base", "head");
        assert!(
            first
                .get_or_try_init(|| async { Err::<String, ()>(()) })
                .await
                .is_err()
        );
        assert!(first.get().is_none());
        let next = cache.slot(project, "base", "head");
        let (a, b) = tokio::join!(
            first.get_or_init(|| async {
                tokio::task::yield_now().await;
                "1".into()
            }),
            next.get_or_init(|| async { "2".into() })
        );
        assert!(std::ptr::eq(a, b));
        assert!(cache.slot(project, "base", "head").get().is_some());
        assert!(cache.slot(project, "new", "head").get().is_none());
        assert!(cache.slot(project, "base", "new").get().is_none());
        assert!(cache.slot(Uuid::new_v4(), "base", "head").get().is_none());
        for i in 0..CAPACITY {
            cache.slot(project, "base", &i.to_string());
        }
        assert_eq!(cache.0.lock().unwrap().len(), CAPACITY);
        assert!(cache.slot(project, "base", "head").get().is_none());
    }

    #[tokio::test]
    #[ignore = "requires local Git"]
    async fn cached_renames_still_require_a_readable_repository() {
        use std::{fs, process::Command};

        let root = tempfile::tempdir().unwrap();
        let dir = root.path();
        let git = |args: &[&str]| {
            let out = Command::new("git")
                .current_dir(dir)
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .args([
                    "-c",
                    "user.name=Review",
                    "-c",
                    "user.email=review@example.invalid",
                ])
                .args(args)
                .output()
                .unwrap();
            assert!(out.status.success());
            String::from_utf8(out.stdout).unwrap().trim().to_owned()
        };
        git(&["init", "-b", "main"]);
        fs::write(dir.join("before"), "base").unwrap();
        git(&["add", "before"]);
        git(&["commit", "-m", "Base"]);
        let base = git(&["rev-parse", "HEAD"]);
        git(&["mv", "before", "after\nline"]);
        git(&["commit", "-m", "Rename"]);
        let snapshot = Snapshot {
            base_sha: base.clone(),
            start_sha: base,
            head_sha: git(&["rev-parse", "HEAD"]),
        };
        let mut repo = Repo::for_import(Uuid::new_v4(), dir.join(".git"), "owner".into());
        assert_eq!(get(&repo, &snapshot).await.as_deref(), Some("1"));
        fs::write(dir.join("binary.dat"), [0_u8, 255, 0, 255]).unwrap();
        git(&["add", "binary.dat"]);
        git(&["commit", "-m", "Binary"]);
        let next = Snapshot {
            base_sha: snapshot.base_sha.clone(),
            start_sha: snapshot.start_sha.clone(),
            head_sha: git(&["rev-parse", "HEAD"]),
        };
        // One rename and one binary change count as two files. No live branch is
        // consulted when re-reading the old snapshot after the new commit.
        assert_eq!(get(&repo, &next).await.as_deref(), Some("2"));
        assert_eq!(get(&repo, &snapshot).await.as_deref(), Some("1"));
        repo.permission = Permission::Guest;
        assert!(get(&repo, &snapshot).await.is_none());
        repo.permission = Permission::Read;
        assert_eq!(get(&repo, &snapshot).await.as_deref(), Some("1"));
        fs::rename(repo.path.join("HEAD"), dir.join("saved_head")).unwrap();
        assert!(get(&repo, &snapshot).await.is_none());
    }
}
