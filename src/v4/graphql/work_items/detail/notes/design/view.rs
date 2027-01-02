use super::*;
use crate::v4::{
    graphql::work_items::detail::designs::DiffRefs, web_repository::stock_shell::with_path,
};
use chrono::{DateTime, Utc};
use sqlx::PgConnection;

#[derive(sqlx::FromRow)]
pub(super) struct Row {
    pub(super) id: i64,
    pub(super) discussion_id: Uuid,
    design_id: i64,
    first_id: i64,
    body: String,
    author: String,
    author_id: i64,
    author_name: String,
    editor: Option<String>,
    editor_id: Option<i64>,
    editor_name: Option<String>,
    imported: bool,
    last_edited_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    resolved_at: Option<DateTime<Utc>>,
    resolved_by: Option<String>,
    resolver_id: Option<i64>,
    resolver_name: Option<String>,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    sha: String,
    base_sha: String,
    project: String,
    project_api_id: i64,
    iid: i64,
    filename: String,
    writable: bool,
    level: i32,
    locked: bool,
}

pub(super) async fn rows(
    req: &ApiRequest,
    db: &mut PgConnection,
    design: i64,
    head: Option<&str>,
    thread: Option<Uuid>,
) -> WebResult<Vec<Row>> {
    // Re-evaluate the issue ACL even for a nested read. Historical views
    // must not show threads created against later image revisions.
    let rows: Vec<Row> = sqlx::query_as(
        "SELECT n.*,t.design_id,t.resolved_by,t.resolved_at,t.x,t.y,t.width,t.height,
          min(n.id) OVER (PARTITION BY t.id) AS first_id,
          f.sha,f.base_sha,f.filename,f.iid,p.owner||'/'||p.name AS project,p.api_id AS project_api_id,
          a.api_id AS author_id,coalesce(a.display_name,a.username) AS author_name,
          e.api_id AS editor_id,coalesce(e.display_name,e.username) AS editor_name,
          r.api_id AS resolver_id,coalesce(r.display_name,r.username) AS resolver_name,
          i.discussion_locked IS TRUE AS locked,
          coalesce(greatest(m.direct_level,m.group_level),0)::int AS level,
          ($1<>'' AND NOT p.archived AND p.deletion_marked_at IS NULL
           AND NOT forge_group_archived(p.namespace_id) AND NOT forge_group_pending_deletion(p.namespace_id)) AS writable
         FROM issue_design_discussions t JOIN issue_design_notes n ON n.discussion_id=t.id
         JOIN forge_issues i ON i.id=t.issue_id JOIN forge_projects p ON p.id=i.project_id
         JOIN LATERAL forge_issue_designs($1,p.id,i.id,t.version_id) f ON f.design_id=t.design_id
         JOIN accounts a ON a.username=n.author
         LEFT JOIN accounts r ON r.username=t.resolved_by
         LEFT JOIN accounts e ON e.username=n.editor
         LEFT JOIN project_membership m ON m.id=p.id AND m.actor=$1
         WHERE t.design_id=$2 AND ($3::text IS NULL OR EXISTS(
           SELECT FROM issue_design_versions v WHERE v.issue_id=i.id AND v.sha=$3 AND v.id>=t.version_id))
         AND ($4::uuid IS NULL OR t.id=$4)
         ORDER BY first_id,n.id LIMIT 5001")
        .bind(&req.actor).bind(design).bind(head).bind(thread).fetch_all(db).await.map_err(internal)?;
    if rows.len() > 5000 {
        return Err(bad_request("Too many design notes"));
    }
    Ok(rows)
}

impl Row {
    fn can_resolve(&self) -> bool {
        self.writable && self.level >= i32::from(Permission::Plan.level())
    }

    fn group(&self, req: &ApiRequest, notes: Vec<WorkItemNote>) -> WorkItemDiscussion {
        let reply_id = format!("design-{}", self.discussion_id);
        WorkItemDiscussion {
            design_id: Some(self.design_id),
            id: ID(format!("gid://gitlab/Discussion/{reply_id}")),
            reply_id: ID(reply_id),
            resolvable: true,
            resolved: self.resolved_at.is_some(),
            resolved_at: self.resolved_at.map(Time::millis),
            resolved_by: self.resolver_id.map(|id| {
                PipelineUser::account(
                    &req.app,
                    id,
                    self.resolved_by.clone().unwrap_or_default(),
                    self.resolver_name.clone().unwrap_or_default(),
                )
            }),
            user_permissions: DiscussionPermissions {
                resolve_note: self.can_resolve(),
            },
            notes: NoteConnection::all(notes),
        }
    }

    pub(super) fn note(
        &self,
        req: &ApiRequest,
        discussion: Option<Arc<WorkItemDiscussion>>,
    ) -> WebResult<WorkItemNote> {
        let root = self.id == self.first_id;
        let editable = self.writable
            && (self.author == req.actor || self.level >= i32::from(Permission::Maintain.level()));
        let mut url = with_path(
            &req.app.origin,
            self.project.split('/').chain([
                "-",
                "work_items",
                &self.iid.to_string(),
                "designs",
                &self.filename,
            ]),
        )?;
        url.set_fragment(Some(&format!("note_{}", self.id)));
        Ok(WorkItemNote {
            id: ID(format!("gid://gitlab/Note/{}", self.id)),
            body_html: markdown::render_with_uploads(&self.body, Some(self.project_api_id)),
            body: self.body.clone(),
            author: PipelineUser::account(
                &req.app,
                self.author_id,
                self.author.clone(),
                self.author_name.clone(),
            ),
            system: false,
            internal: false,
            imported: self.imported,
            resolved: self.resolved_at.is_some(),
            system_note_icon_name: None,
            created_at: Some(Time::millis(self.created_at)),
            updated_at: Some(Time::millis(self.updated_at)),
            last_edited_at: self.last_edited_at.map(Time::millis),
            last_edited_by: self.editor_id.map(|id| {
                PipelineUser::account(
                    &req.app,
                    id,
                    self.editor.clone().unwrap_or_default(),
                    self.editor_name.clone().unwrap_or_default(),
                )
            }),
            position: root.then(|| DiffPosition {
                old_path: String::new(),
                new_path: format!("designs/issue-{}/{}", self.iid, self.filename),
                old_line: None,
                new_line: None,
                diff_refs: Some(DiffRefs {
                    base_sha: Some(self.base_sha.clone()),
                    start_sha: self.base_sha.clone(),
                    head_sha: self.sha.clone(),
                }),
                x: Some(self.x),
                y: Some(self.y),
                width: Some(self.width),
                height: Some(self.height),
            }),
            url: url.to_string(),
            author_is_contributor: None,
            max_access_level_of_author: None,
            external_author: None,
            user_permissions: NotePermissions {
                admin_note: editable,
                reposition_note: root && editable,
                create_note: self.writable && (!self.locked || self.level > 0),
                resolve_note: self.can_resolve(),
                award_emoji: false,
            },
            award_emoji: AwardEmojiConnection::new(false, false),
            system_note_metadata: None,
            discussion,
        })
    }
}

pub(super) fn discussion(req: &ApiRequest, rows: &[Row]) -> WebResult<WorkItemDiscussion> {
    let first = rows.first().ok_or_else(missing)?;
    // DesignNote requests discussion.notes.nodes.id on every note. Share a
    // single nonrecursive snapshot instead of copying all replies per note.
    let children = rows
        .iter()
        .map(|row| row.note(req, None))
        .collect::<WebResult<_>>()?;
    let snapshot = Arc::new(first.group(req, children));
    let notes = rows
        .iter()
        .map(|row| row.note(req, Some(snapshot.clone())))
        .collect::<WebResult<_>>()?;
    Ok(first.group(req, notes))
}
