use super::{ApiRequest, MergeRequestObject, Pagination, graphql_error, internal};
use crate::{
    access::{Permission, authenticated_v4},
    issue_closures, reviews,
    v4::{
        graphql::{
            DENIED,
            work_items::{WorkItemId, create::global_id, detail},
        },
        merge_requests, repository_for,
    },
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, InputObject, NewType, Result, SimpleObject,
    connection::{Connection, Edge, OpaqueCursor},
};

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(in crate::v4::graphql) enum MergeRequestWorkItemLinkType {
    Closes,
    Mentioned,
    Related,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(in crate::v4::graphql) struct MergeRequestWorkItemRelation {
    id: ID,
    link_type: MergeRequestWorkItemLinkType,
    from_mr_description: bool,
    #[graphql(skip)]
    issue_id: i64,
}

#[ComplexObject]
impl MergeRequestWorkItemRelation {
    async fn work_item(&self, ctx: &Context<'_>) -> Result<Option<detail::WorkItem>> {
        detail::read_global(ctx, self.issue_id).await
    }
}

pub(super) type Relations = Connection<OpaqueCursor<i64>, MergeRequestWorkItemRelation>;

pub(super) async fn list(
    ctx: &Context<'_>,
    mr: &MergeRequestObject,
    types: Vec<MergeRequestWorkItemLinkType>,
    mut page: Pagination,
) -> Result<Relations> {
    use MergeRequestWorkItemLinkType::{Closes, Mentioned, Related};
    if page.last.is_none() && page.first.is_none() {
        page.first = Some(100);
    }
    let window = super::super::Window::new(page)?;
    let request = ctx.data::<ApiRequest>()?;
    let row = &mr.row;
    let (closing, mentions) = if row.target_branch == mr.project.default_branch {
        let status = mr.status(request).await?;
        let closing = issue_closures::candidates(
            &mr.repo,
            &row.title,
            &row.description,
            status.revisions.as_ref(),
        )
        .await
        .map_err(graphql_error)?;
        (
            closing,
            issue_closures::mentioned(&format!("{}\n\n{}", row.title, row.description)),
        )
    } else {
        (Vec::new(), Vec::new())
    };
    // Authorize before paginating. A hidden work item must not leave a visible
    // relation ID, a null node, or a gap in the sequence of cursors.
    let rows: Vec<(i64, bool, Option<i64>)> = sqlx::query_as(
        "WITH candidates AS (
            SELECT i.id,i.iid,(i.iid=ANY($3) OR l.issue_id IS NOT NULL OR w.closes IS TRUE) AS closes,
                   w.id AS link
            FROM forge_readable_issues($1,$2) i
            LEFT JOIN merge_closing_links l ON l.issue_id=i.id AND l.review_id=$5
            LEFT JOIN review_work_items w ON w.issue_id=i.id AND w.review_id=$5
            WHERE i.iid=ANY($3) OR i.iid=ANY($4) OR l.issue_id IS NOT NULL OR w.id IS NOT NULL
         )
         SELECT id,closes,link FROM candidates WHERE (closes AND $6) OR (NOT closes AND
             ((link IS NULL AND $7) OR (link IS NOT NULL AND $8)))
         ORDER BY closes,CASE WHEN NOT closes THEN array_position($4,iid) END DESC,id DESC",
    )
    .bind(&request.actor)
    .bind(mr.project.id)
    .bind(&closing)
    .bind(&mentions)
    .bind(row.id)
    .bind(types.is_empty() || types.contains(&Closes))
    .bind(types.is_empty() || types.contains(&Mentioned))
    .bind(types.is_empty() || types.contains(&Related))
    .fetch_all(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let total = rows.len() as i64;
    let (start, size) = window.bounds(total);
    let mut connection = Connection::new(start > 0, start + size < total);
    for (index, (issue_id, closes, link)) in rows
        .into_iter()
        .enumerate()
        .skip(start as usize)
        .take(size as usize)
    {
        connection.edges.push(Edge::new(
            OpaqueCursor(index as i64),
            MergeRequestWorkItemRelation {
                id: link.map(link_id).unwrap_or_else(|| {
                    ID(format!(
                        "gid://gitlab/MergeRequestIssue/{}-{issue_id}",
                        row.api_id
                    ))
                }),
                link_type: if closes {
                    Closes
                } else if link.is_some() {
                    Related
                } else {
                    Mentioned
                },
                from_mr_description: link.is_none(),
                issue_id,
            },
        ));
    }
    Ok(connection)
}

fn link_id(id: i64) -> ID {
    ID(format!("gid://gitlab/MergeRequestIssue/{id}"))
}

#[derive(InputObject)]
struct Target {
    project_path: ID,
    iid: String,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestCreateWorkItemRelationsInput {
    #[graphql(flatten)]
    target: Target,
    work_item_ids: Vec<WorkItemId>,
    link_type: Option<MergeRequestWorkItemLinkType>,
}

#[derive(NewType)]
#[graphql(name = "MergeRequestsClosingIssuesID")]
struct RelationId(ID);

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestDestroyWorkItemRelationsInput {
    #[graphql(flatten)]
    target: Target,
    ids: Vec<RelationId>,
}

#[derive(SimpleObject)]
#[graphql(name = "MergeRequestCreateWorkItemRelationsPayload")]
pub(in crate::v4::graphql) struct CreatePayload {
    work_item_relations: Vec<MergeRequestWorkItemRelation>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(name = "MergeRequestDestroyWorkItemRelationsPayload")]
pub(in crate::v4::graphql) struct DestroyPayload {
    removed_relation_ids: Vec<ID>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

struct LockedReview {
    tx: sqlx::Transaction<'static, sqlx::Postgres>,
    review: uuid::Uuid,
    project: uuid::Uuid,
    _guard: std::fs::File,
}

impl Target {
    async fn lock(&self, request: &ApiRequest, count: usize) -> Result<LockedReview> {
        if !(1..=100).contains(&count) {
            return Err(Error::new("Choose between 1 and 100 work items"));
        }
        let iid = self.iid.parse().map_err(|_| Error::new(DENIED))?;
        let app = &request.app;
        let (actor, token) = authenticated_v4(&app.db, &request.headers)
            .await
            .map_err(graphql_error)?;
        let (project, repo) = repository_for(app, actor, &self.project_path)
            .await
            .map_err(graphql_error)?;
        if repo.permission < Permission::Write {
            return Err(Error::new(DENIED));
        }
        let row = merge_requests::find_row(app, project.id, iid)
            .await
            .map_err(graphql_error)?;
        let guard = crate::discussion_policy::guard(&repo.path, true)
            .await
            .map_err(graphql_error)?;
        if row.historical || row.status(app, &repo).await.map_err(graphql_error)?.state != "open" {
            return Err(Error::new("Only open merge requests can be edited"));
        }
        let (mut tx, _) = merge_requests::locked_review(app, &repo, &row, &token)
            .await
            .map_err(graphql_error)?;
        reviews::guard_edit(&mut tx, row.id)
            .await
            .map_err(graphql_error)?;
        Ok(LockedReview {
            tx,
            project: project.id,
            review: row.id,
            _guard: guard,
        })
    }
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: MergeRequestCreateWorkItemRelationsInput,
) -> Result<CreatePayload> {
    use MergeRequestWorkItemLinkType::{Closes, Mentioned};
    let link_type = input.link_type.unwrap_or(Closes);
    if link_type == Mentioned {
        return Err(Error::new("Mentions come from the description"));
    }
    let request = ctx.data::<ApiRequest>()?;
    let mut locked = input
        .target
        .lock(request, input.work_item_ids.len())
        .await?;
    let mut relations = Vec::new();
    for WorkItemId(issue) in input.work_item_ids {
        let id: i64 = sqlx::query_scalar(
            "INSERT INTO review_work_items(review_id,issue_id,closes)
             SELECT $1,i.id,$2 FROM forge_readable_issues($3,$4) i
             WHERE i.id=$5 AND forge_issues_available($4,$3)
             ON CONFLICT (review_id,issue_id) DO UPDATE SET closes=excluded.closes RETURNING id",
        )
        .bind(locked.review)
        .bind(link_type == Closes)
        .bind(&request.actor)
        .bind(locked.project)
        .bind(issue)
        .fetch_optional(&mut *locked.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
        .ok_or_else(|| Error::new(DENIED))?;
        relations.push(MergeRequestWorkItemRelation {
            id: link_id(id),
            link_type,
            from_mr_description: false,
            issue_id: issue,
        });
    }
    locked
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(CreatePayload {
        work_item_relations: relations,
        errors: vec![],
        client_mutation_id: input.target.client_mutation_id,
    })
}

pub(in crate::v4::graphql) async fn destroy(
    ctx: &Context<'_>,
    input: MergeRequestDestroyWorkItemRelationsInput,
) -> Result<DestroyPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let mut locked = input.target.lock(request, input.ids.len()).await?;
    let mut removed = Vec::new();
    for RelationId(gid) in input.ids {
        let id = global_id(&gid, &["MergeRequestIssue"])?;
        let result=sqlx::query(
            "DELETE FROM review_work_items w USING forge_readable_issues($1,$2) i
             WHERE w.issue_id=i.id AND w.review_id=$3 AND w.id=$4 AND forge_issues_available($2,$1)",
        ).bind(&request.actor).bind(locked.project).bind(locked.review).bind(id)
            .execute(&mut *locked.tx).await.map_err(internal).map_err(graphql_error)?;
        if result.rows_affected() != 1 {
            return Err(Error::new(DENIED));
        }
        removed.push(gid);
    }
    locked
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(DestroyPayload {
        removed_relation_ids: removed,
        errors: vec![],
        client_mutation_id: input.target.client_mutation_id,
    })
}

#[test]
fn local_mentions_skip_code_and_other_projects() {
    assert_eq!(
        issue_closures::mentioned("See #3 and #4, group/project#5, #6x, `#7`.\n\n~~~\n#8\n~~~"),
        [3, 4]
    );
}
