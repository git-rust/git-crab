//! Wiki notes share CE's Note and Discussion objects with work items. Access
//! follows the current wiki page, including across slug changes and deletions.
use super::super::awards::AwardEmoji;
use super::*;
use crate::{
    access::{WebError, WebResult, missing},
    v4::{
        issue_awards,
        wiki::notes::{Scope, THREADED, Thread},
    },
};
use chrono::{DateTime, Utc};
use std::collections::HashMap;
use uuid::Uuid;

#[derive(sqlx::FromRow)]
struct AwardRow {
    note_id: Option<i64>,
    name: String,
    api_id: i64,
    username: String,
    display_name: String,
}

#[derive(sqlx::FromRow)]
struct Row {
    id: i64,
    discussion_id: Uuid,
    threaded: bool,
    author: String,
    author_id: i64,
    display_name: String,
    body: String,
    internal: bool,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    resolved_at: Option<DateTime<Utc>>,
    resolved_by: Option<String>,
    last_edited_by: Option<String>,
    editor_id: Option<i64>,
    editor_name: Option<String>,
    resolver_id: Option<i64>,
    resolver_name: Option<String>,
}

impl Scope {
    async fn open(req: &ApiRequest, page: i64, write: bool) -> WebResult<Self> {
        Self::load(&req.app, &req.headers, &req.actor, page, write).await
    }

    fn discussion(&self, req: &ApiRequest, row: &Row) -> WorkItemDiscussion {
        WorkItemDiscussion {
            id: ID(format!("gid://gitlab/Discussion/{}", row.discussion_id)),
            reply_id: ID(row.discussion_id.to_string()),
            resolvable: row.threaded,
            resolved: row.resolved_at.is_some(),
            resolved_at: row.resolved_at.map(Time::millis),
            resolved_by: row.resolver_id.map(|id| {
                PipelineUser::account(
                    &req.app,
                    id,
                    row.resolved_by.clone().unwrap_or_default(),
                    row.resolver_name.clone().unwrap_or_default(),
                )
            }),
            user_permissions: DiscussionPermissions {
                resolve_note: row.threaded && self.level >= 20 && self.writable,
            },
            notes: NoteConnection::all(vec![]),
        }
    }

    fn note(&self, req: &ApiRequest, row: &Row, award_emoji: AwardEmojiConnection) -> WorkItemNote {
        WorkItemNote {
            id: ID(format!("gid://gitlab/Note/{}", row.id)),
            body_html: markdown::render(&row.body),
            body: row.body.clone(),
            system: false,
            internal: row.internal,
            imported: false,
            system_note_icon_name: None,
            created_at: Some(Time::millis(row.created_at)),
            updated_at: Some(Time::millis(row.updated_at)),
            position: None,
            last_edited_at: Some(Time::millis(row.updated_at)),
            url: format!(
                "{}{}#note_{}",
                req.app.origin,
                self.path.trim_start_matches('/'),
                row.id
            ),
            author_is_contributor: None,
            max_access_level_of_author: None,
            external_author: None,
            last_edited_by: row.editor_id.map(|id| {
                PipelineUser::account(
                    &req.app,
                    id,
                    row.last_edited_by.clone().unwrap_or_default(),
                    row.editor_name.clone().unwrap_or_default(),
                )
            }),
            author: PipelineUser::account(
                &req.app,
                row.author_id,
                row.author.clone(),
                row.display_name.clone(),
            ),
            award_emoji,
            user_permissions: NotePermissions {
                admin_note: self.writable && (row.author == req.actor || self.level >= 40),
                create_note: self.writable,
                resolve_note: row.threaded && self.writable && self.level >= 20,
                award_emoji: self.writable,
            },
            system_note_metadata: None,
            discussion: Some(Box::new(self.discussion(req, row))),
        }
    }

    async fn contents(
        &mut self,
        req: &ApiRequest,
        thread: Option<Uuid>,
        focus: Option<i64>,
    ) -> WebResult<(
        AwardEmojiConnection,
        DiscussionConnection,
        Option<WorkItemNote>,
    )> {
        let mut awards = HashMap::<Option<i64>, AwardEmojiConnection>::new();
        let entries: Vec<AwardRow> = sqlx::query_as(
            "SELECT w.note_id,w.name,a.api_id,a.username,coalesce(a.display_name,a.username) AS display_name
             FROM wiki_awards w JOIN accounts a ON a.username=w.username
             LEFT JOIN wiki_notes n ON w.note_id=n.id
             WHERE w.page_id=$1 AND (w.note_id IS NULL OR NOT n.internal OR $2)
               AND ($3::uuid IS NULL OR n.discussion_id=$3)
             ORDER BY w.name,a.api_id LIMIT 5000",
        )
        .bind(self.page)
        .bind(self.level >= 20)
        .bind(thread)
        .fetch_all(&mut *self.tx)
        .await
        .map_err(internal)?;
        let empty = || AwardEmojiConnection::new(false, false);
        for entry in entries {
            let list = awards.entry(entry.note_id).or_insert_with(empty);
            list.edges.push(Edge::new(
                OpaqueCursor(entry.api_id),
                AwardEmoji {
                    name: entry.name,
                    user: PipelineUser::account(
                        &req.app,
                        entry.api_id,
                        entry.username,
                        entry.display_name,
                    ),
                },
            ));
        }
        let rows: Vec<Row> = sqlx::query_as(&format!(
            "SELECT n.*,{THREADED} AS threaded,a.api_id AS author_id,coalesce(a.display_name,a.username) AS display_name,
                    e.api_id AS editor_id,coalesce(e.display_name,e.username) AS editor_name,
                    r.api_id AS resolver_id,coalesce(r.display_name,r.username) AS resolver_name
             FROM wiki_notes n JOIN accounts a ON a.username=n.author
             LEFT JOIN accounts e ON e.username=n.last_edited_by
             LEFT JOIN accounts r ON r.username=n.resolved_by
             WHERE n.page_id=$1 AND (NOT n.internal OR $2)
               AND ($3::uuid IS NULL OR n.discussion_id=$3)
             ORDER BY n.id LIMIT 5000",
        ))
        .bind(self.page)
        .bind(self.level >= 20)
        .bind(thread)
        .fetch_all(&mut *self.tx)
        .await
        .map_err(internal)?;
        let mut discussions = DiscussionConnection::empty();
        let mut indexes = HashMap::new();
        let mut focused = None;
        for row in rows {
            let index = *indexes.entry(row.discussion_id).or_insert_with(|| {
                let index = discussions.edges.len();
                discussions.edges.push(Edge::new(
                    OpaqueCursor(index as i64),
                    self.discussion(req, &row),
                ));
                index
            });
            if Some(row.id) == focus {
                focused = Some(self.note(req, &row, empty()));
            }
            discussions.edges[index].node.notes.nodes.push(self.note(
                req,
                &row,
                awards.remove(&Some(row.id)).unwrap_or_else(empty),
            ));
        }
        if let Some(note) = focused.as_mut() {
            note.discussion = discussions.edges.pop().map(|edge| Box::new(edge.node));
        }
        Ok((
            awards.remove(&None).unwrap_or_else(empty),
            discussions,
            focused,
        ))
    }

    async fn saved(mut self, req: &ApiRequest, id: i64, thread: Uuid) -> Result<WorkItemNote> {
        let (_, _, note) = self
            .contents(req, Some(thread), Some(id))
            .await
            .map_err(graphql_error)?;
        let note = note.ok_or_else(|| Error::new(DENIED))?;
        self.tx
            .commit()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        Ok(note)
    }
}

pub(in crate::v4::graphql) async fn read(
    req: &ApiRequest,
    page: i64,
) -> Result<(AwardEmojiConnection, DiscussionConnection, bool, bool)> {
    let mut scope = Scope::open(req, page, false).await.map_err(graphql_error)?;
    let (awards, discussions, _) = scope
        .contents(req, None, None)
        .await
        .map_err(graphql_error)?;
    Ok((
        awards,
        discussions,
        scope.writable,
        scope.writable && scope.level >= 20,
    ))
}

fn discussion_id(value: &str) -> Result<Uuid> {
    value
        .strip_prefix("gid://gitlab/Discussion/")
        .unwrap_or(value)
        .parse()
        .map_err(|_| Error::new(DENIED))
}

pub(super) async fn create(
    req: &ApiRequest,
    page: i64,
    input: CreateNoteInput,
) -> Result<CreateNotePayload> {
    issue_notes::ISSUE
        .validate(&input.body)
        .map_err(graphql_error)?;
    let mut scope = Scope::open(req, page, true).await.map_err(graphql_error)?;
    // A reply inherits the original thread's visibility and resolution.
    let thread = if let Some(id) = input.discussion_id {
        sqlx::query_as(
            "SELECT discussion_id,internal,resolved_at,resolved_by FROM wiki_notes
             WHERE discussion_id=$1 AND page_id=$2 LIMIT 1",
        )
        .bind(discussion_id(&id)?)
        .bind(page)
        .fetch_optional(&mut *scope.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
        .ok_or_else(|| Error::new(DENIED))?
    } else {
        Thread {
            discussion_id: Uuid::new_v4(),
            internal: input.internal.unwrap_or_default(),
            resolved_at: None,
            resolved_by: None,
        }
    };
    if thread.internal && scope.level < 20 {
        return Err(Error::new(DENIED));
    }
    let id = scope
        .insert(&req.actor, &input.body, &thread)
        .await
        .map_err(graphql_error)?;
    Ok(CreateNotePayload {
        note: Some(scope.saved(req, id, thread.discussion_id).await?),
        quick_actions_status: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn note_page(req: &ApiRequest, id: i64) -> Result<Option<i64>> {
    sqlx::query_scalar("SELECT page_id FROM wiki_notes WHERE id=$1")
        .bind(id)
        .fetch_optional(&req.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)
}

pub(super) async fn update(
    req: &ApiRequest,
    page: i64,
    input: UpdateNoteInput,
) -> Result<UpdateNotePayload> {
    issue_notes::ISSUE
        .validate(&input.body)
        .map_err(graphql_error)?;
    let mut scope = Scope::open(req, page, true).await.map_err(graphql_error)?;
    let thread = scope
        .edit(input.id.0, &req.actor, &input.body)
        .await
        .map_err(graphql_error)?;
    Ok(UpdateNotePayload {
        note: Some(scope.saved(req, input.id.0, thread).await?),
        quick_actions_status: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) async fn destroy(
    req: &ApiRequest,
    page: i64,
    input: DestroyNoteInput,
) -> Result<DestroyNotePayload> {
    let mut scope = Scope::open(req, page, true).await.map_err(graphql_error)?;
    scope
        .delete(input.id.0, &req.actor)
        .await
        .map_err(graphql_error)?;
    scope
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

pub(in crate::v4::graphql::work_items::detail) async fn toggle(
    req: &ApiRequest,
    target: Target,
    name: &str,
) -> WebResult<Option<issue_awards::WorkItemAward>> {
    let name = issue_awards::canonical_name(name).ok_or(WebError(
        axum::http::StatusCode::UNPROCESSABLE_ENTITY,
        "Invalid emoji",
    ))?;
    let (page, note) = match target {
        Target::Wiki(page) => (page, None),
        Target::Note(id) => (
            sqlx::query_scalar("SELECT page_id FROM wiki_notes WHERE id=$1")
                .bind(id)
                .fetch_optional(&req.app.db)
                .await
                .map_err(internal)?
                .ok_or_else(missing)?,
            Some(id),
        ),
        _ => return Err(missing()),
    };
    let mut scope = Scope::open(req, page, true).await?;
    if let Some(id) = note {
        sqlx::query(
            "SELECT id FROM wiki_notes WHERE id=$1 AND page_id=$2 AND (NOT internal OR $3)",
        )
        .bind(id)
        .bind(page)
        .bind(scope.level >= 20)
        .fetch_optional(&mut *scope.tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    }
    let deleted = sqlx::query(
        "DELETE FROM wiki_awards
         WHERE page_id=$1 AND note_id IS NOT DISTINCT FROM $2 AND username=$3 AND name=$4",
    )
    .bind(page)
    .bind(note)
    .bind(&req.actor)
    .bind(name)
    .execute(&mut *scope.tx)
    .await
    .map_err(internal)?;
    let added = if deleted.rows_affected() == 0 {
        sqlx::query(
            "INSERT INTO wiki_awards(project_id,page_id,note_id,username,name)
             VALUES($1,$2,$3,$4,$5)",
        )
        .bind(scope.project)
        .bind(page)
        .bind(note)
        .bind(&req.actor)
        .bind(name)
        .execute(&mut *scope.tx)
        .await
        .map_err(internal)?;
        let (user_id, display_name) = sqlx::query_as(
            "SELECT api_id,coalesce(display_name,username) FROM accounts WHERE username=$1",
        )
        .bind(&req.actor)
        .fetch_one(&mut *scope.tx)
        .await
        .map_err(internal)?;
        Some(issue_awards::WorkItemAward {
            name: name.to_owned(),
            user_id,
            username: req.actor.clone(),
            display_name,
        })
    } else {
        None
    };
    scope.tx.commit().await.map_err(internal)?;
    Ok(added)
}

struct DiscussionId(String);
#[Scalar(name = "DiscussionID")]
impl ScalarType for DiscussionId {
    fn parse(value: Value) -> InputValueResult<Self> {
        match value {
            Value::String(s) => Ok(Self(s)),
            v => Err(InputValueError::expected_type(v)),
        }
    }
    fn to_value(&self) -> Value {
        Value::String(self.0.clone())
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct DiscussionToggleResolveInput {
    id: DiscussionId,
    resolve: bool,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct DiscussionToggleResolvePayload {
    discussion: WorkItemDiscussion,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn resolve(
    ctx: &Context<'_>,
    input: DiscussionToggleResolveInput,
) -> Result<DiscussionToggleResolvePayload> {
    let req = ctx.data::<ApiRequest>()?;
    let thread = discussion_id(&input.id.0)?;
    let page = sqlx::query_scalar("SELECT page_id FROM wiki_notes WHERE discussion_id=$1 LIMIT 1")
        .bind(thread)
        .fetch_optional(&req.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
        .ok_or_else(|| Error::new(DENIED))?;
    let mut scope = Scope::open(req, page, true).await.map_err(graphql_error)?;
    if scope.level < 20 {
        return Err(Error::new(DENIED));
    }
    let changed = sqlx::query(&format!(
        "UPDATE wiki_notes n SET resolved_at=CASE WHEN $1 THEN now() END,
             resolved_by=CASE WHEN $1 THEN $2::text END
         WHERE n.discussion_id=$3 AND n.page_id=$4 AND {THREADED}",
    ))
    .bind(input.resolve)
    .bind(&req.actor)
    .bind(thread)
    .bind(page)
    .execute(&mut *scope.tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    if changed.rows_affected() == 0 {
        return Err(Error::new(DENIED));
    }
    let (_, mut discussions, _) = scope
        .contents(req, Some(thread), None)
        .await
        .map_err(graphql_error)?;
    let discussion = discussions
        .edges
        .pop()
        .ok_or_else(|| Error::new(DENIED))?
        .node;
    scope
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(DiscussionToggleResolvePayload {
        discussion,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}
