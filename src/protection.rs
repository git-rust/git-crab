pub mod branches;
pub mod import;
pub mod import_deploy_rules;
pub mod tags;

use crate::{
    App,
    access::{Permission, WebError, WebResult, internal},
    repository::Repo,
};
use anyhow::{Result, ensure};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use regex::bytes::RegexSetBuilder;
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    fs,
    io::{self, BufRead, Write},
    os::unix::fs::PermissionsExt,
    path::{Path as FsPath, PathBuf},
};
use tempfile::NamedTempFile;

const HOOKS: &str = ".forge-hooks";

pub fn install_hooks(storage: &FsPath) -> Result<()> {
    let directory = storage.join(HOOKS);
    fs::create_dir_all(&directory)?;
    for name in ["pre-receive", "reference-transaction", "post-receive"] {
        let mut hook = NamedTempFile::new_in(&directory)?;
        writeln!(
            hook,
            "#!/bin/sh\nexec \"${{FORGE_EXECUTABLE:?}}\" internal-{name} \"$@\""
        )?;
        hook.as_file()
            .set_permissions(fs::Permissions::from_mode(0o700))?;
        hook.persist(directory.join(name))?;
    }
    Ok(())
}

pub fn hook_path(storage: &FsPath) -> PathBuf {
    storage.join(HOOKS)
}

fn read_policy<T: serde::de::DeserializeOwned + Default>(
    repo: &FsPath,
    filename: &str,
) -> Result<T> {
    match fs::File::open(repo.join(filename)) {
        Ok(file) => Ok(serde_json::from_reader(file)?),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(T::default()),
        Err(error) => Err(error.into()),
    }
}

pub(crate) fn compile_patterns<'a>(
    rules: impl IntoIterator<Item = &'a String>,
) -> Result<regex::bytes::RegexSet> {
    let patterns = rules.into_iter().map(|rule| {
        let parts: Vec<_> = rule.split('*').map(regex::escape).collect();
        format!(r"\A{}\z", parts.join(".*"))
    });
    Ok(RegexSetBuilder::new(patterns).unicode(false).build()?)
}

fn save_policy(
    repo: &FsPath,
    dir: &fs::File,
    filename: &str,
    rules: &impl Serialize,
) -> WebResult<()> {
    let mut temp = NamedTempFile::new_in(repo).map_err(internal)?;
    serde_json::to_writer(&mut temp, rules).map_err(internal)?;
    temp.as_file().sync_all().map_err(internal)?;
    temp.persist(repo.join(filename)).map_err(internal)?;
    dir.sync_all().map_err(internal)
}

// Caller holds the shared repository policy lock until Git publishes the transaction.
pub fn may_remove_source(repo: &FsPath, branch: &str) -> Result<bool> {
    let head = fs::read(repo.join("HEAD"))?;
    let reference = format!("refs/heads/{branch}");
    let protected = branches::Policy::load(repo)?;
    Ok(!protected.pending_default
        && head.strip_prefix(b"ref: ").map(<[u8]>::trim_ascii_end) != Some(reference.as_bytes())
        && !protected.matches(branch.as_bytes()))
}

fn can_delete_protected_ref(level: u8, api_ref_update: bool) -> bool {
    api_ref_update && level >= Permission::Maintain.level()
}

pub fn pre_receive() -> Result<()> {
    // receive-pack runs push hooks in GIT_DIR. Invalid or unreadable policy fails the push.
    let authority = crate::push_access::authority()?;
    // The parent now holds the publication gate until receive-pack exits.
    crate::v4::rebase::verify_target()?;
    let deploy = authority.is_deploy();
    let api_ref_update = std::env::var("FORGE_API_REF_UPDATE").as_deref() == Ok("1");
    let repo = FsPath::new(".");
    ensure!(
        !crate::default_branch::awaiting_repair(repo)?,
        "default branch update awaits recovery"
    );
    let protected = branches::Policy::load(repo)?;
    let tags = tags::Policy::load(repo)?;
    let head = fs::read(repo.join("HEAD"))?;
    let default_ref = head.strip_prefix(b"ref: ").map(<[u8]>::trim_ascii_end);
    let mut tips = tempfile::tempfile()?;
    let mut pairs = tempfile::tempfile()?;
    for line in io::stdin().lock().split(b'\n') {
        let line = line?;
        let mut fields = line.split(|b| *b == b' ');
        let (Some(old), Some(new), Some(reference), None) =
            (fields.next(), fields.next(), fields.next(), fields.next())
        else {
            anyhow::bail!("invalid Git ref update");
        };
        ensure!(
            matches!(new.len(), 40 | 64) && new.iter().all(u8::is_ascii_hexdigit),
            "invalid updated object ID"
        );
        if !new.iter().all(|b| *b == b'0') {
            tips.write_all(new)?;
            tips.write_all(b"\n")?;
        }
        if let Some(tag) = reference.strip_prefix(b"refs/tags/") {
            ensure!(
                !(deploy && tags.matches(tag)),
                "deploy key cannot update a protected tag"
            );
            tags.check(tag, old, new, default_ref, authority.level, api_ref_update)?;
        }
        if let Some(branch) = reference.strip_prefix(b"refs/heads/") {
            if protected.pending_default {
                ensure!(
                    new.iter().any(|b| *b != b'0'),
                    "a branch cannot be deleted while the initial default is being installed"
                );
                ensure!(
                    authority.level >= Permission::Maintain.level(),
                    "the initial branch must be created by a Maintainer"
                );
            }
            if old.iter().any(|b| *b != b'0') && new.iter().any(|b| *b != b'0') {
                ensure!(
                    old.len() == new.len() && old.iter().all(u8::is_ascii_hexdigit),
                    "invalid previous object ID"
                );
                pairs.write_all(new)?;
                pairs.write_all(b" ")?;
                pairs.write_all(old)?;
                pairs.write_all(b"\n")?;
            }
            ensure!(
                !(Some(reference) == default_ref && new.iter().all(|b| *b == b'0')),
                "the default branch cannot be deleted"
            );
            protected.check(branch, old, new, &authority, api_ref_update)?;
        }
    }
    crate::lfs::locks::check_push(repo, tips.try_clone()?, pairs, deploy)?;
    crate::lfs::pointers::check(repo, tips)?;
    crate::push_events::publication::capture_options()
}

#[derive(Serialize)]
pub struct Settings {
    patterns: BTreeSet<String>,
    can_manage: bool,
}

pub async fn settings(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
) -> WebResult<Json<Settings>> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Read).await?;
    let patterns = branches::list(&repo).await?.into_keys().collect();
    Ok(Json(Settings {
        patterns,
        can_manage: repo.permission >= Permission::Maintain,
    }))
}

#[derive(Deserialize)]
pub struct Rule {
    pattern: String,
}

fn pattern_probe(prefix: &str, pattern: &str) -> Option<String> {
    if pattern.is_empty() || pattern.len() > 255 || pattern.contains('\0') {
        return None;
    }
    Some(format!("{prefix}{}", pattern.replace('*', "x")))
}

async fn validate_pattern(repo: &Repo, prefix: &str, pattern: &str) -> WebResult<()> {
    let probe = pattern_probe(prefix, pattern).ok_or(WebError(
        StatusCode::BAD_REQUEST,
        "Invalid protection pattern",
    ))?;
    if repo
        .output(&["check-ref-format", &probe], 64)
        .await?
        .is_none()
    {
        return Err(WebError(
            StatusCode::BAD_REQUEST,
            "Invalid protection pattern",
        ));
    }
    Ok(())
}

async fn change(
    app: App,
    owner: String,
    project: String,
    headers: HeaderMap,
    rule: Rule,
    enable: bool,
) -> WebResult<StatusCode> {
    let repo = Repo::access(&app, &headers, &owner, &project, Permission::Maintain).await?;
    let action = if enable {
        branches::Change::Ensure
    } else {
        branches::Change::Remove {
            require_existing: false,
        }
    };
    branches::change(&repo, rule.pattern, action).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub async fn add(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
    Json(rule): Json<Rule>,
) -> WebResult<StatusCode> {
    change(app, owner, project, headers, rule, true).await
}
pub async fn remove(
    State(app): State<App>,
    Path((owner, project)): Path<(String, String)>,
    headers: HeaderMap,
    Json(rule): Json<Rule>,
) -> WebResult<StatusCode> {
    change(app, owner, project, headers, rule, false).await
}
