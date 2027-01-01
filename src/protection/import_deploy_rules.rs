use super::{branches, compile_patterns, pattern_probe};
use crate::{import_export, projects::git};
use anyhow::{Context, Result, ensure};
use data_encoding::HEXLOWER;
use serde::{Deserialize, Deserializer, de::DeserializeOwned};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
};
use uuid::Uuid;

#[derive(clap::Args)]
pub struct ProtectedBranchOptions {
    #[command(flatten)]
    target: import_export::Options,
    #[arg(long)]
    source_instance: String,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    /// Verify the applied policy and its active grants without changing either.
    #[arg(long)]
    verify_target: bool,
}

impl ProtectedBranchOptions {
    pub fn read_only(&self) -> bool {
        self.verify_target
    }
}

fn nullable<'de, D: Deserializer<'de>, T: DeserializeOwned>(
    deserializer: D,
) -> std::result::Result<Option<T>, D::Error> {
    Option::deserialize(deserializer)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Level {
    id: i64,
    protected_branch_id: i64,
    access_level: u8,
    #[serde(deserialize_with = "nullable")]
    user_id: Option<i64>,
    #[serde(deserialize_with = "nullable")]
    group_id: Option<i64>,
    #[serde(deserialize_with = "nullable")]
    deploy_key_id: Option<i64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Branch {
    project_id: i64,
    id: i64,
    name: String,
    #[serde(rename = "created_at")]
    _created_at: Option<String>,
    #[serde(rename = "updated_at")]
    _updated_at: Option<String>,
    code_owner_approval_required: bool,
    allow_force_push: bool,
    push_access_levels: Vec<Level>,
    merge_access_levels: Vec<Level>,
    unprotect_access_levels: Vec<serde_json::Value>,
}

fn levels(rows: Vec<Level>, branch: i64, push: bool) -> Result<(u8, BTreeSet<i64>)> {
    let mut role = None;
    let mut keys = BTreeSet::new();
    let mut ids = BTreeSet::new();
    for row in rows {
        ensure!(
            row.id > 0 && ids.insert(row.id) && row.protected_branch_id == branch,
            "invalid, duplicate or differently scoped branch access entry"
        );
        ensure!(
            row.user_id.is_none() && row.group_id.is_none(),
            "user or group branch access requires manual migration"
        );
        if let Some(key) = row.deploy_key_id {
            ensure!(
                push && row.access_level == 40 && key > 0 && keys.insert(key),
                "unsupported or duplicate deploy-key access entry"
            );
        } else {
            ensure!(
                matches!(row.access_level, 0 | 30 | 40),
                "unsupported branch access level"
            );
            if row.access_level > 0 {
                role = Some(role.unwrap_or(u8::MAX).min(row.access_level));
            }
        }
    }
    Ok((role.unwrap_or(0), keys))
}

struct Snapshot {
    source_sha256: String,
    baseline: branches::Rules,
    keys: BTreeMap<String, BTreeSet<i64>>,
}

impl Snapshot {
    async fn read(options: &import_export::Options) -> Result<Self> {
        let mut baseline = branches::Rules::new();
        let mut keys = BTreeMap::new();
        let mut ids = BTreeSet::new();
        let mut hash = Sha256::new();
        hash.update(b"forge:source-deploy-branch-rules:v1\0");
        import_export::read_rows(&options.source, |line, _| {
            let branch: Branch = serde_json::from_slice(line)?;
            ensure!(
                branch.project_id == options.source_project,
                "unexpected source project"
            );
            ensure!(
                branch.id > 0
                    && ids.insert(branch.id)
                    && baseline.len() < 256
                    && !baseline.contains_key(&branch.name),
                "invalid, duplicate or too many protected branches"
            );
            ensure!(
                !branch.code_owner_approval_required && branch.unprotect_access_levels.is_empty(),
                "code-owner approvals or custom unprotect rules require manual migration"
            );
            let (push_access_level, deploy_keys) =
                levels(branch.push_access_levels, branch.id, true)?;
            let (merge_access_level, _) = levels(branch.merge_access_levels, branch.id, false)?;
            if !deploy_keys.is_empty() {
                keys.insert(branch.name.clone(), deploy_keys);
            }
            baseline.insert(
                branch.name,
                branches::Access {
                    push_access_level,
                    merge_access_level,
                    allow_force_push: branch.allow_force_push,
                    deploy_key_ids: BTreeSet::new(),
                },
            );
            hash.update((line.len() as u64).to_be_bytes());
            hash.update(line);
            Ok(())
        })?;
        ensure!(
            !keys.is_empty(),
            "source snapshot contains no protected-branch deploy-key exceptions"
        );
        for name in baseline.keys() {
            let probe = pattern_probe("refs/heads/", name).context("invalid branch pattern")?;
            ensure!(
                git()
                    .args(["check-ref-format", &probe])
                    .output()
                    .await?
                    .status
                    .success(),
                "invalid branch pattern"
            );
        }
        compile_patterns(baseline.keys())?;
        Ok(Self {
            source_sha256: HEXLOWER.encode(&hash.finalize()),
            baseline,
            keys,
        })
    }

    async fn resolve(
        &self,
        db: &mut PgConnection,
        options: &ProtectedBranchOptions,
        target: Uuid,
    ) -> Result<branches::Rules> {
        let ids = self
            .keys
            .values()
            .flatten()
            .copied()
            .collect::<BTreeSet<_>>();
        let source_ids = ids.iter().copied().collect::<Vec<_>>();
        let resolved: BTreeMap<i64, i64> = sqlx::query_as::<_, (i64, i64)>(
            "SELECT receipt.source_key,k.api_id
             FROM gitlab_deploy_key_import_projects AS project
             JOIN gitlab_deploy_key_grant_imports AS grant_row USING (source_instance,source_project)
             JOIN gitlab_deploy_key_imports AS receipt USING (source_instance,source_key)
             JOIN ssh_keys AS k ON k.id=receipt.key_id AND k.deploy
             JOIN project_deploy_keys AS live ON live.project_id=project.target_project AND live.key_id=k.id
             WHERE project.target_project=$1 AND project.source_instance=$2 AND project.source_project=$3
               AND receipt.source_key=ANY($4) AND grant_row.can_push AND live.can_push
               AND k.fingerprint=receipt.fingerprint AND k.username=receipt.owner_username
               AND (k.expires_at IS NULL OR k.expires_at>clock_timestamp())
               AND EXISTS(SELECT FROM project_access a WHERE a.id=project.target_project AND a.actor=k.username)",
        )
        .bind(target)
        .bind(&options.source_instance)
        .bind(options.target.source_project)
        .bind(&source_ids)
        .fetch_all(db)
        .await?
        .into_iter()
        .collect();
        ensure!(
            resolved.len() == ids.len(),
            "a source deploy key has no active writable grant on this target project"
        );
        let mut rules = self.baseline.clone();
        for (branch, keys) in &self.keys {
            rules
                .get_mut(branch)
                .context("missing baseline branch")?
                .deploy_key_ids = keys.iter().map(|id| resolved[id]).collect();
        }
        Ok(rules)
    }
}

pub async fn run(db: &PgPool, options: ProtectedBranchOptions) -> Result<()> {
    import_export::validate_source_instance(&options.source_instance)?;
    let snapshot = Snapshot::read(&options.target).await?;
    let mut tx = db.begin().await?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        .execute(&mut *tx)
        .await?;
    let project: Uuid = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE owner=$1 AND name=$2 AND ready
          AND NOT archived AND deletion_marked_at IS NULL",
    )
    .bind(&options.target.owner)
    .bind(&options.target.name)
    .fetch_optional(&mut *tx)
    .await?
    .context("ready writable target project not found")?;
    let repo = options.repos.join(format!("{project}.git"));
    let dir = crate::backup::lock_storage(&repo)?;
    ensure!(
        repo.join(branches::FILE).is_file(),
        "explicit baseline branch protection is required"
    );
    let (current, prior) = branches::load_with_receipt(&repo)?;
    let final_rules = snapshot.resolve(&mut tx, &options, project).await?;
    let receipt = branches::ImportReceipt {
        source_instance: options.source_instance,
        source_project: options.target.source_project,
        target_project: project,
        source_sha256: snapshot.source_sha256,
        baseline_sha256: branches::rules_sha256(&snapshot.baseline)?,
        final_sha256: branches::rules_sha256(&final_rules)?,
    };
    let report = |action| {
        serde_json::json!({
            "action": action,
            "baseline_sha256": receipt.baseline_sha256,
            "final_sha256": receipt.final_sha256,
        })
    };
    let outcome = if let Some(prior) = prior {
        ensure!(
            prior == receipt,
            "protected-branch import differs from its receipt"
        );
        ensure!(
            current == final_rules,
            "imported branch protection was changed locally"
        );
        report(if options.verify_target {
            "verified"
        } else {
            "matched"
        })
    } else {
        ensure!(!options.verify_target, "no protected-branch import receipt");
        ensure!(
            current == snapshot.baseline,
            "target branch protection differs from the source baseline"
        );
        let outcome = report("imported");
        branches::save_with_receipt(&repo, &dir, final_rules, Some(receipt))
            .map_err(|error| anyhow::anyhow!(error.1))?;
        outcome
    };
    tx.commit().await?;
    println!("{outcome}");
    Ok(())
}
