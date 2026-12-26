use super::{ApiRequest, MergeRequestObject, Pagination, graphql_error, internal};
use crate::{issue_closures, v4::graphql::work_items::detail};
use async_graphql::{
    ComplexObject, Context, Enum, ID, Result, SimpleObject,
    connection::{Connection, Edge, OpaqueCursor},
};

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
pub(super) enum MergeRequestWorkItemLinkType {
    Closes,
    Mentioned,
    Related,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(super) struct MergeRequestWorkItemRelation {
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
    use MergeRequestWorkItemLinkType::{Closes, Mentioned};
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
    let rows: Vec<(i64, bool)> = sqlx::query_as(
        "WITH candidates AS (
            SELECT i.id,i.iid,(i.iid=ANY($3) OR l.issue_id IS NOT NULL) AS closes
            FROM forge_readable_issues($1,$2) i
            LEFT JOIN merge_closing_links l ON l.issue_id=i.id AND l.review_id=$5
            WHERE i.iid=ANY($3) OR i.iid=ANY($4) OR l.issue_id IS NOT NULL
         )
         SELECT id,closes FROM candidates WHERE (closes AND $6) OR (NOT closes AND $7)
         ORDER BY closes,CASE WHEN NOT closes THEN array_position($4,iid) END DESC,id DESC",
    )
    .bind(&request.actor)
    .bind(mr.project.id)
    .bind(&closing)
    .bind(&mentions)
    .bind(row.id)
    .bind(types.is_empty() || types.contains(&Closes))
    .bind(types.is_empty() || types.contains(&Mentioned))
    .fetch_all(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let total = rows.len() as i64;
    let (start, size) = window.bounds(total);
    let mut connection = Connection::new(start > 0, start + size < total);
    for (index, (issue_id, closes)) in rows
        .into_iter()
        .enumerate()
        .skip(start as usize)
        .take(size as usize)
    {
        connection.edges.push(Edge::new(
            OpaqueCursor(index as i64),
            MergeRequestWorkItemRelation {
                id: ID(format!(
                    "gid://gitlab/MergeRequestIssue/{}-{issue_id}",
                    row.api_id
                )),
                link_type: if closes { Closes } else { Mentioned },
                from_mr_description: true,
                issue_id,
            },
        ));
    }
    Ok(connection)
}

#[test]
fn local_mentions_skip_code_and_other_projects() {
    assert_eq!(
        issue_closures::mentioned("See #3 and #4, group/project#5, #6x, `#7`.\n\n~~~\n#8\n~~~"),
        [3, 4]
    );
}
