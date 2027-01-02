use super::{ApiRequest, Time, graphql_error};
use crate::{
    access::{Permission, WebError, internal, missing},
    lfs::pointers::pointer,
    repository::{Repo, clean_path, reference_names},
    v4::{
        files::lookup_blob,
        tree::resolve,
        web_repository::{extract, markdown},
    },
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, InputValueError, InputValueResult, Object, Result,
    Scalar, ScalarType, SimpleObject, Value,
};
use axum::http::StatusCode;
use std::borrow::Cow;
use url::Position;

mod blame;
pub(super) mod commits;
pub(super) mod last_commit;
pub(super) mod sidebar;

const MAX_PATHS: usize = 16;
const MAX_TEXT_BYTES: u64 = 2 * 1024 * 1024;
const VIEWER_SCAN_BYTES: u64 = 8_000;
const LFS_POINTER_BYTES: std::ops::RangeInclusive<u64> = 120..=200;

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum RefType {
    Heads,
    Tags,
}

impl RefType {
    fn namespace(self) -> &'static str {
        match self {
            Self::Heads => "heads",
            Self::Tags => "tags",
        }
    }
}

pub(super) struct BigInt(pub(super) u64);

#[Scalar(name = "BigInt")]
impl ScalarType for BigInt {
    fn parse(value: Value) -> InputValueResult<Self> {
        match value {
            Value::String(value) => value.parse().map(Self).map_err(InputValueError::custom),
            Value::Number(value) => value
                .as_u64()
                .map(Self)
                .ok_or_else(|| InputValueError::custom("Expected a non-negative integer")),
            value => Err(InputValueError::expected_type(value)),
        }
    }

    fn to_value(&self) -> Value {
        Value::String(self.0.to_string())
    }
}

#[derive(SimpleObject)]
#[graphql(complex)]
struct RepositoryBlob {
    id: ID,
    oid: String,
    mode: Option<String>,
    name: Option<String>,
    path: String,
    size: Option<BigInt>,
    raw_size: Option<BigInt>,
    stored_externally: Option<bool>,
    external_storage: Option<&'static str>,
    raw_text_blob: Option<String>,
    web_path: Option<String>,
    raw_path: Option<String>,
    history_path: Option<String>,
    permalink_path: Option<String>,
    project_blob_path_root: Option<String>,
    edit_blob_path: Option<String>,
    blame_path: Option<String>,
    gitpod_blob_url: Option<String>,
    ide_edit_path: Option<String>,
    fork_and_edit_path: Option<String>,
    ide_fork_and_edit_path: Option<String>,
    fork_and_view_path: Option<String>,
    code_navigation_path: Option<String>,
    environment_formatted_external_url: Option<String>,
    environment_external_url_for_route_map: Option<String>,
    external_storage_url: Option<String>,
    replace_path: Option<String>,
    pipeline_editor_path: Option<String>,
    can_modify_blob: Option<bool>,
    can_modify_blob_with_web_ide: bool,
    can_current_user_push_to_branch: Option<bool>,
    archived: Option<bool>,
    file_type: Option<&'static str>,
    language: Option<&'static str>,
    simple_viewer: BlobViewer,
    rich_viewer: Option<BlobViewer>,
    auxiliary_viewer: Option<BlobViewer>,
    #[graphql(skip)]
    blame_source: Option<blame::Source>,
}

#[ComplexObject]
impl RepositoryBlob {
    async fn raw_blob(&self) -> Option<&str> {
        self.raw_text_blob.as_deref()
    }

    async fn blame(
        &self,
        ctx: &Context<'_>,
        from_line: Option<i32>,
        to_line: Option<i32>,
        ignore_revs: Option<bool>,
    ) -> Result<Option<blame::Blame>> {
        let Some(source) = self.blame_source.as_ref() else {
            return Ok(None);
        };
        source
            .blame(
                ctx,
                &self.path,
                &self.oid,
                from_line.unwrap_or(1),
                to_line.unwrap_or(1),
                ignore_revs.unwrap_or_default(),
            )
            .await
            .map(Some)
    }
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
#[graphql(name = "BlobViewersType", rename_items = "lowercase")]
enum BlobViewerType {
    Simple,
    Rich,
    Auxiliary,
}

#[derive(SimpleObject)]
struct BlobViewer {
    #[graphql(name = "type")]
    kind: BlobViewerType,
    file_type: &'static str,
    too_large: bool,
    collapsed: bool,
    load_async: bool,
    render_error: Option<&'static str>,
    loading_partial_name: &'static str,
}

impl BlobViewer {
    fn markup() -> Self {
        Self {
            kind: BlobViewerType::Rich,
            file_type: "markup",
            too_large: false,
            collapsed: false,
            load_async: true,
            render_error: None,
            loading_partial_name: "loading",
        }
    }

    fn simple(size: u64, prefix: &[u8], external: bool) -> Self {
        let valid_text = match std::str::from_utf8(prefix) {
            Ok(_) => true,
            Err(error) => size > prefix.len() as u64 && error.error_len().is_none(),
        };
        let file_type = if size == 0 {
            "empty"
        } else if external || prefix.contains(&0) || !valid_text {
            "download"
        } else {
            "text"
        };
        let too_large = file_type == "text" && size > 10 * 1024 * 1024;
        let collapsed = file_type == "text" && size > 1024 * 1024;
        Self {
            kind: BlobViewerType::Simple,
            file_type,
            too_large,
            collapsed,
            load_async: file_type != "download",
            render_error: if too_large {
                Some("too_large")
            } else if collapsed {
                Some("collapsed")
            } else {
                None
            },
            loading_partial_name: "loading",
        }
    }
}

pub(in crate::v4) fn blob_language(path: &str) -> Option<&'static str> {
    if markdown::supports_path(path) {
        return Some("markdown");
    }
    let name = path.rsplit('/').next()?.to_ascii_lowercase();
    match name.as_str() {
        "dockerfile" | "containerfile" => return Some("docker"),
        "makefile" | "gnumakefile" => return Some("make"),
        _ => {}
    }
    Some(match name.rsplit_once('.')?.1 {
        "rs" => "rust",
        "c" | "h" => "c",
        "cc" | "cpp" | "cxx" | "hpp" => "cpp",
        "cs" => "csharp",
        "css" => "css",
        "go" => "go",
        "html" | "htm" => "html",
        "js" | "mjs" | "cjs" => "javascript",
        "jsx" => "jsx",
        "json" => "json",
        "java" => "java",
        "kt" | "kts" => "kotlin",
        "lua" => "lua",
        "php" => "php",
        "py" => "python",
        "rb" => "ruby",
        "sh" | "bash" => "shell",
        "sql" => "sql",
        "toml" => "toml",
        "ts" | "tsx" => "typescript",
        "xml" => "xml",
        "yaml" | "yml" => "yaml",
        _ => return None,
    })
}

#[derive(SimpleObject)]
struct RepositoryBlobConnection {
    nodes: Option<Vec<Option<RepositoryBlob>>>,
}

pub(super) struct RepositoryObject {
    default_branch: String,
    repo: std::sync::Arc<Repo>,
}

impl RepositoryObject {
    pub(super) fn new(default_branch: String, repo: std::sync::Arc<Repo>) -> Self {
        Self {
            default_branch,
            repo,
        }
    }

    fn blob_path(
        &self,
        kind: &str,
        reference: &str,
        ref_type: Option<RefType>,
        path: &str,
    ) -> Result<String> {
        let mut url = self
            .repo
            .project_url
            .clone()
            .ok_or_else(|| graphql_error(internal("missing repository URL")))?;
        {
            let mut segments = url
                .path_segments_mut()
                .map_err(|_| graphql_error(internal("invalid repository URL")))?;
            segments.push("-").push(kind).extend(reference.split('/'));
            // CE retains the empty final segment for a root tree permalink.
            if kind == "tree" && path.is_empty() {
                segments.push("");
            } else {
                segments.extend(path.split('/').filter(|part| !part.is_empty()));
            }
        }
        if let Some(ref_type) = ref_type {
            url.query_pairs_mut()
                .append_pair("ref_type", ref_type.namespace());
        }
        Ok(url[Position::BeforePath..].to_owned())
    }
}

#[test]
fn root_tree_permalink_keeps_its_trailing_slash() {
    let mut repo = Repo::for_import(uuid::Uuid::nil(), Default::default(), "owner".into());
    repo.project_url = Some("https://example.test/owner/project".parse().unwrap());
    let repository = RepositoryObject::new("main".into(), std::sync::Arc::new(repo));
    for (kind, path, expected) in [
        ("tree", "", "/owner/project/-/tree/abc123/"),
        ("tree", "src/lib", "/owner/project/-/tree/abc123/src/lib"),
        ("blob", "", "/owner/project/-/blob/abc123"),
    ] {
        assert_eq!(
            repository.blob_path(kind, "abc123", None, path).unwrap(),
            expected
        );
    }
}

#[Object(name = "Repository")]
impl RepositoryObject {
    async fn empty(&self) -> Result<bool> {
        Ok(!self.repo.has_visible_refs().await.map_err(graphql_error)?)
    }

    async fn root_ref(&self) -> Result<Option<&str>> {
        let commit = self.repo.commit(None).await.map_err(graphql_error)?;
        Ok(commit.as_ref().map(|_| self.default_branch.as_str()))
    }

    #[graphql(complexity = "80 + child_complexity")]
    #[allow(clippy::too_many_arguments)]
    async fn commits(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: String,
        first: Option<i32>,
        after: Option<String>,
        path: Option<String>,
        author: Option<String>,
        query: Option<commits::UntrustedRegexp>,
        committed_before: Option<Time>,
        committed_after: Option<Time>,
        first_parent: Option<bool>,
        order: Option<commits::CommitOrder>,
    ) -> Result<Option<commits::CommitConnection>> {
        commits::list(
            ctx,
            self,
            &reference,
            first,
            after.as_deref(),
            commits::Filters {
                path,
                author,
                query,
                committed_before,
                committed_after,
                first_parent,
                order,
            },
        )
        .await
    }

    #[graphql(complexity = "20 + child_complexity")]
    async fn commit(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: String,
    ) -> Result<Option<last_commit::Commit>> {
        last_commit::lookup(ctx, &self.repo, None, Some(&reference), None).await
    }

    #[graphql(complexity = "20 + child_complexity")]
    async fn branch_names(
        &self,
        search_pattern: String,
        offset: i32,
        limit: i32,
    ) -> Result<Vec<String>> {
        commits::branch_names(self, &search_pattern, offset, limit).await
    }

    #[graphql(complexity = "20 + child_complexity")]
    async fn last_commit(
        &self,
        ctx: &Context<'_>,
        path: Option<String>,
        #[graphql(name = "ref")] reference: Option<String>,
        ref_type: Option<RefType>,
    ) -> Result<Option<last_commit::Commit>> {
        last_commit::lookup(
            ctx,
            &self.repo,
            path.as_deref(),
            reference.as_deref(),
            ref_type,
        )
        .await
    }

    #[graphql(complexity = "65 + child_complexity")]
    async fn tree(
        &self,
        ctx: &Context<'_>,
        path: Option<String>,
        #[graphql(name = "ref")] reference: Option<String>,
        ref_type: Option<RefType>,
    ) -> Result<Option<sidebar::Tree>> {
        let fields = ctx.look_ahead();
        let tree = sidebar::lookup(
            self,
            path.as_deref().unwrap_or_default(),
            reference.as_deref(),
            ref_type,
            None,
            None,
            sidebar::Fields {
                entries: ["trees", "blobs", "submodules"]
                    .iter()
                    .any(|key| fields.field(key).exists()),
                flat_path: fields
                    .field("trees")
                    .field("nodes")
                    .field("flatPath")
                    .exists(),
                lfs_oid: fields
                    .field("blobs")
                    .field("nodes")
                    .field("lfsOid")
                    .exists(),
            },
        )
        .await?;
        Ok(tree.and_then(|mut connection| connection.nodes.pop()))
    }

    #[graphql(complexity = "65 + child_complexity")]
    async fn paginated_tree(
        &self,
        ctx: &Context<'_>,
        path: Option<String>,
        #[graphql(name = "ref")] reference: Option<String>,
        ref_type: Option<RefType>,
        after: Option<String>,
        first: Option<i32>,
    ) -> Option<sidebar::TreeConnection> {
        let nodes = ctx.look_ahead().field("nodes");
        let fields = sidebar::Fields {
            entries: true,
            flat_path: first != Some(0)
                && nodes
                    .field("trees")
                    .field("nodes")
                    .field("flatPath")
                    .exists(),
            lfs_oid: first != Some(0)
                && nodes.field("blobs").field("nodes").field("lfsOid").exists(),
        };
        let result = tokio::time::timeout(
            std::time::Duration::from_secs(15),
            sidebar::lookup(
                self,
                path.as_deref().unwrap_or_default(),
                reference.as_deref(),
                ref_type,
                after,
                first,
                fields,
            ),
        )
        .await
        .unwrap_or_else(|_| Err(Error::new("Repository tree read timed out")));
        match result {
            Ok(tree) => tree,
            Err(error) => {
                ctx.add_error(ctx.set_error_path(error.into_server_error(ctx.item.pos)));
                None
            }
        }
    }

    #[graphql(complexity = "10 + paths.len() * child_complexity")]
    async fn blobs(
        &self,
        ctx: &Context<'_>,
        paths: Vec<String>,
        #[graphql(name = "ref")] reference: Option<String>,
        ref_type: Option<RefType>,
    ) -> Result<Option<RepositoryBlobConnection>> {
        if paths.len() > MAX_PATHS {
            return Err(Error::new("Too many repository blob paths"));
        }
        let reference = reference.as_deref().unwrap_or(&self.default_branch);
        if reference.is_empty() || reference.len() > 1024 || reference.contains('\0') {
            return Err(Error::new("Ref is not valid"));
        }
        let qualified = if let Some(ref_type) = ref_type {
            Cow::Owned(format!("refs/{}/{reference}", ref_type.namespace()))
        } else {
            Cow::Borrowed(reference)
        };
        let empty = || {
            Some(RepositoryBlobConnection {
                nodes: Some(Vec::new()),
            })
        };
        if paths.is_empty() {
            return Ok(empty());
        }
        let commit = match resolve(&self.repo, Some(&qualified)).await {
            Ok(commit) => commit,
            Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(empty()),
            Err(error) => return Err(graphql_error(error)),
        };
        let selections = ctx.look_ahead().field("nodes");
        let blame_requested = selections.field("blame").exists();
        let blame_path_requested = selections.field("blamePath").exists();
        let text_requested =
            selections.field("rawTextBlob").exists() || selections.field("rawBlob").exists();
        let auxiliary_requested = selections.field("auxiliaryViewer").exists()
            && paths
                .iter()
                .any(|path| crate::v4::project_summary::is_readme(path));
        let show_wiki = if auxiliary_requested {
            crate::v4::wiki::web::home_slug(&ctx.data::<ApiRequest>()?.app, &self.repo)
                .await
                .map_err(graphql_error)?
                .is_some()
        } else {
            false
        };
        let viewer_requested = show_wiki
            || selections.field("simpleViewer").exists()
            || selections.field("richViewer").exists();
        let actions_requested = selections.field("archived").exists()
            || selections.field("canModifyBlob").exists()
            || selections.field("canModifyBlobWithWebIde").exists()
            || selections.field("canCurrentUserPushToBranch").exists();
        let (archived, can_edit, can_push) = if actions_requested {
            let request = ctx.data::<ApiRequest>()?;
            let (archived, scheduled_for_deletion): (bool, bool) = sqlx::query_as(
                "SELECT archived, deletion_marked_at IS NOT NULL OR forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
            )
            .bind(self.repo.id)
            .fetch_optional(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?
            .ok_or_else(|| graphql_error(missing()))?;
            let can_write =
                !archived && !scheduled_for_deletion && self.repo.permission >= Permission::Write;
            let branch = reference.strip_prefix("refs/heads/").unwrap_or(reference);
            let can_edit =
                if can_write && ref_type != Some(RefType::Tags) && !branch.starts_with("refs/") {
                    match self
                        .repo
                        .commit(Some(&format!("refs/heads/{branch}")))
                        .await
                    {
                        Ok(Some(branch_head)) => branch_head == commit,
                        Ok(None) | Err(WebError(StatusCode::NOT_FOUND, _)) => false,
                        Err(error) => return Err(graphql_error(error)),
                    }
                } else {
                    false
                };
            let can_push = can_edit
                && crate::protection::branches::Policy::load(&self.repo.path)
                    .map_err(internal)
                    .map_err(graphql_error)?
                    .can_push(branch.as_bytes(), self.repo.permission.level());
            (Some(archived), can_edit, can_push)
        } else {
            (None, false, false)
        };
        let storage_requested = selections.field("rawSize").exists()
            || selections.field("storedExternally").exists()
            || selections.field("externalStorage").exists()
            || selections.field("canModifyBlob").exists()
            || selections.field("canModifyBlobWithWebIde").exists();
        let rich_refs = if selections.field("richViewer").exists()
            && paths
                .iter()
                .any(|path| markdown::supports_path(path) || markdown::png_path(path))
        {
            match reference_names(&self.repo).await {
                Ok(refs) => Some(refs),
                Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => None,
                Err(error) => return Err(graphql_error(error)),
            }
        } else {
            None
        };
        let namespace = ref_type.map(RefType::namespace);
        let rich_reference = if let Some(refs) = rich_refs.as_deref()
            && let Some((web_ref, "")) = extract(reference, refs, namespace)
        {
            match resolve(&self.repo, Some(web_ref)).await {
                Ok(web_commit) if web_commit == commit => Some((refs, web_ref)),
                Ok(_) | Err(WebError(StatusCode::NOT_FOUND, _)) => None,
                Err(error) => return Err(graphql_error(error)),
            }
        } else {
            None
        };
        let mut remaining_text = MAX_TEXT_BYTES;
        let mut nodes = Vec::with_capacity(paths.len());
        for path in paths {
            let entry = match lookup_blob(&self.repo, &commit, &path).await {
                Ok(entry) => entry,
                Err(WebError(StatusCode::NOT_FOUND, _)) => continue,
                Err(error) => return Err(graphql_error(error)),
            };
            let size = self
                .repo
                .read(&["cat-file", "-s", &entry.id], 32)
                .await
                .map_err(graphql_error)?;
            let size: u64 = std::str::from_utf8(&size)
                .map_err(internal)
                .map_err(graphql_error)?
                .trim()
                .parse()
                .map_err(internal)
                .map_err(graphql_error)?;

            let read_text = text_requested && size <= MAX_TEXT_BYTES;
            if read_text {
                remaining_text = remaining_text
                    .checked_sub(size)
                    .ok_or_else(|| Error::new("Repository blob text size limit exceeded"))?;
            }
            let pointer_sized = LFS_POINTER_BYTES.contains(&size);
            let rich_path = rich_reference.is_some_and(|(refs, web_ref)| {
                let tail = format!("{reference}/{path}");
                // The web route uses its longest ref match across both URL components.
                clean_path(&tail).is_ok()
                    && extract(&tail, refs, namespace) == Some((web_ref, path.as_str()))
            });
            let read_rich =
                rich_path && markdown::supports_size(size) && markdown::supports_path(&path);
            let bytes = if read_text
                || read_rich
                || (storage_requested && pointer_sized)
                || (viewer_requested && size > 0 && size <= VIEWER_SCAN_BYTES)
            {
                self.repo
                    .read(&["cat-file", "blob", &entry.id], size)
                    .await
                    .map_err(graphql_error)?
            } else {
                Vec::new()
            };
            let lfs_size = if pointer_sized {
                pointer(&bytes).map(|(_, size)| size)
            } else {
                None
            };
            let viewer_prefix = if viewer_requested && bytes.is_empty() && size > VIEWER_SCAN_BYTES
            {
                self.repo
                    .blob_prefix(&entry.id, VIEWER_SCAN_BYTES)
                    .await
                    .map_err(graphql_error)?
            } else {
                Vec::new()
            };
            let prefix = if viewer_prefix.is_empty() {
                &bytes[..bytes.len().min(VIEWER_SCAN_BYTES as usize)]
            } else {
                &viewer_prefix
            };
            let simple_viewer = BlobViewer::simple(size, prefix, lfs_size.is_some());
            let rich_viewer =
                if rich_path && markdown::png_path(&path) && markdown::png_header(prefix) {
                    Some(BlobViewer {
                        file_type: "image",
                        ..BlobViewer::markup()
                    })
                } else {
                    (read_rich && markdown::source(&bytes).is_some()).then(BlobViewer::markup)
                };
            let readme = crate::v4::project_summary::is_readme(&path);
            let auxiliary_viewer =
                (readme && show_wiki && lfs_size.is_none() && !prefix.contains(&0)).then(|| {
                    BlobViewer {
                        kind: BlobViewerType::Auxiliary,
                        file_type: "readme",
                        load_async: false,
                        ..BlobViewer::markup()
                    }
                });
            let raw_text_blob = if read_text && !bytes.contains(&0) {
                String::from_utf8(bytes).ok()
            } else {
                None
            };
            nodes.push(Some(RepositoryBlob {
                id: ID(format!("gid://gitlab/Blob/{}", entry.id)),
                blame_source: blame_requested.then(|| blame::Source {
                    repo: self.repo.clone(),
                    default_branch: self.default_branch.clone(),
                    commit: commit.clone(),
                }),
                oid: entry.id,
                mode: Some(entry.mode),
                history_path: Some(self.blob_path("commits", reference, ref_type, &path)?),
                permalink_path: Some(self.blob_path("blob", &commit, None, &path)?),
                project_blob_path_root: Some(self.blob_path("blob", reference, None, "")?),
                edit_blob_path: Some(self.blob_path("edit", reference, ref_type, &path)?),
                blame_path: blame_path_requested
                    .then(|| self.blob_path("blame", reference, ref_type, &path))
                    .transpose()?,
                // Optional capabilities without a matching standalone route are unavailable.
                gitpod_blob_url: None,
                ide_edit_path: None,
                fork_and_edit_path: None,
                ide_fork_and_edit_path: None,
                fork_and_view_path: None,
                code_navigation_path: None,
                environment_formatted_external_url: None,
                environment_external_url_for_route_map: None,
                external_storage_url: None,
                replace_path: None,
                pipeline_editor_path: None,
                can_modify_blob: Some(can_edit && lfs_size.is_none()),
                // CE checks both authorization flags before showing the delete
                // dialog. The mount separately controls availability of Web IDE.
                can_modify_blob_with_web_ide: can_edit && lfs_size.is_none(),
                can_current_user_push_to_branch: Some(can_push),
                archived,
                name: path.rsplit('/').next().map(str::to_owned),
                web_path: Some(self.blob_path("blob", reference, ref_type, &path)?),
                raw_path: Some(self.blob_path("raw", reference, ref_type, &path)?),
                file_type: readme.then_some("readme"),
                language: blob_language(&path),
                simple_viewer,
                rich_viewer,
                auxiliary_viewer,
                path,
                size: Some(BigInt(size)),
                raw_size: Some(BigInt(lfs_size.unwrap_or(size))),
                stored_externally: lfs_size.map(|_| true),
                external_storage: lfs_size.map(|_| "lfs"),
                raw_text_blob,
            }));
        }
        Ok(Some(RepositoryBlobConnection { nodes: Some(nodes) }))
    }
}
