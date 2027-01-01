use super::{compile_patterns, read_policy, save_policy, validate_pattern};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    push_access::Authority,
    repository::Repo,
};
use anyhow::{Result, ensure};
use axum::http::StatusCode;
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    path::Path,
    process::{Command, Stdio},
};

pub(super) const FILE: &str = "forge-protected-branches.json";
const INITIAL_DEFAULT: &str = "forge-initial-default-protection";

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Access {
    pub push_access_level: u8,
    pub merge_access_level: u8,
    pub allow_force_push: bool,
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    pub deploy_key_ids: BTreeSet<i64>,
}

impl Access {
    pub fn legacy() -> Self {
        Self {
            push_access_level: 0,
            merge_access_level: 40,
            allow_force_push: false,
            deploy_key_ids: BTreeSet::new(),
        }
    }
    pub fn valid(&self) -> bool {
        matches!(self.push_access_level, 0 | 30 | 40)
            && matches!(self.merge_access_level, 0 | 30 | 40)
            && self.deploy_key_ids.iter().all(|id| *id > 0)
    }
}

pub type Rules = BTreeMap<String, Access>;
#[derive(Clone, PartialEq, Eq, Deserialize, Serialize)]
pub(super) struct ImportReceipt {
    pub source_instance: String,
    pub source_project: i64,
    pub target_project: uuid::Uuid,
    pub source_sha256: String,
    pub baseline_sha256: String,
    pub final_sha256: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Imported {
    rules: Rules,
    import_receipt: ImportReceipt,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Stored {
    Imported(Imported),
    Rules(Rules),
    Legacy(BTreeSet<String>),
}
impl Default for Stored {
    fn default() -> Self {
        Self::Rules(Rules::new())
    }
}

pub(super) fn load_with_receipt(repo: &Path) -> Result<(Rules, Option<ImportReceipt>)> {
    let (rules, receipt) = match read_policy(repo, FILE)? {
        Stored::Legacy(names) => (
            names
                .into_iter()
                .map(|name| (name, Access::legacy()))
                .collect(),
            None,
        ),
        Stored::Rules(rules) => (rules, None),
        Stored::Imported(imported) => (imported.rules, Some(imported.import_receipt)),
    };
    ensure!(
        rules.values().all(Access::valid),
        "invalid branch access level"
    );
    Ok((rules, receipt))
}

pub(super) fn load_rules(repo: &Path) -> Result<Rules> {
    Ok(load_with_receipt(repo)?.0)
}

pub(super) fn rules_sha256(rules: &Rules) -> Result<String> {
    Ok(data_encoding::HEXLOWER.encode(&crate::import_export::fingerprint(rules)?))
}

pub(super) fn verify_import_baseline(
    repo: &Path,
    baseline: &Rules,
    project: Option<uuid::Uuid>,
    source_instance: Option<&str>,
    source_project: i64,
) -> Result<bool> {
    if !repo.join(FILE).is_file() {
        return Ok(false);
    }
    let (current, receipt) = load_with_receipt(repo)?;
    match receipt {
        Some(receipt) => Ok(Some(receipt.target_project) == project
            && source_instance.is_none_or(|instance| receipt.source_instance == instance)
            && receipt.source_project == source_project
            && receipt.baseline_sha256 == rules_sha256(baseline)?
            && receipt.final_sha256 == rules_sha256(&current)?),
        None => Ok(&current == baseline),
    }
}

pub(super) fn save_with_receipt(
    repo: &Path,
    dir: &File,
    rules: Rules,
    receipt: Option<ImportReceipt>,
) -> WebResult<()> {
    match receipt {
        Some(import_receipt) => save_policy(
            repo,
            dir,
            FILE,
            &Imported {
                rules,
                import_receipt,
            },
        ),
        None => save_policy(repo, dir, FILE, &rules),
    }
}

pub async fn list(repo: &Repo) -> WebResult<Rules> {
    let path = repo.path.clone();
    tokio::task::spawn_blocking(move || load_rules(&path))
        .await
        .map_err(internal)?
        .map_err(internal)
}

#[derive(Deserialize, Serialize)]
enum InitialDefault {
    Pending,
    Chosen(String),
    Installed(String),
}

pub(crate) fn initialize_default(repo: &Path, branch: Option<&str>) -> WebResult<()> {
    let dir = File::open(repo).map_err(internal)?;
    let Some(branch) = branch else {
        return save_policy(repo, &dir, INITIAL_DEFAULT, &InitialDefault::Pending);
    };
    protect_default(repo, &dir, branch)
}

pub(crate) fn pending_default(repo: &Path) -> Result<bool> {
    Ok(matches!(
        read_policy::<Option<InitialDefault>>(repo, INITIAL_DEFAULT)?,
        Some(InitialDefault::Pending | InitialDefault::Chosen(_))
    ))
}

pub(crate) fn choose_initial_default(repo: &Path) -> Result<Option<String>> {
    match read_policy::<Option<InitialDefault>>(repo, INITIAL_DEFAULT)? {
        None => Ok(None),
        Some(InitialDefault::Chosen(branch) | InitialDefault::Installed(branch)) => {
            Ok(Some(branch))
        }
        Some(InitialDefault::Pending) => {
            let Some(branch) = initial_branch(repo)? else {
                return Ok(None);
            };
            save_policy(
                repo,
                &File::open(repo)?,
                INITIAL_DEFAULT,
                &InitialDefault::Chosen(branch.clone()),
            )
            .map_err(|error| anyhow::anyhow!(error.1))?;
            Ok(Some(branch))
        }
    }
}

pub(crate) async fn finish_initial_default(app: &App, repo: &Repo) -> Result<Option<String>> {
    let read = || read_policy::<Option<InitialDefault>>(&repo.path, INITIAL_DEFAULT);
    match read()? {
        None | Some(InitialDefault::Pending) => return Ok(None),
        Some(InitialDefault::Installed(branch)) => return Ok(Some(branch)),
        Some(InitialDefault::Chosen(_)) => {}
    }
    let failure = |error: WebError| anyhow::anyhow!(error.1);
    let dir = crate::default_branch::lock(repo.path.clone())
        .await
        .map_err(failure)?;
    crate::default_branch::repair(&app.db, repo, &dir)
        .await
        .map_err(failure)?;
    let branch = match read()? {
        None | Some(InitialDefault::Pending) => return Ok(None),
        Some(InitialDefault::Installed(branch)) => return Ok(Some(branch)),
        Some(InitialDefault::Chosen(branch)) => branch,
    };
    protect_default(&repo.path, &dir, &branch).map_err(failure)?;
    let mut tx = app.db.begin().await?;
    sqlx::query("UPDATE forge_projects SET default_branch=$2 WHERE id=$1 AND ready")
        .bind(repo.id)
        .bind(&branch)
        .execute(&mut *tx)
        .await?;
    crate::default_branch::commit(
        app.db.clone(),
        tx,
        Repo::for_import(repo.id, repo.path.clone(), String::new()),
        dir.try_clone()?,
        branch.clone(),
    )
    .await
    .map_err(failure)?;
    save_policy(
        &repo.path,
        &dir,
        INITIAL_DEFAULT,
        &InitialDefault::Installed(branch.clone()),
    )
    .map_err(failure)?;
    Ok(Some(branch))
}

fn branch_exists(repo: &Path, branch: &str) -> Result<bool> {
    let status = crate::projects::git()
        .into_std()
        .arg("--git-dir")
        .arg(repo)
        .args([
            "show-ref",
            "--verify",
            "--quiet",
            "--",
            &format!("refs/heads/{branch}"),
        ])
        .status()?;
    match status.code() {
        Some(0) => Ok(true),
        Some(1) => Ok(false),
        _ => anyhow::bail!("could not inspect branch"),
    }
}

fn initial_branch(repo: &Path) -> Result<Option<String>> {
    let head = std::fs::read_to_string(repo.join("HEAD"))?;
    let configured = head.trim_ascii_end().strip_prefix("ref: refs/heads/");
    for candidate in configured.into_iter().chain(["main", "master"]) {
        if branch_exists(repo, candidate)? {
            return Ok(Some(candidate.to_owned()));
        }
    }
    let first = crate::projects::git()
        .into_std()
        .arg("--git-dir")
        .arg(repo)
        .args([
            "for-each-ref",
            "--sort=refname",
            "--count=1",
            "--format=%(refname:lstrip=2)",
            "refs/heads/",
        ])
        .output()?;
    ensure!(
        first.status.success() && first.stdout.len() <= 4096,
        "could not inspect first branch"
    );
    let first = std::str::from_utf8(&first.stdout)?.trim_ascii_end();
    Ok((!first.is_empty()).then(|| first.to_owned()))
}

fn protect_default(repo: &Path, dir: &File, branch: &str) -> WebResult<()> {
    let (mut rules, receipt) = load_with_receipt(repo).map_err(internal)?;
    if compile_patterns(rules.keys())
        .map_err(internal)?
        .is_match(branch.as_bytes())
    {
        return Ok(());
    }
    let rule = Access {
        push_access_level: Permission::Maintain.level(),
        ..Access::legacy()
    };
    rules.insert(branch.to_owned(), rule);
    save_with_receipt(repo, dir, rules, receipt)
}

pub struct Policy {
    patterns: regex::bytes::RegexSet,
    rules: Vec<Access>,
    pub(super) pending_default: bool,
}
impl Policy {
    pub fn load(repo: &Path) -> Result<Self> {
        // The initial rule is published before its marker stops restricting writes.
        let pending_default = pending_default(repo)?;
        let rules = load_rules(repo)?;
        Ok(Self {
            patterns: compile_patterns(rules.keys())?,
            rules: rules.into_values().collect(),
            pending_default,
        })
    }

    pub fn matches(&self, branch: &[u8]) -> bool {
        self.patterns.is_match(branch)
    }

    // GitLab reports explicit Developer rules separately from the caller's effective rights.
    pub fn developer_rules(&self, branch: &[u8]) -> (bool, bool) {
        let matched = self.patterns.matches(branch);
        let developer = Permission::Write.level();
        (
            matched
                .iter()
                .any(|i| self.rules[i].push_access_level == developer),
            matched
                .iter()
                .any(|i| self.rules[i].merge_access_level == developer),
        )
    }

    pub fn can_push(&self, branch: &[u8], level: u8) -> bool {
        if level < Permission::Write.level()
            || (self.pending_default && level < Permission::Maintain.level())
        {
            return false;
        }
        let matched = self.patterns.matches(branch);
        !matched.matched_any()
            || matched
                .iter()
                .any(|i| permits(self.rules[i].push_access_level, level))
    }
    pub(crate) fn can_rebase(&self, branch: &[u8], permission: Permission) -> bool {
        self.can_push(branch, permission.level())
            && (!self.matches(branch)
                || self
                    .patterns
                    .matches(branch)
                    .iter()
                    .any(|i| self.rules[i].allow_force_push))
    }
    pub fn can_merge(&self, branch: &[u8], permission: Permission) -> bool {
        if self.pending_default && permission < Permission::Maintain {
            return false;
        }
        let matched = self.patterns.matches(branch);
        if !matched.matched_any() {
            return permission >= Permission::Write;
        }
        matched.iter().any(|i| {
            permits(self.rules[i].merge_access_level, permission.level())
                || permits(self.rules[i].push_access_level, permission.level())
        })
    }

    fn contains_protected_commit(&self, sha: &[u8]) -> Result<bool> {
        let output = Command::new("git")
            .args([
                "for-each-ref",
                "--format=%(refname:strip=2)",
                "--contains",
                std::str::from_utf8(sha)?,
                "refs/heads/",
            ])
            .output()?;
        ensure!(
            output.status.success(),
            "could not inspect protected branch ancestry"
        );
        Ok(output
            .stdout
            .split(|byte| *byte == b'\n')
            .any(|name| !name.is_empty() && self.matches(name)))
    }

    pub(super) fn check(
        &self,
        branch: &[u8],
        old: &[u8],
        new: &[u8],
        authority: &Authority,
        api_ref_update: bool,
    ) -> Result<()> {
        let matched = self.patterns.matches(branch);
        if !matched.matched_any() {
            return Ok(());
        }
        if new.iter().all(|b| *b == b'0') {
            ensure!(
                super::can_delete_protected_ref(authority.level, api_ref_update),
                "protected branch deletion requires maintainer access and the web API"
            );
            return Ok(());
        }
        let permits_push = |index: usize| {
            let rule = &self.rules[index];
            permits(rule.push_access_level, authority.level)
                || !rule.deploy_key_ids.is_disjoint(&authority.deploy_keys)
        };
        let creation = old.iter().all(|b| *b == b'0');
        ensure!(
            matched.iter().any(permits_push)
                || (creation
                    && api_ref_update
                    && matched
                        .iter()
                        .any(|i| permits(self.rules[i].merge_access_level, authority.level))
                    && self.contains_protected_commit(new)?),
            "protected branch requires a merge request"
        );
        let allow_force = matched
            .iter()
            .any(|i| self.rules[i].allow_force_push && (!authority.is_deploy() || permits_push(i)));
        if creation || allow_force {
            return Ok(());
        }
        // Preserve receive-pack's quarantine so newly pushed commits can be examined.
        let result = Command::new("git")
            .args([
                "merge-base",
                "--is-ancestor",
                std::str::from_utf8(old)?,
                std::str::from_utf8(new)?,
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .status()?;
        ensure!(
            result.success(),
            "force push to a protected branch is disabled"
        );
        Ok(())
    }
}

fn permits(required: u8, level: u8) -> bool {
    required != 0 && level >= required
}

/// REST adds individual grants. CE branch rule forms submit the selected set,
/// including existing grants. A role-only edit leaves the key list unchanged.
pub enum DeployKeys {
    Add(BTreeSet<i64>),
    Selected(BTreeSet<i64>),
}

pub enum Change {
    Ensure,
    LegacyProtect {
        developers_can_push: Option<bool>,
        developers_can_merge: Option<bool>,
    },
    LegacyUnprotect,
    Create(Access),
    Remove {
        require_existing: bool,
    },
    Edit {
        push: Option<u8>,
        merge: Option<u8>,
        force: Option<bool>,
        keys: DeployKeys,
        target: Option<String>,
    },
}
pub async fn change(repo: &Repo, pattern: String, change: Change) -> WebResult<Option<Access>> {
    if repo.permission < Permission::Maintain {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "Maintainer access required",
        ));
    }
    validate_pattern(repo, "refs/heads/", &pattern).await?;
    if let Change::Edit {
        target: Some(target),
        ..
    } = &change
    {
        validate_pattern(repo, "refs/heads/", target).await?;
    }
    let path = repo.path.clone();
    tokio::task::spawn_blocking(move || {
        let dir = File::open(&path).map_err(internal)?;
        dir.lock().map_err(internal)?;
        // Unlike the rule API, the legacy routes target a real, literal branch.
        // Check under the same lock that excludes ref deletion through receive-pack.
        if matches!(
            change,
            Change::LegacyProtect { .. } | Change::LegacyUnprotect
        ) && !branch_exists(&path, &pattern).map_err(internal)?
        {
            return Err(WebError(StatusCode::NOT_FOUND, "404 Branch Not Found"));
        }
        let (mut rules, receipt) = load_with_receipt(&path).map_err(internal)?;
        let existing = rules.get(&pattern).cloned();
        let mut pattern = pattern;
        let value = match change {
            Change::Ensure if existing.is_some() => return Ok(existing),
            Change::Ensure => Some(Access::legacy()),
            Change::LegacyProtect {
                developers_can_push,
                developers_can_merge,
            } => {
                let mut access = existing.unwrap_or_else(|| Access {
                    push_access_level: 40,
                    ..Access::legacy()
                });
                // CE replaces only the access levels named in the legacy request.
                if let Some(allow) = developers_can_push {
                    access.push_access_level = if allow { 30 } else { 40 };
                    access.deploy_key_ids.clear();
                }
                if let Some(allow) = developers_can_merge {
                    access.merge_access_level = if allow { 30 } else { 40 };
                }
                Some(access)
            }
            Change::LegacyUnprotect if existing.is_none() => return Ok(None),
            Change::LegacyUnprotect => None,
            Change::Create(rule) => {
                if existing.is_some() {
                    return Err(WebError(
                        StatusCode::CONFLICT,
                        "Branch protection rule already exists",
                    ));
                }
                if !rule.valid() {
                    return Err(WebError(
                        StatusCode::BAD_REQUEST,
                        "Supported branch access levels are 0, 30 and 40",
                    ));
                }
                Some(rule)
            }
            Change::Edit {
                push,
                merge,
                force,
                keys,
                target,
            } => {
                let mut access = existing.ok_or_else(missing)?;
                if let Some(target) = target.filter(|name| name != &pattern) {
                    if rules.contains_key(&target) {
                        return Err(WebError(
                            StatusCode::CONFLICT,
                            "Branch protection rule already exists",
                        ));
                    }
                    rules.remove(&pattern);
                    pattern = target;
                }
                match keys {
                    DeployKeys::Add(ids) => {
                        if !access.deploy_key_ids.is_disjoint(&ids) {
                            return Err(WebError(
                                StatusCode::UNPROCESSABLE_ENTITY,
                                "Push access levels deploy key has already been taken",
                            ));
                        }
                        access.deploy_key_ids.extend(ids);
                    }
                    DeployKeys::Selected(ids) => access.deploy_key_ids = ids,
                }
                if let Some(level) = push {
                    access.push_access_level = level;
                }
                if let Some(level) = merge {
                    access.merge_access_level = level;
                }
                if let Some(allow) = force {
                    access.allow_force_push = allow;
                }
                if !access.valid() {
                    return Err(WebError(
                        StatusCode::BAD_REQUEST,
                        "Supported branch access levels are 0, 30 and 40",
                    ));
                }
                Some(access)
            }
            Change::Remove { require_existing } => {
                if existing.is_none() {
                    return if require_existing {
                        Err(missing())
                    } else {
                        Ok(None)
                    };
                }
                None
            }
        };
        if let Some(rule) = &value {
            rules.insert(pattern, rule.clone());
        } else {
            rules.remove(&pattern);
        }
        if rules.len() > 256 {
            return Err(WebError(
                StatusCode::CONFLICT,
                "At most 256 protection rules per project",
            ));
        }
        save_with_receipt(&path, &dir, rules, receipt)?;
        Ok(value)
    })
    .await
    .map_err(internal)?
}
