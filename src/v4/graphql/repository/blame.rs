use super::last_commit::Commit;
use crate::{
    access::internal,
    repository::{LIST_LIMIT, Repo},
    v4::{
        files::blame::{commit_metadata, read_spans},
        graphql::{ApiRequest, graphql_error, pipeline_header::PipelineUser},
        web_history::authors,
    },
};
use async_graphql::{Context, Error, Result, SimpleObject};
use axum::http::StatusCode;
use chrono::{DateTime, Utc};
use std::{io::Write, sync::Arc};
use tempfile::NamedTempFile;

pub(super) struct Source {
    pub repo: Arc<Repo>,
    pub default_branch: String,
    pub commit: String,
}

#[derive(SimpleObject)]
pub(super) struct Blame {
    first_line: String,
    groups: Vec<Group>,
}

#[derive(SimpleObject)]
#[graphql(name = "Groups")]
struct Group {
    lineno: usize,
    span: usize,
    commit: Commit,
    commit_data: CommitData,
    previous_path: Option<String>,
}

#[derive(SimpleObject)]
struct CommitData {
    age_map_class: String,
    previous_blame_path: Option<String>,
}

impl Source {
    async fn ignore_revisions(&self) -> Result<(NamedTempFile, String)> {
        let revision = format!("refs/heads/{}:.git-blame-ignore-revs", self.default_branch);
        let content = self
            .repo
            .output(&["cat-file", "blob", &revision], 1024 * 1024)
            .await
            .map_err(graphql_error)?
            .ok_or_else(|| {
                Error::new(format!(
                    "Could not resolve ignore-revisions file (`{revision}`)."
                ))
            })?;
        let mut file = NamedTempFile::new().map_err(|error| graphql_error(internal(error)))?;
        file.write_all(&content)
            .map_err(|error| graphql_error(internal(error)))?;
        Ok((file, revision))
    }

    pub(super) async fn blame(
        &self,
        ctx: &Context<'_>,
        path: &str,
        oid: &str,
        first: i32,
        last: i32,
        ignore_revs: bool,
    ) -> Result<Blame> {
        if first < 1 || last < 1 {
            return Err(Error::new(
                "`from_line` and `to_line` must be greater than or equal to 1",
            ));
        }
        if last < first || last - first >= 1000 {
            return Err(Error::new(
                "`to_line` must be greater than or equal to `from_line` and smaller than `from_line` + 1000",
            ));
        }
        let mut response = Blame {
            first_line: first.to_string(),
            groups: Vec::new(),
        };
        let bytes = self
            .repo
            .read(&["cat-file", "blob", oid], LIST_LIMIT)
            .await
            .map_err(graphql_error)?;
        let total = bytes.iter().filter(|byte| **byte == b'\n').count()
            + usize::from(bytes.last().is_some_and(|byte| *byte != b'\n'));
        let first = first as usize;
        let last = (last as usize).min(total);
        if first > last {
            return Ok(response);
        }
        let ignore = if ignore_revs {
            Some(self.ignore_revisions().await?)
        } else {
            None
        };
        let ignore_path = ignore
            .as_ref()
            .map(|(file, _)| {
                file.path()
                    .to_str()
                    .ok_or_else(|| graphql_error(internal("invalid temporary blame path")))
            })
            .transpose()?;
        let ranges = read_spans(&self.repo, &self.commit, path, first, last, ignore_path)
            .await
            .map_err(|error| {
                if let Some((_, revision)) = ignore.as_ref()
                    && error.0 == StatusCode::NOT_FOUND
                {
                    return Error::new(format!(
                        "The ignore-revisions file (`{revision}`) contains invalid revisions."
                    ));
                }
                graphql_error(error)
            })?;
        let metadata = commit_metadata(&self.repo, &ranges)
            .await
            .map_err(graphql_error)?;
        let project_url = self
            .repo
            .project_url
            .as_ref()
            .ok_or_else(|| graphql_error(internal("missing project URL")))?;
        let request = ctx.data::<ApiRequest>()?;
        let accounts = if ctx
            .look_ahead()
            .field("groups")
            .field("commit")
            .field("author")
            .exists()
        {
            let rows = metadata.values().cloned().collect::<Vec<_>>();
            authors(&request.app, &rows).await.map_err(graphql_error)?
        } else {
            Default::default()
        };
        let project_created: DateTime<Utc> =
            sqlx::query_scalar("SELECT created_at FROM forge_projects WHERE id=$1")
                .bind(self.repo.id)
                .fetch_one(&request.app.db)
                .await
                .map_err(|error| graphql_error(internal(error)))?;
        let now = Utc::now();
        let dates = |value: &serde_json::Value| {
            value["committed_date"]
                .as_str()
                .and_then(|date| DateTime::parse_from_rfc3339(date).ok())
                .map(|date| date.with_timezone(&Utc))
        };
        let oldest = metadata
            .values()
            .filter_map(dates)
            .chain([project_created])
            .min()
            .unwrap_or(project_created);
        let duration = (now - oldest).num_days().max(0);
        for (lineno, span) in ranges {
            if let Some(last) = response.groups.last_mut()
                && last.commit.sha == span.id
                && last.lineno + last.span == lineno
            {
                last.span += span.len;
                continue;
            }
            let row = metadata
                .get(&span.id)
                .ok_or_else(|| graphql_error(internal("missing blame commit")))?;
            let mut commit = Commit::from_metadata(&span.id, self.repo.id, project_url.path(), row)
                .ok_or_else(|| graphql_error(internal("invalid blame commit metadata")))?;
            commit.author = row["author_email"]
                .as_str()
                .and_then(|email| accounts.get(&email.to_lowercase()))
                .map(|(id, name, display)| {
                    PipelineUser::account(&request.app, *id, name.clone(), display.clone())
                });
            let previous_blame_path = row["parent_ids"]
                .get(0)
                .and_then(|parent| parent.as_str())
                .zip(span.previous_path.as_deref())
                .map(|(parent, path)| {
                    let mut url = project_url.clone();
                    url.path_segments_mut()
                        .map_err(|_| graphql_error(internal("invalid project URL")))?
                        .extend(["-", "blob", parent])
                        .extend(path.split('/'));
                    url.query_pairs_mut().append_pair("blame", "1");
                    Ok::<_, Error>(url[url::Position::BeforePath..].to_owned())
                })
                .transpose()?;
            let days = dates(row).map_or(0, |date| (now - date).num_days().max(0));
            let age = days
                .saturating_mul(10)
                .checked_div(duration)
                .unwrap_or_default()
                .min(9);
            response.groups.push(Group {
                lineno,
                span: span.len,
                commit,
                previous_path: span.previous_path,
                commit_data: CommitData {
                    age_map_class: format!("blame-commit-age-{age}"),
                    previous_blame_path,
                },
            });
        }
        Ok(response)
    }
}
