use super::{RepositoryObject, last_commit::Commit, resolve};
use crate::{
    access::{WebError, internal},
    repository::{clean_path, reference_names},
    v4::{
        graphql::{ApiRequest, Time, graphql_error, pipeline_header::PipelineUser},
        history::{CommitOrder as WalkOrder, HistoryQuery, web_commits_filtered},
        web_history::{authors, tags},
    },
};
use async_graphql::{
    Context, Enum, Error, InputValueError, InputValueResult, Result, Scalar, ScalarType,
    SimpleObject, Value, connection::PageInfo,
};
use axum::http::StatusCode;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum CommitOrder {
    Topo,
    Date,
}

pub(super) struct UntrustedRegexp(String);

#[Scalar(name = "UntrustedRegexp")]
impl ScalarType for UntrustedRegexp {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        if value.len() > 1024 || value.contains('\0') {
            return Err(InputValueError::custom("Invalid commit message pattern"));
        }
        regex::Regex::new(&value).map_err(InputValueError::custom)?;
        Ok(Self(value))
    }

    fn to_value(&self) -> Value {
        Value::String(self.0.clone())
    }
}

#[derive(Serialize, Deserialize)]
struct Cursor {
    commit_id: String,
}

impl Cursor {
    fn decode(value: &str) -> Result<Self> {
        if value.len() > 256 {
            return Err(Error::new("Invalid commit cursor"));
        }
        let decode = |bytes: &[u8]| {
            STANDARD
                .decode(bytes)
                .map_err(|_| Error::new("Invalid commit cursor"))
        };
        let bytes = decode(&decode(value.as_bytes())?)?;
        let cursor: Self =
            serde_json::from_slice(&bytes).map_err(|_| Error::new("Invalid commit cursor"))?;
        if cursor.commit_id.len() != 40
            || !cursor
                .commit_id
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit())
        {
            return Err(Error::new("Invalid commit cursor"));
        }
        Ok(cursor)
    }

    fn encode(sha: &str) -> String {
        let cursor = Self {
            commit_id: sha.to_owned(),
        };
        let bytes = serde_json::to_vec(&cursor).expect("commit cursor is serializable");
        STANDARD.encode(STANDARD.encode(bytes))
    }
}

#[derive(SimpleObject)]
#[graphql(name = "CommitConnection")]
pub(in crate::v4::graphql) struct CommitConnection {
    nodes: Vec<Commit>,
    page_info: PageInfo,
}

impl CommitConnection {
    fn empty() -> Self {
        Self::complete(Vec::new())
    }

    pub(in crate::v4::graphql) fn complete(nodes: Vec<Commit>) -> Self {
        let start_cursor = nodes.first().map(|commit| Cursor::encode(&commit.sha));
        let end_cursor = nodes.last().map(|commit| Cursor::encode(&commit.sha));
        Self {
            nodes,
            page_info: PageInfo {
                has_previous_page: false,
                has_next_page: false,
                start_cursor,
                end_cursor,
            },
        }
    }
}

pub(super) struct Filters {
    pub(super) path: Option<String>,
    pub(super) author: Option<String>,
    pub(super) query: Option<UntrustedRegexp>,
    pub(super) committed_after: Option<Time>,
    pub(super) committed_before: Option<Time>,
    pub(super) first_parent: Option<bool>,
    pub(super) order: Option<CommitOrder>,
}

pub(super) async fn list(
    ctx: &Context<'_>,
    repository: &RepositoryObject,
    reference: &str,
    first: Option<i32>,
    after: Option<&str>,
    filters: Filters,
) -> Result<Option<CommitConnection>> {
    let limit = first.unwrap_or(100).clamp(0, 100) as u32;
    if limit == 0 {
        return Ok(Some(CommitConnection::empty()));
    }
    let repo = &repository.repo;
    let tip = match resolve(repo, Some(reference)).await {
        Ok(tip) => tip,
        Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    let cursor = after.map(Cursor::decode).transpose()?;
    let mut query = HistoryQuery::default();
    query.path = filters
        .path
        .unwrap_or_default()
        .trim_start_matches('/')
        .to_owned();
    clean_path(&query.path).map_err(graphql_error)?;
    if filters
        .author
        .as_ref()
        .is_some_and(|author| author.len() > 1024 || author.contains('\0'))
    {
        return Err(Error::new("Invalid commit author pattern"));
    }
    query.author = filters.author;
    query.message_pattern = filters.query.map(|pattern| pattern.0);
    query.ignore_case = true;
    query.since = filters.committed_after.map(|date| date.0);
    query.until = filters.committed_before.map(|date| date.0);
    query.follow = Some(!query.path.is_empty());
    query.first_parent = filters.first_parent.unwrap_or_default();
    query.order = match filters.order {
        Some(CommitOrder::Topo) => WalkOrder::Topo,
        _ => WalkOrder::Default,
    };
    let (rows, has_next_page) = web_commits_filtered(
        repo,
        &tip,
        &query,
        limit,
        0,
        cursor.as_ref().map(|cursor| cursor.commit_id.as_str()),
    )
    .await
    .map_err(graphql_error)?;
    let request = ctx.data::<ApiRequest>()?;
    let path = repo
        .project_url
        .as_ref()
        .ok_or_else(|| graphql_error(internal("missing project URL")))?;
    let fields = ctx.look_ahead().field("nodes");
    let mut tags_by_commit = if fields.field("tags").exists() {
        tags(repo).await.map_err(graphql_error)?
    } else {
        HashMap::new()
    };
    let accounts = if fields.field("author").exists() {
        authors(&request.app, &rows).await.map_err(graphql_error)?
    } else {
        HashMap::new()
    };
    let nodes = rows
        .iter()
        .map(|row| {
            let sha = row["id"]
                .as_str()
                .ok_or_else(|| graphql_error(internal("missing commit ID")))?;
            let mut commit = Commit::from_metadata(sha, repo.id, path.path(), row)
                .ok_or_else(|| graphql_error(internal("invalid commit metadata")))?;
            commit.tags = tags_by_commit.remove(sha).unwrap_or_default();
            commit.author = row["author_email"]
                .as_str()
                .and_then(|email| accounts.get(&email.to_lowercase()))
                .map(|(id, username, name)| {
                    PipelineUser::account(&request.app, *id, username.clone(), name.clone())
                });
            Ok::<_, Error>(commit)
        })
        .collect::<Result<Vec<_>>>()?;
    let nodes = if fields.field("signature").exists() {
        let app = &request.app;
        stream::iter(nodes.into_iter().map(|mut commit| async move {
            commit.load_signature(app, repo).await?;
            Ok::<_, Error>(commit)
        }))
        .buffered(4)
        .try_collect()
        .await?
    } else {
        nodes
    };
    let end_cursor = rows
        .last()
        .filter(|_| has_next_page)
        .and_then(|row| row["id"].as_str())
        .map(Cursor::encode);
    Ok(Some(CommitConnection {
        nodes,
        page_info: PageInfo {
            has_previous_page: false,
            has_next_page,
            start_cursor: None,
            end_cursor,
        },
    }))
}

pub(super) async fn branch_names(
    repository: &RepositoryObject,
    pattern: &str,
    offset: i32,
    limit: i32,
) -> Result<Vec<String>> {
    if pattern.len() > 1024 {
        return Err(Error::new("Branch search pattern is too long"));
    }
    let wildcard = regex::escape(pattern).replace(r"\*", ".*");
    let matcher = regex::Regex::new(&format!("^{wildcard}$"))?;
    let mut names = reference_names(&repository.repo)
        .await
        .map_err(graphql_error)?
        .into_iter()
        .filter_map(|name| name.strip_prefix("refs/heads/").map(str::to_owned))
        .filter(|name| matcher.is_match(name))
        .collect::<Vec<_>>();
    // Git returns sorted refs. CE moves the matching default branch to
    // the front before applying the caller's offset.
    if let Some(i) = names
        .iter()
        .position(|name| name == &repository.default_branch)
    {
        names[..=i].rotate_right(1);
    }
    Ok(names
        .into_iter()
        .skip(offset.max(0) as usize)
        .take(limit.clamp(0, 100) as usize)
        .collect())
}

#[cfg(test)]
#[test]
fn decodes_the_pinned_ce_commit_cursor() {
    let expected = "d1ad5bdae997fdc3fd457149ae0bbb9143d167c7";
    let cursor = "ZXlKamIyMXRhWFJmYVdRaU9pSmtNV0ZrTldKa1lXVTVPVGRtWkdNelptUTBOVGN4TkRsaFpUQmlZbUk1TVRRelpERTJOMk0zSW4wPQ==";
    assert_eq!(Cursor::decode(cursor).unwrap().commit_id, expected);
    assert_eq!(Cursor::encode(expected), cursor);
}
