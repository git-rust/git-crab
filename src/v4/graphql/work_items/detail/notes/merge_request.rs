//! Merge request notes use the same Note, Discussion and global IDs as the
//! other noteables, with review-specific permissions, anchors and positions.
use super::*;
use crate::{
    access::Permission,
    v4::{Project, graphql::mr_list, integrations::tracker, lifecycle, merge_requests},
};
use chrono::{DateTime, Utc};
use sqlx::types::Json;

#[derive(sqlx::FromRow)]
struct Comment {
    id: i64,
    graphql_id: i64,
    body: String,
    author: String,
    author_id: i64,
    author_name: String,
    // Older review comments predate timestamp tracking.
    created_at: Option<DateTime<Utc>>,
    updated_at: Option<DateTime<Utc>>,
    position: Option<Json<DiffPosition>>,
    discussion_id: String,
    resolvable: bool,
    resolved_at: Option<DateTime<Utc>>,
    resolved_by: Option<String>,
    resolver_id: Option<i64>,
    resolver_name: Option<String>,
}

const SELECT: &str = "SELECT c.id,coalesce(c.legacy_graphql_id,c.id) AS graphql_id,
    c.author,c.body,c.created_at,c.updated_at,c.position,
    a.api_id AS author_id,coalesce(a.display_name,a.username) AS author_name,
    d.discussion_id,c.thread_id IS NOT NULL AS resolvable,t.resolved_at,t.resolved_by,
    u.api_id AS resolver_id,coalesce(u.display_name,u.username) AS resolver_name
    FROM review_comments c JOIN review_comment_details d ON d.id=c.id
    JOIN accounts a ON a.username=c.author
    LEFT JOIN review_threads t ON t.review_id=c.review_id AND t.id=c.thread_id
    LEFT JOIN accounts u ON u.username=t.resolved_by
    WHERE c.review_id=$1";

struct Review<'a> {
    req: &'a ApiRequest,
    ctx: &'a issues::Context,
    author: &'a str,
    iid: i64,
    writable: bool,
    tracker: Option<&'a tracker::Tracker>,
}

impl Review<'_> {
    fn discussion(&self, row: &Comment) -> WorkItemDiscussion {
        let resolve_note = self.writable
            && row.resolvable
            && (self.ctx.permission >= Permission::Write || self.ctx.actor == self.author);
        WorkItemDiscussion {
            id: ID(format!("gid://gitlab/Discussion/{}", row.discussion_id)),
            reply_id: ID(row.discussion_id.clone()),
            resolvable: row.resolvable,
            resolved: row.resolved_at.is_some(),
            resolved_at: row.resolved_at.map(Time::millis),
            resolved_by: row.resolver_id.map(|id| {
                PipelineUser::account(
                    &self.req.app,
                    id,
                    row.resolved_by.clone().unwrap_or_default(),
                    row.resolver_name.clone().unwrap_or_default(),
                )
            }),
            user_permissions: DiscussionPermissions { resolve_note },
            notes: NoteConnection::all(vec![]),
        }
    }

    fn note(&self, row: Comment) -> WorkItemNote {
        let discussion = self.discussion(&row);
        let project = &self.ctx.project;
        let last_edited = row.updated_at.filter(|at| Some(*at) != row.created_at);
        WorkItemNote {
            id: ID(format!("gid://gitlab/Note/{}", row.graphql_id)),
            url: format!(
                "{}{}/{}/-/merge_requests/{}#note_{}",
                self.req.app.origin, project.owner, project.name, self.iid, row.id
            ),
            body_html: markdown::render_tracked(&row.body, Some(project.api_id), self.tracker),
            body: row.body,
            system: false,
            internal: false,
            imported: false,
            system_note_icon_name: None,
            created_at: row.created_at.map(Time::millis),
            updated_at: row.updated_at.map(Time::millis),
            position: row.position.map(|json| json.0),
            last_edited_at: last_edited.map(Time::millis),
            author_is_contributor: None,
            max_access_level_of_author: None,
            external_author: None,
            last_edited_by: None,
            user_permissions: NotePermissions {
                admin_note: self.writable && self.ctx.may_edit_note(&row.author),
                create_note: self.writable,
                resolve_note: discussion.user_permissions.resolve_note,
                award_emoji: false,
            },
            author: PipelineUser::account(
                &self.req.app,
                row.author_id,
                row.author,
                row.author_name,
            ),
            award_emoji: AwardEmojiConnection::new(false, false),
            system_note_metadata: None,
            discussion: Some(Box::new(discussion)),
        }
    }
}

pub(in crate::v4::graphql) async fn list(
    req: &ApiRequest,
    project: &Project,
    row: &merge_requests::Row,
    page: mr_list::Pagination,
) -> Result<NoteConnection> {
    let window = mr_list::Window::new(page)?;
    let ctx =
        issues::Context::with_project(req.actor.clone(), project.clone()).map_err(graphql_error)?;
    let mut tx = issues::snapshot(&req.app.db).await.map_err(graphql_error)?;
    let total: i64 = sqlx::query_scalar(
        "SELECT (SELECT count(*) FROM review_comments WHERE review_id=r.id)
         FROM reviews r JOIN forge_readable_projects($1) p ON p.id=r.project_id
         WHERE r.id=$2 AND p.id=$3 AND p.role=$4
           AND forge_repository_code_readable(p.id,$1) AND forge_merge_requests_available(p.id,$1)",
    )
    .bind(&req.actor)
    .bind(row.id)
    .bind(project.id)
    .bind(&project.role)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?
    .ok_or_else(|| Error::new(DENIED))?;
    let (offset, size) = window.bounds(total);
    let comments: Vec<Comment> = sqlx::query_as(&format!(
        "{SELECT} ORDER BY c.created_at NULLS FIRST,c.id LIMIT $2 OFFSET $3"
    ))
    .bind(row.id)
    .bind(size)
    .bind(offset)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    let tracker = tracker::load(&req.app, project)
        .await
        .map_err(graphql_error)?;
    let writable = if req.actor.is_empty() {
        false
    } else {
        let mut connection = req
            .app
            .db
            .acquire()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        lifecycle::is_writable(&mut connection, project.id)
            .await
            .map_err(graphql_error)?
    };
    let review = Review {
        req,
        ctx: &ctx,
        author: &row.author,
        iid: row.iid,
        writable,
        tracker: tracker.as_ref(),
    };
    Ok(NoteConnection {
        nodes: comments.into_iter().map(|row| review.note(row)).collect(),
        offset,
        total: Some(total),
    })
}
