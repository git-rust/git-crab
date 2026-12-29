use crate::{
    access::{WebError, WebResult, internal},
    commit_identity::Identity,
    projects::git,
    repository::{Repo, clean_path, tree_entries},
    v4::{
        bad_request,
        files::edit::{oid, stage_command},
        issues::validate_text,
        refs::write::input,
    },
};
use serde::Deserialize;
use std::{collections::BTreeMap, process::Stdio};

const MAX_FILES: usize = 10;
pub(super) const MAX_CONTENT: usize = 2 * 1024 * 1024;

#[derive(Deserialize)]
pub(super) struct InitialFile {
    pub file_path: String,
    pub content: String,
}

#[derive(async_graphql::Enum, Clone, Copy, Deserialize, Eq, PartialEq)]
#[graphql(name = "SnippetBlobActionEnum")]
#[serde(rename_all = "lowercase")]
pub(super) enum Action {
    #[graphql(name = "create")]
    Create,
    #[graphql(name = "update")]
    Update,
    #[graphql(name = "move")]
    Move,
    #[graphql(name = "delete")]
    Delete,
}

#[derive(Deserialize)]
pub(super) struct FileChange {
    pub(super) action: Action,
    pub(super) file_path: Option<String>,
    pub(super) previous_path: Option<String>,
    pub(super) content: Option<String>,
}

enum Blob {
    Existing { id: String, executable: bool },
    New(String),
}

#[derive(Default)]
pub(super) struct Files(BTreeMap<String, Blob>);

pub(super) fn file_path(path: &str) -> WebResult<()> {
    clean_path(path)?;
    if path.is_empty()
        || path.len() > 255
        || path.chars().any(|ch| ch == '\\' || ch.is_control())
        || path
            .split('/')
            .any(|part| part.eq_ignore_ascii_case(".git"))
    {
        return Err(bad_request("Invalid snippet file path"));
    }
    Ok(())
}

impl Files {
    pub fn create(initial: Vec<InitialFile>) -> WebResult<Self> {
        let mut files = Self::default();
        for file in initial {
            files.add(file.file_path, new_content(Some(file.content))?)?;
        }
        Ok(files)
    }

    pub async fn load(repo: &Repo, head: &str) -> WebResult<Self> {
        let mut files = Self::default();
        for entry in tree_entries(repo, head, "", true).await? {
            match (entry.kind.as_str(), entry.mode.as_str()) {
                ("tree", _) => continue,
                ("blob", "100644" | "100755") => files.add(
                    entry.name,
                    Blob::Existing {
                        id: entry.id,
                        executable: entry.mode == "100755",
                    },
                )?,
                _ => return Err(bad_request("Snippet contents must be regular files")),
            }
        }
        Ok(files)
    }

    fn add(&mut self, path: String, blob: Blob) -> WebResult<()> {
        file_path(&path)?;
        if self.0.insert(path, blob).is_some() {
            return Err(bad_request("Snippet file already exists"));
        }
        Ok(())
    }

    fn remove(&mut self, path: &str) -> WebResult<Blob> {
        file_path(path)?;
        self.0
            .remove(path)
            .ok_or_else(|| bad_request("Snippet file does not exist"))
    }

    pub fn apply(&mut self, changes: Vec<FileChange>) -> WebResult<()> {
        let mut last_default = self.last_default_index();
        for FileChange {
            action,
            file_path: path,
            previous_path,
            content,
        } in changes
        {
            let path = path.filter(|path| !path.trim().is_empty());
            match action {
                Action::Create => self.add(
                    path.unwrap_or_else(|| default_path(&mut last_default)),
                    new_content(content)?,
                )?,
                Action::Update => {
                    let path = required_path(path)?;
                    if previous_path
                        .as_deref()
                        .is_some_and(|previous| previous != path)
                    {
                        return Err(invalid_action());
                    }
                    self.remove(&path)?;
                    self.add(path, new_content(content)?)?;
                }
                Action::Move => {
                    let previous = required_path(previous_path)?;
                    let path = path.unwrap_or_else(|| default_path(&mut last_default));
                    if previous == path {
                        return Err(invalid_action());
                    }
                    let blob = self.remove(&previous)?;
                    let content = content.filter(|text| !text.trim().is_empty());
                    self.add(path, changed_content(blob, content)?)?;
                }
                Action::Delete => {
                    self.remove(&required_path(path)?)?;
                }
            }
        }
        Ok(())
    }

    pub fn apply_legacy(&mut self, path: Option<String>, content: Option<String>) -> WebResult<()> {
        if self.0.len() != 1 {
            return Err(bad_request(
                "Use files to edit a snippet with multiple files",
            ));
        }
        let (previous, blob) = self
            .0
            .pop_first()
            .ok_or_else(|| internal("missing snippet file"))?;
        self.add(path.unwrap_or(previous), changed_content(blob, content)?)
    }

    fn last_default_index(&self) -> u64 {
        self.0
            .keys()
            .filter_map(|path| {
                path.strip_prefix("snippetfile")?
                    .strip_suffix(".txt")?
                    .parse::<u64>()
                    .ok()
            })
            .max()
            .unwrap_or_default()
    }

    fn validate(&self) -> WebResult<()> {
        if self.0.is_empty() || self.0.len() > MAX_FILES {
            return Err(bad_request("A snippet must contain between 1 and 10 files"));
        }
        for path in self.0.keys() {
            if path
                .match_indices('/')
                .any(|(index, _)| self.0.contains_key(&path[..index]))
            {
                return Err(bad_request("Snippet file conflicts with a directory"));
            }
        }
        Ok(())
    }

    pub(super) fn paths(&self) -> WebResult<Vec<String>> {
        self.validate()?;
        Ok(self.0.keys().cloned().collect())
    }

    pub async fn commit(
        self,
        identity: &Identity,
        repo: &Repo,
        parent: Option<&str>,
    ) -> WebResult<(String, Vec<String>)> {
        self.validate()?;
        let mut entries = String::new();
        let mut paths = Vec::with_capacity(self.0.len());
        for (path, blob) in self.0 {
            let (hash, mode) = match blob {
                Blob::Existing { id, executable } => {
                    (id, if executable { "100755" } else { "100644" })
                }
                Blob::New(text) => {
                    let hash = stage_command(
                        repo,
                        git(),
                        &["hash-object", "-w", "--stdin"],
                        input(text.as_bytes())?,
                        128,
                    )
                    .await?;
                    (oid(&hash)?.to_owned(), "100644")
                }
            };
            entries.push_str(&format!("{mode} {hash}\t{path}\0"));
            paths.push(path);
        }
        let staging = tempfile::tempdir().map_err(internal)?;
        let index = staging.path().join("index");
        let command = || {
            let mut command = git();
            command.env("GIT_INDEX_FILE", &index);
            command
        };
        stage_command(
            repo,
            command(),
            &["update-index", "-z", "--index-info"],
            input(entries.as_bytes())?,
            128,
        )
        .await?;
        let tree = stage_command(repo, command(), &["write-tree"], Stdio::null(), 128).await?;
        let mut args = vec!["commit-tree", oid(&tree)?];
        let message = if let Some(parent) = parent {
            args.extend(["-p", parent]);
            b"Update snippet".as_slice()
        } else {
            b"Create snippet".as_slice()
        };
        let email = identity.email();
        let mut commit = git();
        commit
            .env("GIT_AUTHOR_NAME", &identity.name)
            .env("GIT_COMMITTER_NAME", &identity.name)
            .env("GIT_AUTHOR_EMAIL", &email)
            .env("GIT_COMMITTER_EMAIL", &email);
        let raw = stage_command(repo, commit, &args, input(message)?, 128).await?;
        Ok((oid(&raw)?.to_owned(), paths))
    }
}

fn default_path(last: &mut u64) -> String {
    *last = last.saturating_add(1);
    format!("snippetfile{last}.txt")
}

fn invalid_action() -> WebError {
    WebError(
        axum::http::StatusCode::UNPROCESSABLE_ENTITY,
        "Snippet actions have invalid data",
    )
}

fn required_path(path: Option<String>) -> WebResult<String> {
    path.filter(|path| !path.is_empty())
        .ok_or_else(invalid_action)
}

fn new_content(content: Option<String>) -> WebResult<Blob> {
    let text = content.ok_or_else(invalid_action)?;
    validate_text(&text, MAX_CONTENT, true)?;
    Ok(Blob::New(text))
}

fn changed_content(blob: Blob, content: Option<String>) -> WebResult<Blob> {
    match content {
        Some(content) => new_content(Some(content)),
        None => Ok(blob),
    }
}
