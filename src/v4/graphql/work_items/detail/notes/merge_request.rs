//! Merge request notes use the same Note, Discussion and global IDs as the
//! other noteables, with review-specific permissions, anchors and positions.
use super::*;
use crate::{
    access::{Permission, WebResult, missing},
    v4::{
        Project, bad_request, discussions, graphql::mr_list, integrations::tracker, lifecycle,
        merge_requests,
    },
};
use chrono::{DateTime, Utc};
use sqlx::{Postgres, Transaction, types::Json};
use uuid::Uuid;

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
            design_id: None,
            id: ID(format!("gid://gitlab/Discussion/{}", row.discussion_id)),
            reply_id: ID(format!("gid://gitlab/Discussion/{}", row.discussion_id)),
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
            resolved: discussion.resolved,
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
                reposition_note: false,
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
            discussion: Some(Arc::new(discussion)),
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

struct Editor<'a> {
    req: &'a ApiRequest,
    ctx: issues::Context,
    parent: discussions::Parent,
    iid: i64,
    tracker: Option<tracker::Tracker>,
    tx: Transaction<'static, Postgres>,
    _guard: std::fs::File,
}

impl<'a> Editor<'a> {
    async fn open(req: &'a ApiRequest, id: i64) -> WebResult<Self> {
        let (project_id, review_id, iid): (i64, Uuid, i64) = sqlx::query_as(
            "SELECT p.api_id,r.id,r.iid FROM forge_readable_projects($1) p
             JOIN reviews r ON r.project_id=p.id
             WHERE r.api_id=$2 AND forge_repository_code_readable(p.id,$1)
               AND forge_merge_requests_available(p.id,$1)",
        )
        .bind(&req.actor)
        .bind(id)
        .fetch_optional(&req.app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        let ctx = issues::Context::reader_for(&req.app, req.actor.clone(), &project_id.to_string())
            .await?;
        let tracker = tracker::load(&req.app, &ctx.project).await?;
        let path = req.app.repos.join(format!("{}.git", ctx.project.id));
        let guard = crate::discussion_policy::guard(&path, false).await?;
        let mut tx =
            discussions::editor(&req.app, &req.headers, &ctx.project, &req.actor, review_id)
                .await?;
        let parent = discussions::parent(&mut tx, &ctx, iid).await?;
        if parent.id != review_id {
            return Err(missing());
        }
        Ok(Self {
            req,
            ctx,
            parent,
            iid,
            tracker,
            tx,
            _guard: guard,
        })
    }

    fn review(&self) -> Review<'_> {
        Review {
            req: self.req,
            ctx: &self.ctx,
            author: &self.parent.author,
            iid: self.iid,
            writable: true,
            tracker: self.tracker.as_ref(),
        }
    }

    async fn saved(mut self, note: i64) -> WebResult<WorkItemNote> {
        let row: Comment = sqlx::query_as(&format!("{SELECT} AND c.id=$2"))
            .bind(self.parent.id)
            .bind(note)
            .fetch_optional(&mut *self.tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        let note = self.review().note(row);
        self.tx.commit().await.map_err(internal)?;
        Ok(note)
    }
}

pub(super) async fn create(
    req: &ApiRequest,
    id: i64,
    input: CreateNoteInput,
) -> WebResult<CreateNotePayload> {
    let mut editor = Editor::open(req, id).await?;
    if input.internal == Some(true) {
        return Err(bad_request("Internal merge request notes are unsupported"));
    }
    issue_notes::REVIEW.validate(&input.body)?;
    let discussion_id = input
        .discussion_id
        .as_ref()
        .map(|id| {
            id.strip_prefix("gid://gitlab/Discussion/")
                .ok_or_else(missing)
        })
        .transpose()?;
    let id = if let Some(thread) = discussion_id {
        discussions::publish_reply(
            &req.app,
            &mut editor.tx,
            &editor.ctx,
            editor.parent.id,
            editor.iid,
            thread,
            &input.body,
        )
        .await?
    } else {
        let (_, note) = discussions::publish_review_note(
            &req.app,
            &mut editor.tx,
            &editor.ctx,
            &editor.parent,
            editor.iid,
            discussions::ReviewNote {
                body: &input.body,
                position: None,
                discussion_id: None,
                new_thread: false,
                resolve: None,
            },
        )
        .await?;
        note["id"].as_i64().ok_or_else(missing)?
    };
    let saved = editor.saved(id).await?;
    Ok(CreateNotePayload {
        note: Some(saved),
        quick_actions_status: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn update(
    req: &ApiRequest,
    input: &UpdateNoteInput,
) -> WebResult<Option<WorkItemNote>> {
    let target: Option<(i64, i64)> = sqlx::query_as(
        "SELECT r.api_id,c.id FROM review_comments c JOIN reviews r ON r.id=c.review_id
         WHERE c.legacy_graphql_id=$1 OR (c.legacy_graphql_id IS NULL AND c.id=$1)",
    )
    .bind(input.id.0)
    .fetch_optional(&req.app.db)
    .await
    .map_err(internal)?;
    let Some((id, note)) = target else {
        return Ok(None);
    };
    let mut editor = Editor::open(req, id).await?;
    if input.confidential == Some(true) {
        return Err(bad_request("Internal merge request notes are unsupported"));
    }
    discussions::edit_review_note(
        &req.app,
        &mut editor.tx,
        &editor.ctx,
        editor.parent.id,
        editor.iid,
        note,
        &input.body,
    )
    .await?;
    editor.saved(note).await.map(Some)
}

pub(super) async fn resolve(
    req: &ApiRequest,
    thread: &str,
    resolve: bool,
) -> WebResult<WorkItemDiscussion> {
    // Imported thread IDs are unique only within a review. Never pick an
    // arbitrary review if an ID occurs in multiple imports.
    let parents: Vec<i64> = sqlx::query_scalar(
        "SELECT r.api_id FROM review_threads t JOIN reviews r ON r.id=t.review_id
         WHERE t.id=$1 LIMIT 2",
    )
    .bind(thread)
    .fetch_all(&req.app.db)
    .await
    .map_err(internal)?;
    let [id] = parents.as_slice() else {
        return Err(missing());
    };
    let mut editor = Editor::open(req, *id).await?;
    discussions::set_resolved(&mut editor.tx, &editor.ctx, &editor.parent, thread, resolve).await?;
    // Match the CE page cap for notes nested under Discussion.
    let rows: Vec<Comment> = sqlx::query_as(&format!(
        "{SELECT} AND c.thread_id=$2 ORDER BY {} LIMIT 200",
        discussions::THREAD_NOTE_ORDER
    ))
    .bind(editor.parent.id)
    .bind(thread)
    .fetch_all(&mut *editor.tx)
    .await
    .map_err(internal)?;
    let review = editor.review();
    let mut discussion = review.discussion(rows.first().ok_or_else(missing)?);
    discussion.notes = NoteConnection::all(rows.into_iter().map(|row| review.note(row)).collect());
    editor.tx.commit().await.map_err(internal)?;
    Ok(discussion)
}
