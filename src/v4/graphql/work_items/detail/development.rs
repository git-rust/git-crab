use crate::{
    access::internal,
    issue_closures,
    repository::{LIST_LIMIT, Repo},
    v4::{
        Project,
        graphql::{
            ProjectObject,
            blob_merge_requests::State,
            mr_list::{self, MergeRequestConnection, MergeRequestObject},
        },
        merge_requests::{self, Row},
    },
};
use async_graphql::{Context, ID, Object, Result, SimpleObject};
use std::{collections::HashSet, sync::Arc};
use tokio::sync::OnceCell;
use uuid::Uuid;

use super::{ApiRequest, WidgetType, graphql_error};

const RELATED_LIMIT: i64 = 100;

pub(super) struct WorkItemWidgetDevelopment {
    project: Project,
    issue_id: i64,
    iid: i64,
    open: bool,
    relations: OnceCell<Option<Relations>>,
    closing: OnceCell<Vec<Closing>>,
}

struct Relations {
    repo: Arc<Repo>,
    reviews: Vec<(Row, State)>,
}

struct Closing {
    index: usize,
    from_description: bool,
}

impl WorkItemWidgetDevelopment {
    pub(super) fn new(project: Project, issue_id: i64, iid: i64, open: bool) -> Self {
        Self {
            project,
            issue_id,
            iid,
            open,
            relations: OnceCell::new(),
            closing: OnceCell::new(),
        }
    }

    async fn relations(&self, request: &ApiRequest) -> Result<Option<&Relations>> {
        self.relations
            .get_or_try_init(|| async {
                let project = ProjectObject::new(self.project.clone());
                let Some((_, repo)) = mr_list::readable_repository(request, &project).await? else {
                    return Ok(None);
                };
                let (related, _) =
                    merge_requests::related_rows(&request.app, &repo, self.iid, RELATED_LIMIT, 0)
                        .await
                        .map_err(graphql_error)?;
                let states = merge_requests::states(&request.app.db, &repo)
                    .await
                    .map_err(graphql_error)?;
                let reviews = related
                    .into_iter()
                    .map(|row| {
                        let state = match states.get(&row.id).copied() {
                            Some("merged") => State::Merged,
                            Some("closed") => State::Closed,
                            _ => State::Opened,
                        };
                        (row, state)
                    })
                    .collect();
                Ok::<_, async_graphql::Error>(Some(Relations {
                    repo: Arc::new(repo),
                    reviews,
                }))
            })
            .await
            .map(Option::as_ref)
    }

    async fn closing(&self, request: &ApiRequest, relations: &Relations) -> Result<&[Closing]> {
        self.closing
            .get_or_try_init(|| async {
                let settled: Vec<Uuid> = sqlx::query_scalar(
                    "SELECT review_id FROM merge_closing_links WHERE issue_id=$1",
                )
                .bind(self.issue_id)
                .fetch_all(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
                let settled: HashSet<_> = settled.into_iter().collect();
                let links: Vec<Uuid> = sqlx::query_scalar(
                    "SELECT review_id FROM review_work_items WHERE issue_id=$1 AND closes",
                )
                .bind(self.issue_id)
                .fetch_all(&request.app.db)
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
                let explicit: HashSet<_> = links.into_iter().collect();
                let mut closing = Vec::new();
                for (index, (row, state)) in relations.reviews.iter().enumerate() {
                    let from_description =
                        issue_closures::references(&row.description).contains(&self.iid);
                    let mut closes = settled.contains(&row.id);
                    if !closes
                        && !row.historical
                        && *state == State::Opened
                        && row.target_branch == self.project.default_branch
                    {
                        closes = explicit.contains(&row.id)
                            || from_description
                            || issue_closures::references(&row.title).contains(&self.iid);
                        if !closes {
                            let status = row
                                .status(&request.app, &relations.repo)
                                .await
                                .map_err(graphql_error)?;
                            closes = issue_closures::candidates(
                                &relations.repo,
                                &row.title,
                                &row.description,
                                status.revisions.as_ref(),
                            )
                            .await
                            .map_err(graphql_error)?
                            .contains(&self.iid);
                        }
                    }
                    if closes {
                        closing.push(Closing {
                            index,
                            from_description,
                        });
                    }
                }
                Ok::<_, async_graphql::Error>(closing)
            })
            .await
            .map(Vec::as_slice)
    }

    fn review(&self, relations: &Relations, index: usize) -> MergeRequestObject {
        let (row, state) = &relations.reviews[index];
        MergeRequestObject::new(
            row.clone(),
            self.project.clone(),
            Arc::clone(&relations.repo),
            *state,
            None,
        )
    }
}

#[derive(SimpleObject)]
struct WorkItemClosingMergeRequestConnection {
    count: i32,
    nodes: Vec<WorkItemClosingMergeRequest>,
}

#[derive(SimpleObject)]
struct WorkItemClosingMergeRequest {
    id: ID,
    from_mr_description: bool,
    merge_request: MergeRequestObject,
}

#[derive(SimpleObject)]
struct WorkItemRelatedBranchConnection {
    nodes: Vec<WorkItemRelatedBranch>,
}

#[derive(SimpleObject)]
struct WorkItemRelatedBranch {
    name: String,
    compare_path: String,
}

#[Object]
impl WorkItemWidgetDevelopment {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::Development
    }

    async fn will_auto_close_by_merge_request(&self, ctx: &Context<'_>) -> Result<bool> {
        if !self.open {
            return Ok(false);
        }
        let request = ctx.data::<ApiRequest>()?;
        let Some(relations) = self.relations(request).await? else {
            return Ok(false);
        };
        Ok(self
            .closing(request, relations)
            .await?
            .iter()
            .any(|link| relations.reviews[link.index].1 == State::Opened))
    }

    async fn closing_merge_requests_count(&self, ctx: &Context<'_>) -> Result<i32> {
        let request = ctx.data::<ApiRequest>()?;
        let Some(relations) = self.relations(request).await? else {
            return Ok(0);
        };
        Ok(self.closing(request, relations).await?.len() as i32)
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn closing_merge_requests(
        &self,
        ctx: &Context<'_>,
    ) -> Result<WorkItemClosingMergeRequestConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let mut nodes = Vec::new();
        if let Some(relations) = self.relations(request).await? {
            nodes = self
                .closing(request, relations)
                .await?
                .iter()
                .map(|link| {
                    let review = &relations.reviews[link.index].0;
                    WorkItemClosingMergeRequest {
                        // The stored relationship uses the review and issue as its primary key.
                        id: ID(format!(
                            "gid://gitlab/MergeRequestIssue/{}-{}",
                            review.api_id, self.issue_id
                        )),
                        from_mr_description: link.from_description,
                        merge_request: self.review(relations, link.index),
                    }
                })
                .collect();
        }
        Ok(WorkItemClosingMergeRequestConnection {
            count: nodes.len() as i32,
            nodes,
        })
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn related_merge_requests(&self, ctx: &Context<'_>) -> Result<MergeRequestConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let nodes = match self.relations(request).await? {
            Some(relations) => (0..relations.reviews.len())
                .map(|index| self.review(relations, index))
                .collect(),
            None => Vec::new(),
        };
        Ok(MergeRequestConnection::from_nodes(nodes))
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn related_branches(&self, ctx: &Context<'_>) -> Result<WorkItemRelatedBranchConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let Some(relations) = self.relations(request).await? else {
            return Ok(WorkItemRelatedBranchConnection { nodes: Vec::new() });
        };
        let prefix = format!("{}-", self.iid);
        let raw = relations
            .repo
            .read(
                &[
                    "for-each-ref",
                    "--sort=refname",
                    "--format=%(refname:strip=2)",
                    &format!("refs/heads/{prefix}*"),
                ],
                LIST_LIMIT,
            )
            .await
            .map_err(graphql_error)?;
        let distinct: HashSet<_> = relations
            .reviews
            .iter()
            .map(|(row, _)| row.source_branch.as_str())
            .collect();
        let compare = crate::v4::web_repository::stock_shell::with_path(
            &request.app.origin,
            self.project
                .owner
                .split('/')
                .chain([self.project.name.as_str(), "-", "compare"]),
        )
        .map_err(graphql_error)?;
        let mut nodes = Vec::new();
        for name in raw
            .split(|byte| *byte == b'\n')
            .filter_map(|bytes| std::str::from_utf8(bytes).ok())
        {
            let Some(suffix) = name.strip_prefix(&prefix) else {
                continue;
            };
            if distinct.contains(name)
                || suffix.split_once('-').is_some_and(|(version, tail)| {
                    !version.is_empty()
                        && version.bytes().all(|byte| byte.is_ascii_digit())
                        && tail
                            .as_bytes()
                            .get(..b"stable".len())
                            .is_some_and(|prefix| prefix.eq_ignore_ascii_case(b"stable"))
                })
            {
                continue;
            }
            let mut query = url::form_urlencoded::Serializer::new(String::new());
            query
                .append_pair("from", &self.project.default_branch)
                .append_pair("to", name);
            nodes.push(WorkItemRelatedBranch {
                name: name.to_owned(),
                compare_path: format!("{}?{}", compare.path(), query.finish()),
            });
        }
        Ok(WorkItemRelatedBranchConnection { nodes })
    }
}
