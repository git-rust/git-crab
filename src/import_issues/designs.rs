//! A project export carries the design Git history separately from project.bundle.
//! Never expose design objects to a caller who can only read the code repository.
mod annotations;

use crate::{import, import_export::records, lfs, projects::git};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    path::Path,
};
use uuid::Uuid;

const LIMIT: u64 = 128 * 1024 * 1024;

#[derive(Deserialize, Serialize, PartialEq)]
pub(super) struct Design {
    iid: i64,
    project_id: i64,
    filename: String,
    relative_position: Option<i32>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    notes: Vec<serde_json::Value>,
}

#[derive(Deserialize, Serialize)]
pub(super) struct Version {
    #[serde(skip)]
    parent: String,
    sha: String,
    created_at: DateTime<Utc>,
    author_id: i64,
    #[serde(default)]
    author: String,
    actions: Vec<Action>,
}

#[derive(Deserialize, Serialize)]
struct Action {
    event: String,
    design: Design,
    #[serde(skip)]
    oid: Option<String>,
    #[serde(skip)]
    content: Option<Vec<u8>>,
}

#[derive(Serialize)]
pub(super) struct Collection {
    designs: BTreeMap<i64, Design>,
    versions: Vec<Version>,
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    threads: BTreeMap<String, annotations::Thread>,
}

impl Collection {
    pub fn new(
        project: i64,
        iid: i64,
        designs: Vec<Design>,
        mut versions: Vec<Version>,
        users: &BTreeMap<i64, String>,
        note_ids: &mut BTreeSet<i64>,
    ) -> Result<Self> {
        let mut indexed = BTreeMap::new();
        let mut threads = BTreeMap::new();
        for mut design in designs {
            ensure!(
                design.project_id == project
                    && design.iid > 0
                    && (1..=255).contains(&design.filename.len())
                    && !design.filename.contains(['/', '\\', '\0'])
                    && !matches!(design.filename.as_str(), "." | ".."),
                "invalid design identity"
            );
            annotations::Thread::collect(&mut design, iid, users, note_ids, &mut threads)?;
            ensure!(
                indexed.insert(design.iid, design).is_none(),
                "duplicate design IID"
            );
        }
        let mut used = BTreeSet::new();
        for version in &mut versions {
            version.author = records::actor(users, version.author_id)?.username;
            ensure!(
                version.sha.len() == 40
                    && version.sha.bytes().all(|v| v.is_ascii_hexdigit())
                    && !version.actions.is_empty(),
                "invalid design version"
            );
            for action in &version.actions {
                ensure!(
                    indexed.get(&action.design.iid) == Some(&action.design),
                    "design action belongs to a different design"
                );
                used.insert(action.design.iid);
            }
        }
        ensure!(used.len() == indexed.len(), "design missing action history");
        Ok(Self {
            designs: indexed,
            threads,
            versions,
        })
    }

    pub fn empty(&self) -> bool {
        self.versions.is_empty()
    }

    pub async fn save(&self, db: &mut PgConnection, issue: i64) -> Result<()> {
        let mut ids = BTreeMap::new();
        for design in self.designs.values() {
            let id:i64=sqlx::query_scalar("INSERT INTO issue_designs(issue_id,iid,filename,relative_position) VALUES($1,$2,$3,$4) RETURNING id")
                .bind(issue).bind(design.iid).bind(&design.filename).bind(design.relative_position)
                .fetch_one(&mut *db).await?;
            ids.insert(design.iid, id);
        }
        let mut versions = BTreeMap::new();
        for version in &self.versions {
            let id:i64=sqlx::query_scalar("INSERT INTO issue_design_versions(issue_id,sha,author,created_at,parent_sha) VALUES($1,$2,$3,$4,$5) RETURNING id")
                .bind(issue).bind(&version.sha).bind(&version.author).bind(version.created_at).bind(&version.parent)
                .fetch_one(&mut *db).await?;
            versions.insert(version.sha.as_str(), id);
            for action in &version.actions {
                sqlx::query("INSERT INTO issue_design_actions(issue_id,version_id,design_id,event,oid,content) VALUES($1,$2,$3,$4,$5,$6)")
                   .bind(issue).bind(id).bind(ids[&action.design.iid]).bind(&action.event)
                   .bind(&action.oid).bind(action.content.as_deref()).execute(&mut *db).await?;
            }
        }
        for (original, thread) in &self.threads {
            thread.save(db, issue, original, &ids, &versions).await?;
        }
        Ok(())
    }
}

async fn read(repo: &Path, args: &[&str]) -> Result<Vec<u8>> {
    let output = git().arg("--git-dir").arg(repo).args(args).output().await?;
    ensure!(output.status.success(), "cannot read design repository");
    Ok(output.stdout)
}

fn regular(path: &Path, limit: u64) -> Result<()> {
    let meta = fs::symlink_metadata(path)?;
    ensure!(
        meta.is_file() && meta.len() <= limit,
        "expected bounded regular file"
    );
    Ok(())
}

struct Objects<'a> {
    repo: &'a Path,
    source: &'a Path,
    manifest: BTreeMap<String, Vec<i32>>,
    remaining: u64,
}

impl Objects<'_> {
    async fn verify(&mut self, iid: i64, version: &mut Version) -> Result<()> {
        let diff = read(
            self.repo,
            &[
                "diff-tree",
                "--root",
                "--no-commit-id",
                "-r",
                "--raw",
                "--no-abbrev",
                "--no-renames",
                "-z",
                &version.sha,
            ],
        )
        .await?;
        let mut records = std::str::from_utf8(&diff)?.split_terminator('\0');
        let mut changes = BTreeMap::new();
        while let Some(header) = records.next() {
            let path = records.next().context("missing design file path")?;
            let fields: Vec<_> = header.split(' ').collect();
            let (event, blob) = match fields.as_slice() {
                [":000000", "100644", _, blob, "A"] => ("creation", *blob),
                [":100644", "100644", _, blob, "M"] => ("modification", *blob),
                [":100644", "000000", _, blob, "D"] => ("deletion", *blob),
                _ => bail!("unsupported design tree entry"),
            };
            ensure!(
                changes.insert(path, (event, blob)).is_none(),
                "duplicate design file"
            );
        }
        for action in &mut version.actions {
            let path = format!("designs/issue-{iid}/{}", action.design.filename);
            let (event, blob) = changes
                .remove(path.as_str())
                .context("missing Git change for design")?;
            ensure!(
                action.event == event,
                "design event differs from Git change"
            );
            if event == "deletion" {
                continue;
            }
            let size = read(self.repo, &["cat-file", "-s", blob]).await?;
            ensure!(
                std::str::from_utf8(&size)?.trim().parse::<u64>()? <= 1024,
                "design must reference an LFS pointer"
            );
            let pointer = read(self.repo, &["cat-file", "blob", blob]).await?;
            let (oid, size) =
                lfs::pointers::pointer(&pointer).context("invalid design LFS pointer")?;
            ensure!(
                self.manifest
                    .get(oid)
                    .is_some_and(|kinds| kinds.contains(&2)),
                "missing design object in LFS manifest"
            );
            self.remaining = self
                .remaining
                .checked_sub(size)
                .context("design objects exceed 128 MiB")?;
            let path = self.source.join("lfs-objects").join(oid);
            regular(&path, size)?;
            let mut content = Vec::new();
            lfs::import::verified_copy(File::open(path)?, &mut content, oid, size)?;
            action.oid = Some(oid.to_owned());
            action.content = Some(content);
        }
        ensure!(
            changes.is_empty(),
            "design changes missing from issue export"
        );
        Ok(())
    }
}

// Verify the entire design chain before writing any database row. Repack only
// the verified branch so unrelated refs or unreachable objects cannot leak.
pub(super) async fn prepare(
    source: Option<&Path>,
    batch: &mut super::source::Batch,
) -> Result<Option<(Vec<u8>, i32)>> {
    let count: usize = batch
        .rows
        .values()
        .map(|issue| issue.designs.versions.len())
        .sum();
    if count == 0 {
        return Ok(None);
    }
    let source = source
        .context("designs require --design-archive pointing to the extracted CE project archive")?;
    let bundle = source.join("project.design.bundle");
    let manifest = source.join("lfs-objects.json");
    regular(&bundle, LIMIT)?;
    regular(&manifest, 16 * 1024 * 1024)?;
    ensure!(
        source.join("lfs-objects").symlink_metadata()?.is_dir(),
        "missing design LFS directory"
    );
    let storage = tempfile::tempdir()?;
    let repo = import::bundle::unpack(&bundle.canonicalize()?, storage.path(), None).await?;
    let mut objects = Objects {
        repo: repo.path(),
        source,
        manifest: serde_json::from_reader(File::open(manifest)?)?,
        remaining: LIMIT,
    };
    let commits = read(
        repo.path(),
        &[
            "rev-list",
            "--reverse",
            "--parents",
            "--max-count=50001",
            "HEAD",
        ],
    )
    .await?;
    let mut order = BTreeMap::new();
    let mut previous = None;
    for (index, line) in std::str::from_utf8(&commits)?.lines().enumerate() {
        let (sha, parent) = line
            .split_once(' ')
            .map_or((line, None), |(sha, parent)| (sha, Some(parent)));
        ensure!(
            parent == previous && index < 50000,
            "expected linear design history"
        );
        order.insert(sha, (index, parent));
        previous = Some(sha);
    }
    ensure!(count == order.len(), "incomplete project design history");
    let mut threads = BTreeSet::new();
    for issue in batch.rows.values_mut() {
        issue
            .designs
            .versions
            .sort_by_key(|v| order.get(v.sha.as_str()).map(|pair| pair.0));
        for version in &mut issue.designs.versions {
            let (_, parent) = order
                .remove(version.sha.as_str())
                .context("unknown or repeated design revision")?;
            version.parent = parent.map_or_else(|| "0".repeat(40), str::to_owned);
            objects.verify(issue.iid, version).await?;
        }
        for (source, thread) in &mut issue.designs.threads {
            ensure!(
                threads.insert(source.as_str()),
                "duplicate design discussion across issues"
            );
            thread.verify(&issue.designs.versions)?;
        }
    }
    let head = read(repo.path(), &["symbolic-ref", "HEAD"]).await?;
    let bundle = read(
        repo.path(),
        &[
            "bundle",
            "create",
            "-",
            "HEAD",
            std::str::from_utf8(&head)?.trim(),
        ],
    )
    .await?;
    ensure!(
        bundle.len() as u64 <= LIMIT,
        "design bundle exceeds 128 MiB"
    );
    Ok(Some((bundle, count as i32)))
}

pub(super) async fn save_bundle(
    db: &mut PgConnection,
    project: Uuid,
    bundle: Vec<u8>,
    count: i32,
) -> Result<()> {
    let inserted=sqlx::query("INSERT INTO project_design_bundles(project_id,bundle,versions) VALUES($1,$2,$3) ON CONFLICT DO NOTHING")
        .bind(project).bind(bundle).bind(count).execute(db).await?;
    ensure!(
        inserted.rows_affected() == 1,
        "target project already has a design repository"
    );
    Ok(())
}
