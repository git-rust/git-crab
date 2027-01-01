mod manifest;
mod receipts;
pub(crate) mod strict;
pub(crate) use manifest::{AcceptedAction, SIZE_LIMIT, read_limited};

use crate::import_export::read_rows;
use anyhow::{Context, Result, ensure};
use serde::Serialize;
use serde_json::Value;
use sqlx::PgPool;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::{Path, PathBuf},
};

#[derive(clap::Args)]
pub struct Options {
    #[arg(long)]
    owner: String,
    #[arg(long)]
    name: String,
    /// Optional project API snapshot to audit the source legacy registry flag.
    #[arg(long)]
    project_api: Option<PathBuf>,
    /// Directory tree/project from an extracted CE project export.
    #[arg(long)]
    source: PathBuf,
    #[arg(long, value_parser=clap::value_parser!(i64).range(1..))]
    source_project: i64,
    /// Optional TSV mapping of source user IDs to local usernames for personal owner verification.
    #[arg(long)]
    users: Option<PathBuf>,
    /// Require every source record to match this reviewed manifest and the live target.
    #[arg(long, requires = "users")]
    manifest: Option<PathBuf>,
    /// TSV mapping source project IDs to local paths, as used to import fork merge requests.
    #[arg(long, requires = "manifest")]
    projects: Option<PathBuf>,
    /// External diff manifest and sibling blobs used for the merge request import.
    #[arg(long, requires = "manifest")]
    external_diffs: Option<PathBuf>,
    /// New private NDJSON file for the identity map and the outcome of each record.
    #[arg(long, requires = "manifest")]
    details: Option<PathBuf>,
}

#[derive(Default, Serialize)]
struct Counts {
    records: usize,
    imported_present: usize,
    reasons: BTreeMap<&'static str, usize>,
    null_placeholders: usize,
}

#[derive(Default)]
struct Source {
    counts: Counts,
    keys: BTreeSet<String>,
    members: BTreeMap<i64, MemberAccess>,
    owner_records: usize,
    owner: Option<(i64, i64)>,
}

#[derive(serde::Deserialize)]
struct MemberAccess {
    user_id: i64,
    access_level: i32,
    created_at: Option<Value>,
    expires_at: Option<chrono::NaiveDate>,
}

const VERIFY_OWNER_MANUALLY: &str = "project_owner_requires_separate_verification";

fn count_member(source: &mut Source, row: Value, project: i64, verify_owner: bool) -> Result<()> {
    let Some(scope) = row["source_id"].as_i64() else {
        source.counts.reason("missing_project_scope");
        return Ok(());
    };
    if scope != project || row["source_type"] != "Project" {
        source.counts.reason("outside_source_project");
        return Ok(());
    }
    let id = row["id"].as_i64().filter(|n| *n > 0);
    let owner = row["access_level"] == 50;
    if owner && verify_owner {
        source.owner_records += 1;
        if source.owner_records == 1 {
            source.owner = id.zip(
                serde_json::from_value::<crate::import_members::Export>(row)
                    .ok()
                    .and_then(|member| member.personal_owner()),
            );
        }
        return Ok(());
    }
    let Some(id) = id else {
        source.counts.reason("missing_source_key");
        return Ok(());
    };
    if owner {
        source.counts.reason(VERIFY_OWNER_MANUALLY);
        return Ok(());
    }
    let member: crate::import_members::Export = serde_json::from_value(row.clone())?;
    if !member.eligible(false) {
        source.counts.reason("restricted_membership");
        return Ok(());
    }
    match source.members.entry(id) {
        std::collections::btree_map::Entry::Vacant(entry) => {
            entry.insert(serde_json::from_value(row)?);
        }
        std::collections::btree_map::Entry::Occupied(_) => {
            source.counts.reason("duplicate_source_key")
        }
    }
    Ok(())
}

fn audit_owner(source: &mut Source, users: &BTreeMap<i64, String>, personal_owner: Option<&str>) {
    if source.owner_records == 0 {
        return;
    }
    let candidate = source.owner.filter(|(id, user)| {
        source.owner_records == 1
            && !source.members.contains_key(id)
            && !source
                .members
                .values()
                .any(|member| member.user_id == *user)
    });
    let (Some((_, user)), Some(owner)) = (candidate, personal_owner) else {
        *source
            .counts
            .reasons
            .entry(VERIFY_OWNER_MANUALLY)
            .or_default() += source.owner_records;
        return;
    };
    match users.get(&user) {
        Some(username) if username == owner => source.counts.imported_present += 1,
        Some(_) => source.counts.reason("project_owner_target_differs"),
        None => source.counts.reason("project_owner_unmapped"),
    }
}

async fn audit_members(
    db: &mut sqlx::PgConnection,
    source: &mut Source,
    project: uuid::Uuid,
    source_project: i64,
) -> Result<()> {
    #[derive(sqlx::FromRow)]
    struct Receipt {
        source_member: i64,
        source_user: i64,
        level: Option<i32>,
        created_at: Option<chrono::DateTime<chrono::Utc>>,
        source_created_at: Option<chrono::DateTime<chrono::Utc>>,
        expires_at: Option<chrono::NaiveDate>,
    }
    let today: chrono::NaiveDate = sqlx::query_scalar("SELECT (now() AT TIME ZONE 'UTC')::date")
        .fetch_one(&mut *db)
        .await?;
    let receipts:Vec<Receipt>=sqlx::query_as("SELECT x.source_member,x.source_user,m.expires_at,m.created_at,x.source_created_at,
        forge_project_member_level(m.role) AS level
        FROM gitlab_member_imports x LEFT JOIN members m ON m.project_id=x.project_id AND m.username=x.username
        WHERE x.project_id=$1 AND x.source_container=$2").bind(project).bind(source_project).fetch_all(db).await?;
    let receipts: BTreeMap<_, _> = receipts.into_iter().map(|r| (r.source_member, r)).collect();
    for (id, expected) in &source.members {
        let created_at =
            crate::import_members::membership_created_at(expected.created_at.as_ref())?;
        if expected.expires_at.is_some_and(|day| day <= today) {
            let active = receipts
                .get(id)
                .is_some_and(|r| r.level.is_some() && r.expires_at.is_none_or(|day| day > today));
            source.counts.reason(if active {
                "expired_source_still_grants_access"
            } else {
                "source_membership_expired"
            });
        } else {
            match receipts.get(id) {
                None => source.counts.reason("no_import_receipt"),
                Some(r) if r.level.is_none() => source.counts.reason("imported_target_deleted"),
                Some(r)
                    if r.source_user != expected.user_id
                        || r.level != Some(expected.access_level)
                        || r.expires_at != expected.expires_at =>
                {
                    source.counts.reason("target_access_differs")
                }
                Some(r) if r.source_created_at != created_at => {
                    source.counts.reason("source_creation_time_differs")
                }
                Some(r) if created_at.is_some() && r.created_at != created_at => {
                    source.counts.reason("target_creation_time_differs")
                }
                Some(_) => source.counts.imported_present += 1,
            }
        }
    }
    Ok(())
}

impl Counts {
    fn reason(&mut self, reason: &'static str) {
        *self.reasons.entry(reason).or_default() += 1;
    }
}

struct Relation {
    name: &'static str,
    scope: &'static str,
    key: &'static str,
    table: &'static str,
    source_column: &'static str,
    target_column: &'static str,
}
const TRACKED: [Relation; 5] = [
    Relation {
        name: "labels",
        scope: "project_id",
        key: "id",
        table: "gitlab_label_imports",
        source_column: "source_label",
        target_column: "label_id",
    },
    Relation {
        name: "milestones",
        scope: "project_id",
        key: "id",
        table: "gitlab_milestone_imports",
        source_column: "source_milestone",
        target_column: "milestone_id",
    },
    Relation {
        name: "issues",
        scope: "project_id",
        key: "id",
        table: "gitlab_issue_imports",
        source_column: "source_issue",
        target_column: "issue_id",
    },
    Relation {
        name: "merge_requests",
        scope: "target_project_id",
        key: "id",
        table: "gitlab_review_imports",
        source_column: "source_review",
        target_column: "review_id",
    },
    Relation {
        name: "releases",
        scope: "project_id",
        key: "tag",
        table: "gitlab_release_imports",
        source_column: "source_tag",
        target_column: "release_id",
    },
];

fn load(dir: &Path, project: i64, verify_owner: bool) -> Result<BTreeMap<String, Source>> {
    ensure!(
        fs::symlink_metadata(dir)?.is_dir(),
        "expected the extracted tree/project directory"
    );
    let mut relations = BTreeMap::new();
    for entry in fs::read_dir(dir)? {
        let path = entry?.path();
        if path.extension().and_then(|s| s.to_str()) != Some("ndjson") {
            continue;
        }
        let name = path
            .file_stem()
            .and_then(|s| s.to_str())
            .context("invalid export filename")?;
        if name.starts_with('.') {
            continue;
        }
        ensure!(
            fs::symlink_metadata(&path)?.is_file(),
            "expected a regular relation file"
        );
        let tracked = TRACKED.iter().find(|r| r.name == name);
        let mut source = Source::default();
        read_rows(&path, |line, _| {
            let row: Value = serde_json::from_slice(line)?;
            if row.is_null() {
                source.counts.null_placeholders += 1;
                return Ok(());
            }
            ensure!(row.is_object(), "expected an object or null");
            source.counts.records += 1;
            if name == "project_members" {
                return count_member(&mut source, row, project, verify_owner);
            }
            let Some(r) = tracked else {
                source.counts.reason("relation_not_yet_audited");
                return Ok(());
            };
            let Some(scope) = row[r.scope].as_i64() else {
                source.counts.reason("missing_project_scope");
                return Ok(());
            };
            if scope != project
                || (matches!(name, "labels" | "milestones") && !row["group_id"].is_null())
                || (name == "labels" && row["type"] == "GroupLabel")
            {
                source.counts.reason("outside_source_project");
                return Ok(());
            }
            let key = if r.key == "tag" {
                row["tag"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
            } else {
                row[r.key]
                    .as_i64()
                    .filter(|n| *n > 0)
                    .map(|n| n.to_string())
            };
            match key {
                None => source.counts.reason("missing_source_key"),
                Some(value) => {
                    if !source.keys.insert(value) {
                        source.counts.reason("duplicate_source_key");
                    }
                }
            }
            Ok(())
        })
        .with_context(|| format!("read {name}"))?;
        relations.insert(name.to_owned(), source);
    }
    ensure!(
        !relations.is_empty(),
        "no NDJSON relations found in the supplied directory"
    );
    Ok(relations)
}

/// Record counts of export files that no importer accounts for.
fn untracked(relations: &BTreeMap<String, Source>) -> BTreeMap<String, usize> {
    relations
        .iter()
        .filter(|(name, _)| {
            *name != "project_members"
                && !strict::is_policy_file(name)
                && !TRACKED.iter().any(|relation| relation.name == *name)
        })
        .map(|(name, source)| (name.clone(), source.counts.records))
        .filter(|(_, records)| *records != 0)
        .collect()
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    // Reject a bad manifest or mapping before reading the export or the target.
    let manifest = options
        .manifest
        .as_deref()
        .map(|path| manifest::Manifest::read(path, options.source_project))
        .transpose()?;
    let projects = options
        .projects
        .as_deref()
        .map(crate::import_forks::ProjectMap::read)
        .transpose()?;
    let users = options
        .users
        .as_deref()
        .map(crate::import_members::mapping)
        .transpose()?;
    let verify_owner = users.is_some();
    let dir = options.source.clone();
    let policies = crate::import_project_policies::load(
        &dir,
        options.project_api.as_deref(),
        options.source_project,
    );
    let mut input =
        tokio::task::spawn_blocking(move || load(&dir, options.source_project, verify_owner))
            .await??;
    let mut tx = db.begin().await?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        .execute(&mut *tx)
        .await?;
    let target = if verify_owner {
        "SELECT p.id,n.personal_owner FROM forge_projects p
         LEFT JOIN namespaces n ON n.id=p.namespace_id AND n.kind='user' AND n.full_path=p.owner
         WHERE p.owner=$1 AND p.name=$2 AND p.ready"
    } else {
        "SELECT id,NULL::text FROM forge_projects WHERE owner=$1 AND name=$2 AND ready"
    };
    let (project, personal_owner): (uuid::Uuid, Option<String>) = sqlx::query_as(target)
        .bind(&options.owner)
        .bind(&options.name)
        .fetch_optional(&mut *tx)
        .await?
        .context("ready target project not found")?;
    if let Some(source) = input.get_mut("project_members") {
        audit_members(&mut tx, source, project, options.source_project).await?;
        if let Some(users) = &users {
            audit_owner(source, users, personal_owner.as_deref());
        }
    }
    for r in &TRACKED {
        let Some(source) = input.get_mut(r.name) else {
            continue;
        };
        if source.keys.is_empty() {
            continue;
        }
        let query = format!(
            "SELECT {key}::text, {dest} IS NOT NULL FROM {table} WHERE target_project=$1 AND source_project=$2",
            key = r.source_column,
            dest = r.target_column,
            table = r.table
        );
        let receipts: Vec<(String, bool)> = sqlx::query_as(&query)
            .bind(project)
            .bind(options.source_project)
            .fetch_all(&mut *tx)
            .await?;
        for (key, exists) in receipts {
            if source.keys.remove(&key) {
                if exists {
                    source.counts.imported_present += 1;
                } else {
                    source.counts.reason("imported_target_deleted");
                }
            }
        }
        if !source.keys.is_empty() {
            source
                .counts
                .reasons
                .insert("no_import_receipt", source.keys.len());
        }
    }
    let policy_report = match policies {
        Ok(fields) => {
            crate::import_project_policies::audit(&mut tx, project, options.source_project, &fields)
                .await?
        }
        Err(err) => serde_json::json!({"status":"invalid_source","reason":err.to_string()}),
    };
    let reconciled = match (&manifest, options.users.as_deref()) {
        (Some(manifest), Some(users)) => {
            let source = strict::Source {
                directory: &options.source,
                project: options.source_project,
                users,
                projects: projects.as_ref(),
                external_diffs: options.external_diffs.as_deref(),
                version_inventory: manifest
                    .includes(crate::import_outcomes::Object::MergeRequestDiffVersions),
            };
            let mut ledger = source.reconcile(&mut tx, project).await?;
            strict::policies(&policy_report, &mut ledger);
            let verdict = strict::judge(manifest, &ledger, &untracked(&input))?;
            Some((ledger, verdict))
        }
        _ => None,
    };
    tx.commit().await?;
    let relations: BTreeMap<_, _> = input
        .into_iter()
        .map(|(name, src)| (name, src.counts))
        .collect();
    let absent: Vec<_> = TRACKED
        .iter()
        .map(|r| r.name)
        .chain(["project_members"])
        .filter(|name| !relations.contains_key(*name))
        .collect();
    let mut report = serde_json::json!({"format_version":1,"scope":"top-level project NDJSON records","source_project":options.source_project,
       "target":format!("{}/{}",options.owner,options.name),"relations":relations,"project_policies":policy_report,"tracked_relations_absent_from_export":absent});
    let mut problems = 0;
    if let Some((mut ledger, verdict)) = reconciled {
        if let Some(path) = &options.details {
            strict::write_details(path, &mut ledger)?;
        }
        report["reconciliation"] = verdict.report;
        problems = verdict.problems;
    }
    println!("{}", serde_json::to_string_pretty(&report)?);
    ensure!(
        problems == 0,
        "the target is not an explained copy of the source: {problems} problems in the reconciliation report"
    );
    Ok(())
}
