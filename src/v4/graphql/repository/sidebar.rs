use super::{LFS_POINTER_BYTES, RefType, RepositoryObject, resolve};
use crate::{
    access::{WebError, internal},
    lfs::pointers::pointer,
    repository::{
        Entry as GitEntry, LIST_LIMIT, Repo, clean_path, single_tree_directory, tree_entries,
    },
    v4::graphql::graphql_error,
};
use async_graphql::{
    Enum, Error, ErrorExtensions, ID, Interface, Result, SimpleObject, connection::PageInfo,
};
use axum::http::StatusCode;
use base64::{Engine, engine::general_purpose::STANDARD};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

const PAGE_SIZE: usize = 100;
const PATH_DEPTH_LIMIT: usize = 32;
const MAX_FLAT_PATH_LOOKUPS: usize = 256;
const MAX_CURSOR_BYTES: usize = 32 * 1024;

#[derive(Clone, Copy, Enum, Eq, Ord, PartialEq, PartialOrd)]
#[graphql(rename_items = "lowercase")]
enum EntryType {
    Tree,
    Blob,
    Commit,
}

impl EntryType {
    fn git(kind: &str) -> Self {
        match kind {
            "tree" => Self::Tree,
            "commit" => Self::Commit,
            _ => Self::Blob,
        }
    }
}

#[derive(Interface)]
#[expect(
    clippy::duplicated_attributes,
    reason = "GraphQL fields share return types"
)]
#[graphql(
    field(name = "id", ty = "&ID"),
    field(name = "sha", ty = "&String"),
    field(name = "name", ty = "&String"),
    field(name = "flatPath", method = "flat_path", ty = "&String"),
    field(name = "type", method = "kind", ty = "&EntryType"),
    field(name = "path", ty = "&String")
)]
pub(in crate::v4::graphql) enum Entry {
    Tree(TreeEntry),
    Blob(Blob),
    Submodule(Submodule),
}

macro_rules! entry {
    ($name:ident, $($field:ident: $type:ty),+) => {
        #[derive(SimpleObject)]
        pub(in crate::v4::graphql) struct $name {
            id: ID,
            sha: String,
            name: String,
            flat_path: String,
            #[graphql(name = "type")]
            kind: EntryType,
            path: String,
            $($field: $type),+
        }

        impl $name {
            fn new(row: GitEntry, path: String, flat_path: String, $($field: $type),+) -> Self {
                let kind = EntryType::git(&row.kind);
                let representation = if kind == EntryType::Commit {
                    "SubmoduleTreeEntry"
                } else {
                    "TreeEntry"
                };
                Self {
                    id: ID(format!(
                        "gid://gitlab/Gitlab::Graphql::Representation::{representation}/{}",
                        row.id
                    )),
                    sha: row.id,
                    name: row.name,
                    flat_path,
                    path,
                    kind,
                    $($field),+
                }
            }
        }
    };
}

entry!(TreeEntry, web_path: Option<String>);
entry!(Blob, mode: Option<String>, web_path: Option<String>, lfs_oid: Option<String>);
entry!(Submodule, web_url: Option<String>, tree_url: Option<String>);

#[derive(SimpleObject)]
#[graphql(concrete(name = "TreeEntryConnection", params(TreeEntry)))]
#[graphql(concrete(name = "BlobConnection", params(Blob)))]
#[graphql(concrete(name = "SubmoduleConnection", params(Submodule)))]
struct Entries<T: async_graphql::OutputType> {
    nodes: Vec<T>,
}

#[derive(Default, SimpleObject)]
#[graphql(complex)]
pub(super) struct Tree {
    #[graphql(skip)]
    source: Option<(std::sync::Arc<Repo>, String, String)>,
    trees: Entries<TreeEntry>,
    blobs: Entries<Blob>,
    submodules: Entries<Submodule>,
    permalink_path: Option<String>,
}

#[async_graphql::ComplexObject]
impl Tree {
    #[graphql(complexity = "20 + child_complexity")]
    async fn last_commit(
        &self,
        ctx: &async_graphql::Context<'_>,
    ) -> Result<Option<super::last_commit::Commit>> {
        let Some((repo, sha, path)) = &self.source else {
            return Ok(None);
        };
        super::last_commit::lookup(ctx, repo, Some(path), Some(sha), None).await
    }
}

impl<T: async_graphql::OutputType> Default for Entries<T> {
    fn default() -> Self {
        Self { nodes: Vec::new() }
    }
}

#[derive(SimpleObject)]
pub(super) struct TreeConnection {
    page_info: PageInfo,
    pub(super) nodes: Vec<Tree>,
}

impl TreeConnection {
    // The stock first argument limits Tree nodes from the externally paginated array.
    fn page(
        tree: Tree,
        after: Option<String>,
        end_cursor: Option<String>,
        first: Option<i32>,
    ) -> Self {
        Self {
            nodes: if first == Some(0) {
                Vec::new()
            } else {
                vec![tree]
            },
            page_info: PageInfo {
                has_previous_page: after.as_deref().is_some_and(|cursor| !cursor.is_empty()),
                has_next_page: end_cursor
                    .as_deref()
                    .is_some_and(|cursor| !cursor.is_empty()),
                start_cursor: after,
                end_cursor,
            },
        }
    }
}

#[derive(Deserialize, Serialize)]
struct Cursor {
    file_name: String,
    tree_oid: String,
}

fn invalid_cursor(value: &str) -> Error {
    let details = if value.len() <= 256 {
        format!("Invalid page token: {value}")
    } else {
        "Invalid page token".to_owned()
    };
    Error::new(details).extend_with(|_, extensions| {
        extensions.set("code", "invalid_argument");
        extensions.set("gitaly_code", 3);
        extensions.set("service", "git");
    })
}

fn start(after: Option<&str>, tree_oid: &str, entries: &[GitEntry]) -> Result<usize> {
    let Some(value) = after.filter(|value| !value.is_empty()) else {
        return Ok(0);
    };
    if value.len() > MAX_CURSOR_BYTES {
        return Err(invalid_cursor(value));
    }
    let bytes = STANDARD.decode(value).map_err(|_| invalid_cursor(value))?;
    let token: Cursor = serde_json::from_slice(&bytes).map_err(|_| invalid_cursor(value))?;
    if token.tree_oid != tree_oid {
        return Err(invalid_cursor(value));
    }
    entries
        .iter()
        .position(|entry| entry.name == token.file_name)
        .map(|index| index + 1)
        .ok_or_else(|| invalid_cursor(value))
}

fn joined_path(parent: &str, name: &str) -> String {
    if parent.is_empty() {
        name.to_owned()
    } else {
        format!("{parent}/{name}")
    }
}

async fn flat_path(repo: &Repo, commit: &str, path: &str, remaining: &mut usize) -> Result<String> {
    let mut flat = path.to_owned();
    for _ in 0..PATH_DEPTH_LIMIT {
        *remaining = remaining
            .checked_sub(1)
            .ok_or_else(|| Error::new("Repository tree preview limit exceeded"))?;
        let Some(child) = single_tree_directory(repo, commit, &flat)
            .await
            .map_err(graphql_error)?
        else {
            return Ok(flat);
        };
        flat = joined_path(&flat, &child);
    }
    Err(Error::new("Repository tree nesting limit exceeded"))
}

async fn blob_lfs_oid(repo: &Repo, sha: &str) -> Result<Option<String>> {
    let prefix = repo
        .blob_prefix(sha, 1 + LFS_POINTER_BYTES.end())
        .await
        .map_err(graphql_error)?;
    if !LFS_POINTER_BYTES.contains(&(prefix.len() as u64)) {
        return Ok(None);
    }
    Ok(pointer(&prefix).map(|(oid, _)| oid.to_owned()))
}

async fn links(repo: &Repo, commit: &str) -> Result<BTreeMap<String, String>> {
    let blob = format!("{commit}:.gitmodules");
    let Some(bytes) = repo
        .output(
            &[
                "config",
                "--no-includes",
                "--blob",
                &blob,
                "--null",
                "--get-regexp",
                r"^submodule\..*\.(path|url)$",
            ],
            LIST_LIMIT.min(128 * 1024),
        )
        .await
        .map_err(graphql_error)?
    else {
        return Ok(BTreeMap::new());
    };
    let config = std::str::from_utf8(&bytes)
        .map_err(internal)
        .map_err(graphql_error)?;
    let fields: BTreeMap<_, _> = config
        .split_terminator('\0')
        .filter_map(|line| line.split_once('\n'))
        .collect();
    Ok(fields
        .iter()
        .filter_map(|(key, path)| {
            let name = key.strip_suffix(".path")?;
            let url = fields.get(format!("{name}.url").as_str())?;
            Some(((*path).to_owned(), (*url).to_owned()))
        })
        .collect())
}

fn submodule_links(repo: &Repo, raw: &str, commit: &str) -> (Option<String>, Option<String>) {
    let Some(project) = repo.project_url.as_ref() else {
        return (None, None);
    };
    if raw == "." || raw == "./" || raw.starts_with("./") || raw.starts_with("../") {
        let local = if raw == "." || raw == "./" {
            project.clone()
        } else {
            let mut base = project.clone();
            base.set_path(&format!("{}/", project.path()));
            let Ok(local) = base.join(raw) else {
                return (None, None);
            };
            let Some((namespace, _)) = local.path().rsplit_once('/') else {
                return (None, None);
            };
            if namespace.is_empty()
                || namespace == project.path()
                || namespace.starts_with(&format!("{}/", project.path()))
                || local.origin() != project.origin()
            {
                return (None, None);
            }
            local
        };
        return local_links(&local, commit);
    }
    let Ok(url) = url::Url::parse(raw) else {
        return (None, None);
    };
    if !matches!(url.scheme(), "http" | "https" | "git" | "ssh")
        || !url.has_host()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return (None, None);
    }
    if url.origin() == project.origin() && matches!(url.scheme(), "http" | "https") {
        return local_links(&url, commit);
    }
    let path = url.path().trim_start_matches('/');
    let path = path.strip_suffix(".git").unwrap_or(path);
    if path.split('/').count() == 2 && url.port().is_none() {
        let provider = match url.host_str() {
            Some("github.com") => Some(("https://github.com", "/tree/")),
            Some("gitlab.com") => Some(("https://gitlab.com", "/-/tree/")),
            Some("gist.github.com") => Some(("https://gist.github.com", "/")),
            _ => None,
        };
        if let Some((host, tree)) = provider {
            let web = format!("{host}/{path}");
            return (Some(web.clone()), Some(format!("{web}{tree}{commit}")));
        }
    }
    (Some(raw.to_owned()), None)
}

fn local_links(url: &url::Url, commit: &str) -> (Option<String>, Option<String>) {
    let path = url.path();
    if url.query().is_some() || !path.trim_matches('/').contains('/') {
        return (None, None);
    }
    let path = path.strip_suffix(".git").unwrap_or(path);
    (
        Some(path.to_owned()),
        Some(format!("{path}/-/tree/{commit}")),
    )
}

pub(super) struct Fields {
    pub(super) entries: bool,
    pub(super) flat_path: bool,
    pub(super) lfs_oid: bool,
}

pub(super) async fn lookup(
    repository: &RepositoryObject,
    path: &str,
    reference: Option<&str>,
    ref_type: Option<RefType>,
    after: Option<String>,
    first: Option<i32>,
    fields: Fields,
) -> Result<Option<TreeConnection>> {
    let path = if path == "/" { "" } else { path };
    clean_path(path).map_err(graphql_error)?;
    let ref_name = reference
        .filter(|reference| !reference.trim().is_empty())
        .unwrap_or("HEAD");
    if ref_name.len() > 1024 || ref_name.contains('\0') {
        return Err(Error::new("Ref is not valid"));
    }
    let repo = &repository.repo;
    if repo.commit(None).await.map_err(graphql_error)?.is_none() {
        return Ok(None);
    }
    let qualified = ref_type.map(|ty| format!("refs/{}/{ref_name}", ty.namespace()));
    let empty = || {
        Some(TreeConnection::page(
            Tree::default(),
            after.clone(),
            None,
            first,
        ))
    };
    let commit = match resolve(repo, qualified.as_deref().or(Some(ref_name))).await {
        Ok(value) => value,
        Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(empty()),
        Err(error) => return Err(graphql_error(error)),
    };
    let mut tree = Tree {
        source: Some((repository.repo.clone(), commit.clone(), path.to_owned())),
        permalink_path: Some(repository.blob_path("tree", &commit, None, path)?),
        ..Tree::default()
    };
    if path.is_empty() && !fields.entries {
        return Ok(Some(TreeConnection::page(tree, after, None, first)));
    }
    let object = format!("{commit}:{path}");
    // Root uses the commit's tree explicitly. For a nonroot path, first resolve the
    // path to an object ID before testing that object as a tree.
    let revision = if path.is_empty() {
        format!("{commit}^{{tree}}")
    } else {
        object
    };
    let Some(raw) = repo
        .output(
            &["rev-parse", "--verify", "--end-of-options", &revision],
            128,
        )
        .await
        .map_err(graphql_error)?
    else {
        return Ok(empty());
    };
    let tree_oid = std::str::from_utf8(&raw)
        .map_err(internal)
        .map_err(graphql_error)?
        .trim();
    let mut entries = match tree_entries(repo, &commit, path, false).await {
        Ok(entries) => entries,
        Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(empty()),
        Err(error) => return Err(graphql_error(error)),
    };
    entries.sort_by(|left, right| {
        (EntryType::git(&left.kind), &left.name).cmp(&(EntryType::git(&right.kind), &right.name))
    });
    let offset = start(after.as_deref(), tree_oid, &entries)?;
    let end = offset.saturating_add(PAGE_SIZE).min(entries.len());
    let cursor = if end < entries.len() {
        let token = Cursor {
            file_name: entries[end - 1].name.clone(),
            tree_oid: tree_oid.to_owned(),
        };
        let bytes = serde_json::to_vec(&token)
            .map_err(internal)
            .map_err(graphql_error)?;
        STANDARD.encode(bytes)
    } else {
        String::new()
    };

    let entries = entries.drain(offset..end).collect::<Vec<_>>();
    let urls = if entries.iter().any(|entry| entry.kind == "commit") {
        links(repo, &commit).await?
    } else {
        BTreeMap::new()
    };
    let mut flatten_budget = MAX_FLAT_PATH_LOOKUPS;
    let mut blobs = Vec::new();
    for entry in entries {
        let path = joined_path(path, &entry.name);
        match EntryType::git(&entry.kind) {
            EntryType::Tree => {
                let flat = if fields.flat_path {
                    flat_path(repo, &commit, &path, &mut flatten_budget).await?
                } else {
                    path.clone()
                };
                let web = repository.blob_path("tree", ref_name, ref_type, &path)?;
                tree.trees
                    .nodes
                    .push(TreeEntry::new(entry, path, flat, Some(web)));
            }
            EntryType::Commit => {
                let (web, tree_url) = urls
                    .get(&path)
                    .map(|url| submodule_links(repo, url, &entry.id))
                    .unwrap_or_default();
                tree.submodules.nodes.push(Submodule::new(
                    entry,
                    path.clone(),
                    path,
                    web,
                    tree_url,
                ));
            }
            EntryType::Blob => blobs.push((entry, path)),
        }
    }
    tree.blobs.nodes = stream::iter(blobs)
        .map(|(entry, path)| async move {
            let lfs_oid = if fields.lfs_oid {
                blob_lfs_oid(repo, &entry.id).await?
            } else {
                None
            };
            let mode = entry.mode.clone();
            let web = repository.blob_path("blob", ref_name, ref_type, &path)?;
            Ok::<_, Error>(Blob::new(
                entry,
                path.clone(),
                path,
                Some(mode),
                Some(web),
                lfs_oid,
            ))
        })
        .buffered(8)
        .try_collect()
        .await?;
    Ok(Some(TreeConnection::page(tree, after, Some(cursor), first)))
}
