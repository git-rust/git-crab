pub(in crate::v4) mod mutations;

use super::{
    Access, LookupScope, MAX_CONTENT, ProjectScope, Snippet, authorize_change, blob, http_git_url,
    lookup, raw_url, snippet_url, ssh_git_url,
};
use crate::{
    access::{Permission, internal},
    repository::Repo,
    v4::{
        self, VISIBLE_PROJECTS, find_from,
        graphql::{ApiRequest, ProjectObject, ScheduleOwner, graphql_error, project_id::ProjectId},
        web_repository::markdown,
    },
    web::{escape, plain_lines},
};
use async_graphql::{
    Context, Enum, Error, InputValueError, InputValueResult, Object, Result, Scalar, ScalarType,
    SimpleObject, Value,
    connection::{CursorType, OpaqueCursor, PageInfo},
};
use axum::http::StatusCode;
use chrono::SecondsFormat;
use std::str;
use tokio::sync::OnceCell;
use uuid::Uuid;

const PERSONAL_ID: &str = "gid://gitlab/PersonalSnippet/";
const PROJECT_SNIPPET_ID: &str = "gid://gitlab/ProjectSnippet/";

#[derive(Clone, Copy)]
pub(in crate::v4) struct SnippetId {
    number: i64,
    project: bool,
}

#[Scalar(name = "SnippetID")]
impl ScalarType for SnippetId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        let id = |prefix| {
            value
                .strip_prefix(prefix)
                .and_then(|id| id.parse().ok())
                .filter(|number| *number > 0)
        };
        if let Some(number) = id(PERSONAL_ID) {
            Ok(Self {
                number,
                project: false,
            })
        } else if let Some(number) = id(PROJECT_SNIPPET_ID) {
            Ok(Self {
                number,
                project: true,
            })
        } else {
            Err(InputValueError::custom("Invalid snippet global ID"))
        }
    }

    fn to_value(&self) -> Value {
        let prefix = if self.project {
            PROJECT_SNIPPET_ID
        } else {
            PERSONAL_ID
        };
        Value::String(format!("{prefix}{}", self.number))
    }
}

#[derive(SimpleObject)]
#[graphql(name = "SnippetConnection")]
pub(in crate::v4) struct SnippetConnection {
    nodes: Vec<SnippetNode>,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
pub(in crate::v4) enum VisibilityLevelsEnum {
    #[graphql(name = "private")]
    Private,
    #[graphql(name = "internal")]
    Internal,
    #[graphql(name = "public")]
    Public,
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
enum ImportSource {
    None,
}

pub(in crate::v4) struct SnippetNode {
    id: SnippetId,
    snippet: Snippet,
    project: Option<ProjectScope>,
}

impl SnippetNode {
    fn project_path(&self) -> Option<&str> {
        self.project.as_ref().map(|project| project.path.as_str())
    }
}

#[Object(name = "Snippet")]
impl SnippetNode {
    async fn id(&self) -> SnippetId {
        self.id
    }

    async fn title(&self) -> &str {
        &self.snippet.title
    }

    async fn description(&self) -> Option<&str> {
        self.snippet.description.as_deref()
    }

    async fn title_html(&self) -> String {
        escape(&self.snippet.title)
    }

    async fn description_html(&self) -> Option<String> {
        self.snippet.description.as_deref().map(markdown::render)
    }

    async fn created_at(&self) -> String {
        self.snippet
            .created_at
            .to_rfc3339_opts(SecondsFormat::Secs, true)
    }

    async fn updated_at(&self) -> String {
        self.snippet
            .updated_at
            .to_rfc3339_opts(SecondsFormat::Secs, true)
    }

    async fn ssh_url_to_repo(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(ssh_git_url(
            &request.app,
            self.project_path(),
            self.snippet.id,
        ))
    }

    async fn hidden(&self) -> bool {
        false
    }

    async fn file_name(&self) -> Option<&str> {
        self.snippet.file_paths.first().map(String::as_str)
    }

    async fn raw_url(&self, ctx: &Context<'_>) -> Result<String> {
        Ok(format!("{}/raw", self.web_url(ctx).await?))
    }

    async fn imported_from(&self) -> ImportSource {
        ImportSource::None
    }

    async fn imported(&self) -> bool {
        false
    }

    async fn project(&self, ctx: &Context<'_>) -> Result<Option<ProjectObject>> {
        let Some(project) = &self.project else {
            return Ok(None);
        };
        let request = ctx.data::<ApiRequest>()?;
        match find_from(
            &request.app,
            &request.actor,
            &project.path,
            VISIBLE_PROJECTS,
        )
        .await
        {
            Ok(project) => Ok(Some(ProjectObject::new(project))),
            Err(error) if error.0 == StatusCode::NOT_FOUND => Ok(None),
            Err(error) => Err(graphql_error(error)),
        }
    }

    async fn author(&self, ctx: &Context<'_>) -> Result<Option<ScheduleOwner>> {
        let request = ctx.data::<ApiRequest>()?;
        ScheduleOwner::load_account(
            &request.app,
            self.snippet.author_id,
            self.snippet.owner.clone(),
        )
        .await
    }

    async fn user_permissions(&self, ctx: &Context<'_>) -> Result<SnippetPermissions> {
        let request = ctx.data::<ApiRequest>()?;
        let writable = if let Some(project) = &self.project {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(|error| graphql_error(internal(error)))?;
            v4::lifecycle::is_writable(&mut db, project.id)
                .await
                .map_err(graphql_error)?
        } else {
            true
        };
        let allowed = |access| {
            writable
                && authorize_change(
                    &self.snippet,
                    &request.actor,
                    self.project.as_ref(),
                    access,
                    false,
                )
                .is_ok()
        };
        Ok(SnippetPermissions {
            delete_snippet: allowed(Access::Remove),
            update_snippet: allowed(Access::Edit),
        })
    }

    async fn visibility_level(&self) -> Result<VisibilityLevelsEnum> {
        match self.snippet.visibility.as_str() {
            "private" => Ok(VisibilityLevelsEnum::Private),
            "internal" => Ok(VisibilityLevelsEnum::Internal),
            "public" => Ok(VisibilityLevelsEnum::Public),
            _ => Err(Error::new("Invalid snippet visibility")),
        }
    }

    async fn web_url(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        snippet_url(&request.app, self.project_path(), self.snippet.id)
            .map(Into::into)
            .map_err(graphql_error)
    }

    async fn http_url_to_repo(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let request = ctx.data::<ApiRequest>()?;
        http_git_url(&request.app, self.project_path(), self.snippet.id)
            .map(|url| Some(url.into()))
            .map_err(graphql_error)
    }

    #[graphql(complexity = "10 * child_complexity")]
    async fn blobs(
        &self,
        paths: Option<Vec<String>>,
        first: Option<i32>,
        after: Option<String>,
    ) -> Result<SnippetBlobConnection> {
        let limit = v4::graphql::page_size(first, 100)? as usize;
        let offset = after
            .as_deref()
            .map(OpaqueCursor::<usize>::decode_cursor)
            .transpose()?
            .map_or(0, |c| c.0);
        let paths = paths
            .filter(|paths| !paths.is_empty())
            .unwrap_or_else(|| self.snippet.file_paths.clone());
        let visible: Vec<_> = paths
            .iter()
            .filter(|path| self.snippet.file_paths.contains(path))
            .collect();
        let start = offset.min(visible.len());
        let end = start.saturating_add(limit).min(visible.len());
        let nodes: Vec<_> = visible[start..end]
            .iter()
            .copied()
            .map(|path| SnippetBlob {
                repo_id: self.snippet.repo_id,
                head: self.snippet.head.clone(),
                path: path.clone(),
                snippet_id: self.snippet.id,
                project_path: self.project_path().map(str::to_owned),
                bytes: OnceCell::new(),
            })
            .collect();
        // Distinct file names can normalize to the same UTF-8 path. CE
        // preserves repeated nodes but flags the ambiguity for the UI.
        let mut seen = std::collections::HashSet::new();
        Ok(SnippetBlobConnection {
            page_info: PageInfo {
                has_previous_page: start > 0,
                has_next_page: end < visible.len(),
                start_cursor: (end > start).then(|| OpaqueCursor(start + 1).encode_cursor()),
                end_cursor: (end > start).then(|| OpaqueCursor(end).encode_cursor()),
            },
            has_unretrievable_blobs: visible.len() != paths.len()
                || paths.iter().any(|path| !seen.insert(path)),
            nodes,
        })
    }
}

#[derive(SimpleObject)]
struct SnippetPermissions {
    delete_snippet: bool,
    update_snippet: bool,
}

#[derive(SimpleObject)]
struct SnippetBlobConnection {
    page_info: PageInfo,
    nodes: Vec<SnippetBlob>,
    has_unretrievable_blobs: bool,
}

struct SnippetBlob {
    repo_id: Uuid,
    head: String,
    path: String,
    snippet_id: i64,
    project_path: Option<String>,
    bytes: OnceCell<Vec<u8>>,
}

impl SnippetBlob {
    async fn bytes(&self, ctx: &Context<'_>) -> Result<&[u8]> {
        self.bytes
            .get_or_try_init(|| async {
                let request = ctx.data::<ApiRequest>()?;
                let repo = Repo::authorized(
                    &request.app,
                    request.actor.clone(),
                    self.repo_id,
                    Permission::Read,
                )
                .map_err(graphql_error)?;
                blob(&repo, &self.head, &self.path)
                    .await
                    .map_err(graphql_error)
            })
            .await
            .map(Vec::as_slice)
    }

    async fn text(&self, ctx: &Context<'_>) -> Result<Option<&str>> {
        let bytes = self.bytes(ctx).await?;
        Ok((!bytes.contains(&0))
            .then(|| str::from_utf8(bytes).ok())
            .flatten())
    }
}

#[derive(Clone, Copy, Enum, Eq, PartialEq)]
#[graphql(name = "BlobViewerType")]
enum ViewerType {
    #[graphql(name = "simple")]
    Simple,
    #[graphql(name = "rich")]
    Rich,
}

#[derive(SimpleObject)]
struct SnippetBlobViewer {
    collapsed: bool,
    render_error: Option<String>,
    too_large: bool,
    #[graphql(name = "type")]
    kind: ViewerType,
    file_type: &'static str,
}

#[Object]
impl SnippetBlob {
    async fn path(&self) -> &str {
        &self.path
    }

    async fn name(&self) -> &str {
        self.path.rsplit('/').next().unwrap_or(&self.path)
    }

    async fn raw_path(&self, ctx: &Context<'_>) -> Result<String> {
        let request = ctx.data::<ApiRequest>()?;
        raw_url(
            &request.app,
            self.project_path.as_deref(),
            self.snippet_id,
            "main",
            &self.path,
        )
        .map(|url| url.path().to_owned())
        .map_err(graphql_error)
    }

    async fn size(&self, ctx: &Context<'_>) -> Result<usize> {
        Ok(self.bytes(ctx).await?.len())
    }

    async fn binary(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self.text(ctx).await?.is_none())
    }

    async fn rendered_as_text(&self, ctx: &Context<'_>) -> Result<bool> {
        Ok(self.text(ctx).await?.is_some())
    }

    async fn external_storage(&self) -> Option<&str> {
        None
    }

    async fn simple_viewer(&self, ctx: &Context<'_>) -> Result<SnippetBlobViewer> {
        let text = self.text(ctx).await?;
        Ok(SnippetBlobViewer {
            collapsed: false,
            render_error: None,
            too_large: text.is_some_and(|text| text.len() > 1024 * 1024),
            kind: ViewerType::Simple,
            file_type: if text.is_some() { "text" } else { "download" },
        })
    }

    async fn rich_viewer(&self, ctx: &Context<'_>) -> Result<Option<SnippetBlobViewer>> {
        if !markdown::supports_path(&self.path) {
            return Ok(None);
        }
        let text = self.text(ctx).await?;
        Ok(text.map(|text| SnippetBlobViewer {
            collapsed: false,
            render_error: None,
            too_large: !markdown::supports_size(text.len() as u64),
            kind: ViewerType::Rich,
            file_type: "markup",
        }))
    }

    #[graphql(complexity = 10)]
    async fn plain_data(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        self.text(ctx)
            .await?
            .map(|text| {
                plain_lines(text, MAX_CONTENT)
                    .ok_or_else(|| Error::new("Snippet file is too large to display"))
            })
            .transpose()
    }

    #[graphql(complexity = 10)]
    async fn rich_data(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        if !markdown::supports_path(&self.path) {
            return Ok(None);
        }
        Ok(markdown::source(self.bytes(ctx).await?).map(|text| {
            format!(
                "<div class=\"file-content js-markup-content md\">\n{}</div>\n",
                markdown::render(text)
            )
        }))
    }
}

pub(in crate::v4) async fn content(
    ctx: &Context<'_>,
    ids: Option<Vec<SnippetId>>,
    project_id: Option<ProjectId>,
    first: i32,
) -> Result<SnippetConnection> {
    let request = ctx.data::<ApiRequest>()?;
    let project_route = project_id
        .as_ref()
        .map(|project| project.number().to_string());
    let mut nodes = Vec::new();
    if first == 0 {
        return Ok(SnippetConnection { nodes });
    }
    if let Some(ids) = ids {
        if ids.len() > 100 {
            return Err(Error::new("Too many snippet IDs"));
        }
        for id in ids {
            let scope = match (id.project, project_route.as_deref()) {
                (true, Some(project)) => LookupScope::Project(project),
                (true, None) => LookupScope::GlobalApi,
                (false, None) => LookupScope::Personal,
                (false, Some(_)) => continue,
            };
            match lookup(&request.app, &request.actor, id.number, scope, Access::Read).await {
                Ok((project, snippet)) if project.is_some() == id.project => {
                    nodes.push(SnippetNode {
                        id,
                        snippet,
                        project,
                    });
                    if nodes.len() == first as usize {
                        break;
                    }
                }
                Ok(_) => (),
                Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {
                    ()
                }
                Err(error) => return Err(graphql_error(error)),
            }
        }
    } else {
        let scope = if project_route.is_some() {
            super::Scope::Project
        } else {
            super::Scope::All
        };
        let filter = super::Filter {
            paging: v4::Pagination {
                page: None,
                per_page: Some(first.to_string()),
            },
            created_after: None,
            created_before: None,
        };
        let rows = match super::page_rows(
            &request.app,
            &request.actor,
            filter,
            scope,
            project_route.as_deref(),
            None,
        )
        .await
        {
            Ok((_, rows, _)) => rows,
            Err(error) if matches!(error.0, StatusCode::NOT_FOUND | StatusCode::FORBIDDEN) => {
                Vec::new()
            }
            Err(error) => return Err(graphql_error(error)),
        };
        for row in rows {
            let project = match (
                row.project_id,
                row.project_api_id,
                row.project_path,
                row.project_level,
            ) {
                (Some(id), Some(api_id), Some(path), Some(level)) => Some(ProjectScope {
                    id,
                    api_id,
                    path,
                    level,
                }),
                (None, None, None, None) => None,
                _ => return Err(Error::new("Invalid project scope")),
            };
            nodes.push(SnippetNode {
                id: SnippetId {
                    number: row.snippet.id,
                    project: project.is_some(),
                },
                snippet: row.snippet,
                project,
            });
        }
    }
    Ok(SnippetConnection { nodes })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_text_lines_keep_native_ids_and_escaped_content() {
        assert_eq!(
            plain_lines("one <two> & three\r\n\r\nfour\n", MAX_CONTENT).unwrap(),
            concat!(
                "<span id=\"LC1\" class=\"line\" data-lang=\"plaintext\">one &lt;two&gt; &amp; three</span>\n",
                "<span id=\"LC2\" class=\"line\" data-lang=\"plaintext\"></span>\n",
                "<span id=\"LC3\" class=\"line\" data-lang=\"plaintext\">four</span>",
            )
        );
        assert!(plain_lines(&"\n".repeat(MAX_CONTENT / 30), MAX_CONTENT).is_none());
    }
}
