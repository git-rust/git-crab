use super::{PENDING, Push, retained_head, webhook::RefChange};
use crate::{projects::git, protection, reviews::push_options::Options};
use anyhow::{Context, Result, ensure};
use chrono::Utc;
use data_encoding::HEXLOWER;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    io::{self, BufRead, Seek},
    os::fd::FromRawFd,
    path::{Path, PathBuf},
};
use uuid::Uuid;

const PREPARED: &str = "prepared";
const SKIP_OPTIONS: &str = "skip-options";
const WEBHOOK_BATCH: &str = "webhook-batch.json";
const MAX_HOOK_REFS_PER_ACTION: usize = 3;
const ZERO: &str = "0000000000000000000000000000000000000000";
pub(crate) const METADATA_FD: &str = "FORGE_PUSH_METADATA_FD";

#[derive(Serialize, Deserialize)]
struct Metadata {
    merge_request: Option<Options>,
    skip_ci: bool,
}

fn metadata_file() -> Result<File> {
    let fd: i32 = std::env::var(METADATA_FD)?.parse()?;
    ensure!(fd >= 3, "invalid push metadata descriptor");
    // SAFETY: fcntl validates the descriptor and returns a fresh, owned descriptor.
    let copy = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if copy < 0 {
        return Err(io::Error::last_os_error().into());
    }
    let mut file = unsafe { File::from_raw_fd(copy) };
    file.rewind()?;
    Ok(file)
}

pub(crate) fn capture_options() -> Result<()> {
    let count = std::env::var("GIT_PUSH_OPTION_COUNT")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or_default();
    let mut values = Vec::new();
    if count > 256 {
        eprintln!("Too many Git push options; optional push actions were skipped");
    } else {
        values.extend(
            (0..count).filter_map(|index| std::env::var(format!("GIT_PUSH_OPTION_{index}")).ok()),
        );
    }
    let skip_ci = values.iter().any(|value| {
        let (key, _) = value.split_once('=').unwrap_or((value, ""));
        key.trim() == "ci.skip"
    });
    let merge_request = Options::parse(&values).unwrap_or_else(|message| {
        eprintln!("{message}");
        None
    });
    serde_json::to_writer(
        metadata_file()?,
        &Metadata {
            merge_request,
            skip_ci,
        },
    )?;
    Ok(())
}

pub(crate) fn gate(repo: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(repo.join("forge-ref-publication.lock"))
}

pub(crate) async fn lock(repo: PathBuf, gate: File) -> Result<File> {
    tokio::task::spawn_blocking(move || {
        gate.lock()?;
        reconcile(&repo)?;
        Ok(gate)
    })
    .await?
}

pub(crate) async fn recover(repo: &Path) -> Result<()> {
    if tokio::fs::try_exists(repo.join(PENDING).join(PREPARED)).await? {
        let _gate = lock(repo.to_owned(), gate(repo)?).await?;
    }
    Ok(())
}

fn object_id(value: &str) -> Result<Option<String>> {
    ensure!(
        value.len() == 40 && value.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid Git object"
    );
    Ok((value != ZERO).then(|| value.to_owned()))
}

fn resolve(repo: &Path, reference: &str) -> Result<Option<String>> {
    let result = git()
        .into_std()
        .current_dir(repo)
        .args([
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            reference,
        ])
        .output()?;
    match result.status.code() {
        Some(0) => object_id(std::str::from_utf8(&result.stdout)?.trim()),
        Some(1) => Ok(None),
        _ => anyhow::bail!("could not resolve Git ref {reference}"),
    }
}

fn exact_ref(repo: &Path, reference: &str) -> Result<Option<String>> {
    let result = git()
        .into_std()
        .current_dir(repo)
        .args(["show-ref", "--verify", "--hash", "--", reference])
        .output()?;
    if result.status.success() {
        return object_id(std::str::from_utf8(&result.stdout)?.trim());
    }
    // A loose parent ref makes an absent child look like an I/O error to show-ref.
    let result = git()
        .into_std()
        .current_dir(repo)
        .args([
            "for-each-ref",
            "--count=1",
            "--sort=refname",
            "--format=%(refname)%09%(objectname)",
            "--",
            reference,
        ])
        .output()?;
    ensure!(
        result.status.success() && result.stderr.is_empty(),
        "could not check Git ref {reference}"
    );
    let row = std::str::from_utf8(&result.stdout)?.trim_end();
    if let Some((name, oid)) = row.split_once('\t')
        && name == reference
    {
        return object_id(oid);
    }
    Ok(None)
}

fn write(path: &Path, directory: &Path, value: &impl Serialize) -> Result<()> {
    let tmp = tempfile::NamedTempFile::new_in(directory)?;
    serde_json::to_writer(tmp.as_file(), value)?;
    tmp.as_file().sync_all()?;
    tmp.persist(path)?;
    File::open(directory)?.sync_all()?;
    Ok(())
}

fn pin(repo: &Path, event: &Push, retain: bool) -> Result<()> {
    if !event.retained {
        return Ok(());
    }
    let reference = retained_head(event.id);
    let mut command = git().into_std();
    command
        .current_dir(repo)
        .args(["-c", "core.hooksPath=/dev/null", "update-ref"]);
    if retain {
        command.args([
            &reference,
            event.after.as_deref().context("missing pushed object")?,
        ]);
    } else {
        command.args(["-d", &reference]);
    }
    ensure!(
        command.status()?.success(),
        "could not update retained push ref"
    );
    Ok(())
}

pub(crate) fn prepare() -> Result<()> {
    let actor = std::env::var("FORGE_PUSH_USER")?;
    let metadata: Metadata = serde_json::from_reader(metadata_file()?)?;
    let repo = Path::new(".");
    let head = fs::read("HEAD")?;
    let head = head.strip_prefix(b"ref: ").map(<[u8]>::trim_ascii_end);
    let branches = protection::branches::Policy::load(repo)?;
    let tags = protection::tags::Policy::load(repo)?;
    let initial_pending = protection::branches::pending_default(repo)?;
    let pending = repo.join(PENDING);
    let prepared = pending.join(PREPARED);
    for line in io::stdin().lock().split(b'\n') {
        let line = line?;
        let Ok(line) = std::str::from_utf8(&line) else {
            continue;
        };
        let Some((old, rest)) = line.split_once(' ') else {
            continue;
        };
        let Some((new, reference)) = rest.split_once(' ') else {
            continue;
        };
        let (branch, tag) = if let Some(branch) = reference.strip_prefix("refs/heads/") {
            (branch, false)
        } else if let Some(tag) = reference.strip_prefix("refs/tags/") {
            (tag, true)
        } else {
            continue;
        };
        if old == new {
            continue;
        }
        let after = object_id(new)?;
        // Git may report the client's expected value before declining a stale CAS.
        let before = exact_ref(repo, reference)?;
        if before == after {
            continue;
        }
        let name = HEXLOWER.encode(&Sha256::digest(reference.as_bytes()));
        let path = prepared.join(name);
        if path.try_exists()? {
            let event: Push = serde_json::from_reader(File::open(path)?)?;
            ensure!(
                event.before == before && event.after == after,
                "conflicting prepared push ref"
            );
            continue;
        }
        let tag_commit = if tag {
            after
                .as_deref()
                .map(|oid| resolve(repo, &format!("{oid}^{{commit}}")))
                .transpose()?
                .flatten()
        } else {
            None
        };
        let event = Push {
            id: Uuid::new_v4(),
            actor: actor.clone(),
            at: Utc::now(),
            branch: branch.to_owned(),
            default: Some(reference.as_bytes()) == head,
            initial_pending,
            tag,
            tag_commit,
            protected: if tag {
                tags.matches(branch.as_bytes())
            } else {
                branches.matches(branch.as_bytes())
            },
            base: before.clone(),
            retained: after.is_some(),
            before,
            after,
            merge_request: if tag {
                None
            } else {
                metadata.merge_request.clone()
            },
            skip_ci: metadata.skip_ci,
            suppress_pipelines: std::env::var("FORGE_REBASE_SKIP_CI").as_deref() == Ok("1"),
            skip_ref_webhook: false,
            webhook_changes: None,
        };
        fs::create_dir_all(&prepared)?;
        write(&path, &prepared, &event)?;
        File::open(&pending)?.sync_all()?;
        File::open(repo)?.sync_all()?;
        pin(repo, &event, true)?;
    }
    Ok(())
}

pub(crate) fn after_receive() -> Result<()> {
    io::copy(&mut io::stdin().lock(), &mut io::sink())?;
    reconcile(Path::new("."))
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Action {
    Create,
    Update,
    Remove,
}

fn action(event: &Push) -> Action {
    match (&event.before, &event.after) {
        (None, _) => Action::Create,
        (_, Some(_)) => Action::Update,
        (_, None) => Action::Remove,
    }
}

#[derive(Serialize, Deserialize)]
struct WebhookBatch {
    changes: Vec<RefChange>,
    suppressed: BTreeSet<Uuid>,
    last_receipt: Uuid,
}

fn webhook_batch(
    prepared: &Path,
    receipts: &[(PathBuf, Push, bool)],
) -> Result<Option<WebhookBatch>> {
    let path = prepared.join(WEBHOOK_BATCH);
    if path.try_exists()? {
        return Ok(Some(serde_json::from_reader(File::open(path)?)?));
    }
    let committed: Vec<_> = receipts
        .iter()
        .filter_map(|(_, event, committed)| committed.then_some(event))
        .collect();
    let Some(last) = committed.last() else {
        return Ok(None);
    };
    let mut groups = BTreeMap::new();
    for event in &committed {
        *groups.entry((event.tag, action(event))).or_insert(0) += 1;
    }
    let batch = WebhookBatch {
        changes: committed
            .iter()
            .map(|event| RefChange::from(*event))
            .collect(),
        suppressed: committed
            .iter()
            .filter(|event| groups[&(event.tag, action(event))] > MAX_HOOK_REFS_PER_ACTION)
            .map(|event| event.id)
            .collect(),
        last_receipt: last.id,
    };
    if committed.len() > 1 {
        // Write the whole batch before removing any prepared ref. Recovery can
        // otherwise mistake the remaining subset for the entire Git operation.
        write(&path, prepared, &batch)?;
    }
    Ok(Some(batch))
}

// Every visible ref writer holds the same gate, including after the server process exits.
fn reconcile(repo: &Path) -> Result<()> {
    let pending = repo.join(PENDING);
    let prepared = pending.join(PREPARED);
    let entries = match fs::read_dir(&prepared) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    let mut receipts = Vec::new();
    for entry in entries {
        let entry = entry?;
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        if name.len() != 64 || !name.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            continue;
        }
        let path = entry.path();
        let event: Push = serde_json::from_reader(File::open(&path)?)?;
        let prefix = if event.tag {
            "refs/tags/"
        } else {
            "refs/heads/"
        };
        let reference = format!("{prefix}{}", event.branch);
        let current = exact_ref(repo, &reference)?;
        let committed = current == event.after;
        ensure!(
            committed || current == event.before,
            "prepared push ref {reference} changed before recovery"
        );
        receipts.push((path, event, committed));
    }
    receipts.sort_unstable_by_key(|(_, event, _)| (event.at, event.id));
    let mut webhook_batch = webhook_batch(&prepared, &receipts)?;
    let options = prepared.join(SKIP_OPTIONS);
    let skip_options = if receipts.iter().filter(|(_, _, yes)| *yes).take(11).count() > 10 {
        File::create(&options)?.sync_all()?;
        File::open(&prepared)?.sync_all()?;
        eprintln!("Merge request push options support up to ten ref updates per push");
        true
    } else {
        options.try_exists()?
    };
    let initializes_default = receipts.iter().any(|(_, event, committed)| {
        *committed && event.initial_pending && !event.tag && event.before.is_none()
    });
    let initial_default = if initializes_default {
        protection::branches::choose_initial_default(repo)?
    } else {
        None
    };
    let head = if let Some(branch) = &initial_default {
        exact_ref(repo, &format!("refs/heads/{branch}"))?
    } else {
        resolve(repo, "HEAD")?
    };
    for (path, mut event, committed) in receipts {
        if committed {
            if let Some(batch) = &mut webhook_batch {
                event.skip_ref_webhook = batch.suppressed.contains(&event.id);
                if event.id == batch.last_receipt {
                    event.webhook_changes = Some(std::mem::take(&mut batch.changes));
                }
            }
            if event.initial_pending
                && !event.tag
                && let Some(branch) = &initial_default
            {
                event.default = event.branch == *branch;
                if event.default {
                    event.protected = true;
                }
            }
            if !event.tag && !event.default && event.before.is_none() {
                event.base = head.clone();
            }
            if skip_options {
                event.merge_request = None;
            }
            write(&pending.join(event.id.to_string()), &pending, &event)?;
        } else {
            pin(repo, &event, false)?;
        }
        fs::remove_file(path)?;
    }
    File::open(&prepared)?.sync_all()?;
    if skip_options {
        fs::remove_file(options)?;
    }
    let batch = prepared.join(WEBHOOK_BATCH);
    if batch.try_exists()? {
        fs::remove_file(batch)?;
    }
    fs::remove_dir_all(&prepared)?;
    File::open(&pending)?.sync_all()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn receipt(index: u64, tag: bool, removed: bool, committed: bool) -> (PathBuf, Push, bool) {
        let id = Uuid::from_u128(index.into());
        let sha = "1".repeat(40);
        let event = serde_json::from_value(json!({
            "id": id, "actor": "user", "at": "2026-01-02T03:04:05Z",
            "branch": format!("ref-{index}"), "default": false, "tag": tag,
            "before": removed.then_some(&sha), "after": (!removed).then_some(&sha),
            "base": null,
        }))
        .unwrap();
        (PathBuf::new(), event, committed)
    }

    #[test]
    fn recovering_a_partial_webhook_batch_preserves_all_committed_refs_and_hook_limits() {
        let prepared = tempfile::tempdir().unwrap();
        let receipts: Vec<_> = (1..=4)
            .map(|index| receipt(index, false, false, true))
            .chain([
                receipt(5, false, true, true),
                receipt(6, true, false, true),
                receipt(7, false, false, false),
            ])
            .collect();
        let batch = webhook_batch(prepared.path(), &receipts).unwrap().unwrap();
        assert_eq!(batch.changes.len(), 6);
        assert_eq!(batch.last_receipt, Uuid::from_u128(6));
        assert_eq!(
            batch.suppressed,
            (1..=4).map(Uuid::from_u128).collect::<BTreeSet<_>>()
        );

        let recovered = webhook_batch(prepared.path(), &receipts[4..])
            .unwrap()
            .unwrap();
        assert_eq!(recovered.last_receipt, batch.last_receipt);
        assert_eq!(recovered.suppressed, batch.suppressed);
        assert_eq!(
            serde_json::to_value(recovered.changes).unwrap(),
            serde_json::to_value(batch.changes).unwrap()
        );
    }
}
