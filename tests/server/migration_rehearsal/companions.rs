//! Wiki and private snippet histories with distinct first and current versions.
use super::{GitAccount, NAMESPACE, Postgres, checked, objects, project_command};
use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
};

pub(super) struct History {
    bundle: PathBuf,
    tip: Vec<u8>,
    reachable: Vec<String>,
}

impl History {
    pub(super) fn create(root: &Path, file: &str) -> Self {
        let work = tempfile::tempdir_in(root).unwrap();
        let git = |args: &[&str]| {
            checked(
                Command::new("git")
                    .current_dir(work.path())
                    .env("GIT_CONFIG_GLOBAL", "/dev/null")
                    .env("GIT_CONFIG_NOSYSTEM", "1")
                    .args([
                        "-c",
                        "user.name=Migration Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                    ])
                    .args(args),
            )
        };
        git(&["init", "-q", "-b", "main"]);
        for version in ["First version", "Current version"] {
            fs::write(work.path().join(file), format!("{version} of {file}\n")).unwrap();
            git(&["add", "--", file]);
            git(&["commit", "-qm", version]);
        }
        let bundle = root.join(format!("{file}.bundle"));
        git(&[
            "bundle",
            "create",
            "-q",
            bundle.to_str().unwrap(),
            "HEAD",
            "main",
        ]);
        Self {
            bundle,
            tip: git(&["rev-parse", "HEAD"]),
            reachable: objects(work.path()),
        }
    }

    pub(super) fn import_wiki(&self, db: &Postgres, repos: &Path) {
        let feature = self.bundle.with_extension("ndjson");
        fs::write(&feature, "{\"project_id\":8,\"wiki_access_level\":10}\n").unwrap();
        checked(
            project_command(db, "import-wiki")
                .arg("--source")
                .arg(&self.bundle)
                .arg("--feature")
                .arg(feature)
                .arg("--repos")
                .arg(repos),
        );
    }

    pub(super) fn import_snippet(&self, db: &Postgres, repos: &Path) {
        checked(
            db.forge()
                .args([
                    "import-snippet",
                    "--id",
                    "43",
                    "--owner",
                    "owner",
                    "--project",
                    &format!("{NAMESPACE}/archive"),
                    "--title",
                    "Private snippet",
                    "--visibility",
                    "private",
                    "--created-at",
                    "2026-01-02T03:04:05Z",
                    "--updated-at",
                    "2026-01-02T03:04:06Z",
                    "--source",
                ])
                .arg(&self.bundle)
                .arg("--repos")
                .arg(repos),
        );
    }

    pub(super) fn verify(
        &self,
        base: &str,
        suffix: &str,
        owner: &GitAccount,
        outsider: &GitAccount,
    ) {
        let url = format!("{base}/{NAMESPACE}/archive{suffix}.git");
        let checkout = tempfile::tempdir().unwrap();
        owner.bind_git(base);
        outsider.bind_git(base);
        checked(
            owner
                .git(checkout.path())
                .args(["clone", "--bare", &url, "."]),
        );
        assert_eq!(
            checked(owner.git(checkout.path()).args(["rev-parse", "HEAD"])),
            self.tip
        );
        assert_eq!(objects(checkout.path()), self.reachable);
        assert!(
            !outsider
                .git(checkout.path())
                .args(["ls-remote", &url])
                .output()
                .unwrap()
                .status
                .success()
        );
    }
}
