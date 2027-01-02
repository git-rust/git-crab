//! Image discussion writes use the issue note writer's token, visibility,
//! lifecycle and discussion lock checks. Never address a note by IID.
use super::super::designs::Design;
use super::*;
use crate::{
    access::{Permission, WebResult, missing},
    v4::bad_request,
};
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

mod view;

fn thread(value: &str) -> Result<Uuid> {
    value
        .strip_prefix("gid://gitlab/Discussion/design-")
        .and_then(|id| id.parse().ok())
        .ok_or_else(|| Error::new(DENIED))
}

#[derive(InputObject)]
struct DesignDiffPaths {
    new_path: String,
}

#[derive(InputObject)]
struct ImageDiffPositionInput {
    head_sha: String,
    base_sha: String,
    start_sha: String,
    paths: DesignDiffPaths,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
}

#[derive(InputObject)]
struct DesignCoordinates {
    x: i32,
    y: i32,
    width: i32,
    height: i32,
}

impl DesignCoordinates {
    fn validate(&self) -> WebResult<()> {
        if self.width <= 0
            || self.height <= 0
            || !(0..=self.width).contains(&self.x)
            || !(0..=self.height).contains(&self.y)
        {
            return Err(bad_request("Invalid image position"));
        }
        Ok(())
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct CreateImageDiffNoteInput {
    noteable_id: NoteableId,
    position: ImageDiffPositionInput,
    body: String,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct CreateImageDiffNotePayload {
    note: WorkItemNote,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct RepositionImageDiffNoteInput {
    id: NoteId,
    position: DesignCoordinates,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct RepositionImageDiffNotePayload {
    note: WorkItemNote,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

struct Writer<'a> {
    req: &'a ApiRequest,
    issue: issues::Context,
    tx: Transaction<'static, Postgres>,
    design: i64,
    issue_id: i64,
}

impl<'a> Writer<'a> {
    async fn open(req: &'a ApiRequest, design: i64, creating: bool) -> WebResult<Self> {
        let (pid, iid, issue_id): (i64, i64, i64) = sqlx::query_as(
            "SELECT p.api_id,i.iid,i.id FROM issue_designs d JOIN forge_issues i ON i.id=d.issue_id
             JOIN forge_projects p ON p.id=i.project_id WHERE d.id=$1",
        )
        .bind(design)
        .fetch_optional(&req.app.db)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        let (issue, mut tx, _) = issue_notes::ISSUE
            .writer(&req.app, &req.headers, &pid.to_string(), iid, creating)
            .await?;
        // Upload and deletion serialize on the same issue row. Check the
        // actual design again under that lock, including the latest action.
        sqlx::query(
            "SELECT FROM forge_issue_designs($1,$2,$3,NULL) d JOIN forge_projects p ON p.id=$2
             WHERE d.design_id=$4 AND d.iid=$5 AND NOT forge_group_archived(p.namespace_id)",
        )
        .bind(&issue.actor)
        .bind(issue.project.id)
        .bind(issue_id)
        .bind(design)
        .bind(iid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        Ok(Self {
            req,
            issue,
            tx,
            design,
            issue_id,
        })
    }

    async fn start(&mut self, p: ImageDiffPositionInput) -> WebResult<Uuid> {
        let position = DesignCoordinates {
            x: p.x,
            y: p.y,
            width: p.width,
            height: p.height,
        };
        position.validate()?;
        // Bind the browser's path and all three refs to this design at one
        // specific revision. A SHA from a sibling issue must never match.
        let id = Uuid::new_v4();
        sqlx::query(
            "INSERT INTO issue_design_discussions(id,issue_id,design_id,version_id,x,y,width,height,
                     original_x,original_y,original_width,original_height)
             SELECT $1,v.issue_id,d.design_id,v.id,$2,$3,$4,$5,$2,$3,$4,$5 FROM issue_design_versions v
             JOIN LATERAL forge_issue_designs($6,$7,v.issue_id,v.id) d ON d.design_id=$8
             WHERE v.issue_id=$9 AND v.sha=$10 AND d.base_sha=$11 AND d.base_sha=$12
               AND 'designs/issue-'||d.iid||'/'||d.filename=$13 RETURNING id")
            .bind(id).bind(p.x).bind(p.y).bind(p.width).bind(p.height)
            .bind(&self.issue.actor).bind(self.issue.project.id).bind(self.design)
            .bind(self.issue_id).bind(p.head_sha).bind(p.base_sha).bind(p.start_sha).bind(p.paths.new_path)
            .fetch_optional(&mut *self.tx).await.map_err(internal)?.ok_or_else(missing)?;
        Ok(id)
    }

    async fn add(mut self, discussion: Uuid, body: &str) -> WebResult<WorkItemNote> {
        issue_notes::ISSUE.validate(body)?;
        let id=sqlx::query_scalar(
            "INSERT INTO issue_design_notes(discussion_id,author,body)
             SELECT id,$1,$2 FROM issue_design_discussions WHERE id=$3 AND design_id=$4 RETURNING id")
            .bind(&self.issue.actor).bind(body).bind(discussion).bind(self.design)
            .fetch_optional(&mut *self.tx).await.map_err(internal)?.ok_or_else(missing)?;
        self.saved(discussion, id).await
    }

    async fn editable(&mut self, id: i64, root_only: bool) -> WebResult<Uuid> {
        let (author,discussion):(String,Uuid)=sqlx::query_as(
            "SELECT n.author,t.id FROM issue_design_notes n JOIN issue_design_discussions t ON t.id=n.discussion_id
             WHERE n.id=$1 AND t.design_id=$2 AND (NOT $3 OR NOT EXISTS(
               SELECT FROM issue_design_notes prior WHERE prior.discussion_id=t.id AND prior.id<n.id))")
            .bind(id).bind(self.design).bind(root_only).fetch_optional(&mut *self.tx).await
            .map_err(internal)?.ok_or_else(missing)?;
        if !self.issue.may_edit_note(&author) {
            return Err(missing());
        }
        Ok(discussion)
    }

    async fn saved(mut self, discussion: Uuid, id: i64) -> WebResult<WorkItemNote> {
        let rows = view::rows(self.req, &mut self.tx, self.design, None, Some(discussion)).await?;
        let row = rows.iter().find(|r| r.id == id).ok_or_else(missing)?;
        let group = view::discussion(self.req, &rows)?;
        let note = row.note(self.req, Some(Arc::new(group)))?;
        self.tx.commit().await.map_err(internal)?;
        Ok(note)
    }
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: CreateImageDiffNoteInput,
) -> Result<CreateImageDiffNotePayload> {
    let Target::Design(id) = input.noteable_id.0 else {
        return Err(Error::new(DENIED));
    };
    let mut writer = Writer::open(ctx.data::<ApiRequest>()?, id, true)
        .await
        .map_err(graphql_error)?;
    let discussion = writer.start(input.position).await.map_err(graphql_error)?;
    let note = writer
        .add(discussion, &input.body)
        .await
        .map_err(graphql_error)?;
    Ok(CreateImageDiffNotePayload {
        note,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn reply(
    req: &ApiRequest,
    id: i64,
    input: CreateNoteInput,
) -> Result<CreateNotePayload> {
    if input.internal == Some(true) {
        return Err(Error::new(DENIED));
    }
    let discussion = thread(
        input
            .discussion_id
            .as_ref()
            .ok_or_else(|| Error::new(DENIED))?,
    )?;
    let writer = Writer::open(req, id, true).await.map_err(graphql_error)?;
    let note = writer
        .add(discussion, &input.body)
        .await
        .map_err(graphql_error)?;
    Ok(CreateNotePayload {
        note: Some(note),
        errors: vec![],
        quick_actions_status: None,
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn note_design(req: &ApiRequest, id: i64) -> Result<Option<i64>> {
    sqlx::query_scalar("SELECT t.design_id FROM issue_design_notes n JOIN issue_design_discussions t ON t.id=n.discussion_id WHERE n.id=$1")
        .bind(id).fetch_optional(&req.app.db).await.map_err(internal).map_err(graphql_error)
}

pub(in crate::v4::graphql) async fn reposition(
    ctx: &Context<'_>,
    input: RepositionImageDiffNoteInput,
) -> Result<RepositionImageDiffNotePayload> {
    let req = ctx.data::<ApiRequest>()?;
    let design = note_design(req, input.id.0)
        .await?
        .ok_or_else(|| Error::new(DENIED))?;
    let mut writer = Writer::open(req, design, false)
        .await
        .map_err(graphql_error)?;
    let discussion = writer
        .editable(input.id.0, true)
        .await
        .map_err(graphql_error)?;
    let p = input.position;
    p.validate().map_err(graphql_error)?;
    sqlx::query("UPDATE issue_design_discussions SET x=$1,y=$2,width=$3,height=$4 WHERE id=$5")
        .bind(p.x)
        .bind(p.y)
        .bind(p.width)
        .bind(p.height)
        .bind(discussion)
        .execute(&mut *writer.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    let note = writer
        .saved(discussion, input.id.0)
        .await
        .map_err(graphql_error)?;
    Ok(RepositionImageDiffNotePayload {
        note,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn update(
    req: &ApiRequest,
    design: i64,
    input: UpdateNoteInput,
) -> Result<UpdateNotePayload> {
    let mut writer = Writer::open(req, design, false)
        .await
        .map_err(graphql_error)?;
    let discussion = writer
        .editable(input.id.0, false)
        .await
        .map_err(graphql_error)?;
    if input.confidential == Some(true) {
        return Err(Error::new(DENIED));
    }
    issue_notes::ISSUE
        .validate(&input.body)
        .map_err(graphql_error)?;
    sqlx::query(
        "UPDATE issue_design_notes SET body=$1,updated_at=now(),editor=$2,last_edited_at=now() WHERE id=$3 AND body<>$1",
    )
    .bind(input.body)
    .bind(&req.actor)
    .bind(input.id.0)
    .execute(&mut *writer.tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let note = writer
        .saved(discussion, input.id.0)
        .await
        .map_err(graphql_error)?;
    Ok(UpdateNotePayload {
        note: Some(note),
        errors: vec![],
        quick_actions_status: None,
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn destroy(
    req: &ApiRequest,
    design: i64,
    input: DestroyNoteInput,
) -> Result<DestroyNotePayload> {
    let mut writer = Writer::open(req, design, false)
        .await
        .map_err(graphql_error)?;
    let discussion = writer
        .editable(input.id.0, false)
        .await
        .map_err(graphql_error)?;
    sqlx::query("DELETE FROM issue_design_notes WHERE id=$1")
        .bind(input.id.0)
        .execute(&mut *writer.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    sqlx::query(
        "DELETE FROM issue_design_discussions t WHERE t.id=$1 AND NOT EXISTS (
        SELECT FROM issue_design_notes n WHERE n.discussion_id=t.id)",
    )
    .bind(discussion)
    .execute(&mut *writer.tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    writer
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(DestroyNotePayload {
        note: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn resolve(
    req: &ApiRequest,
    id: &str,
    resolve: bool,
) -> Result<WorkItemDiscussion> {
    let thread = thread(id)?;
    let design = sqlx::query_scalar("SELECT design_id FROM issue_design_discussions WHERE id=$1")
        .bind(thread)
        .fetch_optional(&req.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
        .ok_or_else(|| Error::new(DENIED))?;
    let mut writer = Writer::open(req, design, false)
        .await
        .map_err(graphql_error)?;
    if writer
        .issue
        .project
        .direct_level
        .max(writer.issue.project.group_level)
        .unwrap_or_default()
        < i32::from(Permission::Plan.level())
    {
        return Err(Error::new(DENIED));
    }
    sqlx::query(
        "UPDATE issue_design_discussions SET resolved_at=CASE WHEN $1 THEN now() END,
             resolved_by=CASE WHEN $1 THEN $2::text END WHERE id=$3 AND (resolved_at IS NULL)=$1",
    )
    .bind(resolve)
    .bind(&req.actor)
    .bind(thread)
    .execute(&mut *writer.tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    let rows = view::rows(req, &mut writer.tx, design, None, Some(thread))
        .await
        .map_err(graphql_error)?;
    let group = view::discussion(req, &rows).map_err(graphql_error)?;
    writer
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(group)
}

pub(in crate::v4::graphql::work_items::detail) async fn discussions(
    req: &ApiRequest,
    design: &Design,
) -> Result<DiscussionConnection> {
    let mut db = req
        .app
        .db
        .acquire()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    let rows = view::rows(
        req,
        &mut db,
        design.design_id,
        Some(&design.diff_refs.head_sha),
        None,
    )
    .await
    .map_err(graphql_error)?;
    let mut result = DiscussionConnection::empty();
    for (index, group) in rows
        .chunk_by(|a, b| a.discussion_id == b.discussion_id)
        .enumerate()
    {
        result.edges.push(Edge::new(
            OpaqueCursor(index as i64),
            view::discussion(req, group).map_err(graphql_error)?,
        ));
    }
    Ok(result)
}
