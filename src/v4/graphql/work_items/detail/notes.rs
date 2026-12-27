pub(in crate::v4::graphql) mod design;
pub(in crate::v4::graphql) mod merge_request;
pub(in crate::v4::graphql) mod wiki;
use crate::{
    access::internal,
    v4::{
        graphql::{ApiRequest, DENIED, Time, graphql_error, pipeline_header::PipelineUser},
        issue_discussions::{self, Discussion, NoteDestination, WriteNote},
        issues, notes as issue_notes,
        web_repository::markdown,
    },
};
use async_graphql::{
    ComplexObject, Context, Enum, Error, ID, InputObject, InputValueError, InputValueResult,
    Object, Result, Scalar, ScalarType, SimpleObject, Value,
    connection::{CursorType, Edge, EmptyFields, OpaqueCursor, PageInfo},
};
use serde::Deserialize;
use std::sync::Arc;

use super::{WidgetType, awards::AwardEmojiConnection, readable_path};

pub(super) struct WorkItemWidgetNotes {
    full_path: String,
    iid: i64,
    discussion_locked: Option<bool>,
}

impl WorkItemWidgetNotes {
    pub(super) fn new(full_path: String, iid: i64, discussion_locked: Option<bool>) -> Self {
        Self {
            full_path,
            iid,
            discussion_locked,
        }
    }
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum WorkItemDiscussionsSort {
    CreatedAsc,
    CreatedDesc,
}

#[derive(Clone, Copy, Eq, PartialEq, Enum)]
enum NotesFilterType {
    AllNotes,
    OnlyComments,
    OnlyActivity,
}

#[derive(SimpleObject)]
#[graphql(complex)]
pub(in crate::v4::graphql) struct DiscussionConnection {
    edges: Vec<Edge<OpaqueCursor<i64>, WorkItemDiscussion, EmptyFields>>,
    page_info: PageInfo,
}

impl DiscussionConnection {
    pub(in crate::v4::graphql) fn empty() -> Self {
        Self {
            edges: vec![],
            page_info: PageInfo {
                start_cursor: None,
                end_cursor: None,
                has_previous_page: false,
                has_next_page: false,
            },
        }
    }
}

#[ComplexObject]
impl DiscussionConnection {
    async fn nodes(&self) -> Vec<&WorkItemDiscussion> {
        self.edges.iter().map(|edge| &edge.node).collect()
    }
}

#[Object]
impl WorkItemWidgetNotes {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::Notes
    }

    async fn discussion_locked(&self) -> Option<bool> {
        self.discussion_locked
    }

    #[graphql(complexity = "10 + child_complexity")]
    async fn discussions(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
        filter: Option<NotesFilterType>,
        sort: Option<WorkItemDiscussionsSort>,
    ) -> Result<DiscussionConnection> {
        let size = i64::from(first.unwrap_or(20));
        if !(0..=100).contains(&size) {
            return Err(Error::new("Discussion page size must be between 0 and 100"));
        }
        let offset = after.map_or(Ok(0), |value| {
            OpaqueCursor::<i64>::decode_cursor(&value)
                .ok()
                .and_then(|cursor| cursor.0.checked_add(1))
                .filter(|offset| *offset >= 0)
                .ok_or_else(|| Error::new("Invalid discussion cursor"))
        })?;
        let request = ctx.data::<ApiRequest>()?;
        let issue =
            issues::Context::issue_reader_for(&request.app, request.actor.clone(), &self.full_path)
                .await
                .map_err(graphql_error)?;
        let descending = sort == Some(WorkItemDiscussionsSort::CreatedDesc);
        let scope = match filter.unwrap_or(NotesFilterType::AllNotes) {
            NotesFilterType::AllNotes => issue_discussions::ReadScope::All,
            NotesFilterType::OnlyComments => issue_discussions::ReadScope::Comments,
            NotesFilterType::OnlyActivity => issue_discussions::ReadScope::Activity,
        };
        let (groups, total) = issue_discussions::read_page(
            &request.app,
            &issue,
            self.iid,
            size,
            offset,
            descending,
            scope,
        )
        .await
        .map_err(graphql_error)?;
        let tracker = crate::v4::integrations::tracker::load(&request.app, &issue.project)
            .await
            .map_err(graphql_error)?;
        let mut edges = Vec::with_capacity(groups.len());
        for (index, group) in groups.into_iter().enumerate() {
            edges.push(Edge::new(
                OpaqueCursor(offset + index as i64),
                discussion_object(
                    request,
                    &issue,
                    &self.full_path,
                    self.iid,
                    group,
                    tracker.as_ref(),
                )?,
            ));
        }
        // CE's externally paginated discussions use both cursors as `after` values.
        // The previous page starts after the preceding edge (-1 for page one).
        let has_previous_page = offset > 0 && !edges.is_empty();
        let has_next_page = (offset.saturating_add(size) as u64) < total && !edges.is_empty();
        let page_info = PageInfo {
            has_previous_page,
            has_next_page,
            start_cursor: has_previous_page
                .then(|| OpaqueCursor((offset - size).max(0) - 1).encode_cursor()),
            end_cursor: edges
                .last()
                .filter(|_| has_next_page)
                .map(|edge| edge.cursor.encode_cursor()),
        };
        Ok(DiscussionConnection { edges, page_info })
    }
}

fn discussion_object(
    request: &ApiRequest,
    issue: &issues::Context,
    project: &str,
    iid: i64,
    group: Discussion,
    tracker: Option<&crate::v4::integrations::tracker::Tracker>,
) -> Result<WorkItemDiscussion> {
    let notes = group
        .notes
        .into_iter()
        .map(|item| {
            let row = NoteRow::read(item.value, item.editor)?;
            Ok(note_object(request, issue, project, iid, row, tracker))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(WorkItemDiscussion {
        design_id: None,
        id: ID(format!("gid://gitlab/Discussion/{}", group.id)),
        resolved: group.resolved.unwrap_or(false),
        resolvable: group.resolvable,
        resolved_by: None,
        reply_id: ID(group.id),
        resolved_at: None,
        user_permissions: DiscussionPermissions {
            resolve_note: false,
        },
        notes: NoteConnection::all(notes),
    })
}

fn note_object(
    request: &ApiRequest,
    issue: &issues::Context,
    project: &str,
    iid: i64,
    row: NoteRow,
    tracker: Option<&crate::v4::integrations::tracker::Tracker>,
) -> WorkItemNote {
    let editable = issue.may_edit_note(&row.author.username);
    let mut author = PipelineUser::account(
        &request.app,
        row.author.id,
        row.author.username,
        row.author.name,
    );
    let url = format!(
        "{}{project}/-/work_items/{iid}#note_{}",
        request.app.origin, row.id
    );
    let last_edited =
        (row.activity.is_some() || row.updated_at != row.created_at).then_some(row.updated_at);
    if let Some(activity) = &row.activity {
        author = author.with_uploaded_avatar(activity.has_avatar);
    }
    let system_note_icon_name = match (&row.activity, row.system, row.body.as_str()) {
        (Some(activity), _, _) if activity.mention => Some("comment-dots"),
        (Some(_), _, _) => Some("pencil"),
        (_, true, "closed") => Some("issue-close"),
        (_, true, "reopened") => Some("work-item-issue"),
        _ => None,
    };
    let (body, body_html) = match &row.activity {
        Some(activity) if !activity.mention => activity.edit_body(),
        _ => {
            let html = markdown::render_tracked(&row.body, Some(issue.project.api_id), tracker);
            (row.body, html)
        }
    };
    let access = row
        .activity
        .as_ref()
        .and_then(|activity| activity.access.clone());
    WorkItemNote {
        id: ID(format!("gid://gitlab/Note/{}", row.id)),
        body_html,
        body,
        system: row.system,
        internal: row.internal,
        imported: row.imported,
        resolved: false,
        system_note_icon_name,
        created_at: Some(Time::millis(row.created_at)),
        updated_at: Some(Time::millis(row.updated_at)),
        position: None,
        last_edited_at: last_edited.map(Time::millis),
        url,
        // CE only considers external authors for the contributor badge.
        author_is_contributor: access.as_ref().map(|_| false),
        max_access_level_of_author: access,
        external_author: None,
        last_edited_by: row.editor.map(|editor| {
            PipelineUser::account(&request.app, editor.id, editor.username, editor.name)
        }),
        author,
        award_emoji: AwardEmojiConnection::new(false, false),
        user_permissions: NotePermissions {
            reposition_note: false,
            admin_note: !row.system && editable,
            create_note: false,
            resolve_note: false,
            award_emoji: !request.actor.is_empty()
                && row
                    .activity
                    .as_ref()
                    .is_some_and(|activity| activity.writable),
        },
        system_note_metadata: row.activity.is_some().then(|| SystemNoteMetadata {
            id: ID(format!("gid://gitlab/SystemNoteMetadata/{}", row.id)),
        }),
        discussion: None,
    }
}

#[derive(Deserialize)]
struct NoteRow {
    id: i64,
    body: String,
    author: NoteAuthor,
    editor: Option<NoteAuthor>,
    created_at: chrono::DateTime<chrono::Utc>,
    updated_at: chrono::DateTime<chrono::Utc>,
    system: bool,
    activity: Option<IssueActivity>,
    #[serde(default)]
    internal: bool,
    #[serde(default)]
    imported: bool,
}

impl NoteRow {
    fn read(mut note: serde_json::Value, editor: Option<serde_json::Value>) -> Result<Self> {
        if let Some(editor) = editor {
            note["editor"] = editor;
        }
        serde_json::from_value(note).map_err(|error| graphql_error(internal(error)))
    }
}

#[derive(Deserialize)]
struct IssueActivity {
    mention: bool,
    old_title: Option<String>,
    new_title: Option<String>,
    has_avatar: bool,
    writable: bool,
    access: Option<String>,
}

impl IssueActivity {
    fn edit_body(&self) -> (String, String) {
        let (Some(old), Some(new)) = (&self.old_title, &self.new_title) else {
            return (
                "changed the description".into(),
                r#"<p dir="auto">changed the description</p>"#.into(),
            );
        };
        let text = title_change(old, new);
        (
            format!("<p>{text}</p>"),
            format!(r#"<p dir="auto">{text}</p>"#),
        )
    }
}

fn title_change(old: &str, new: &str) -> String {
    use crate::web::escape;
    // shortcut: highlight one span per title, use CE's semantic diff for disjoint edits.
    // Split on character boundaries before escaping the title segments.
    let common = |a: char, b: char| (a == b).then_some(a.len_utf8());
    let start = old
        .chars()
        .zip(new.chars())
        .map_while(|(a, b)| common(a, b))
        .sum::<usize>();
    let end = old[start..]
        .chars()
        .rev()
        .zip(new[start..].chars().rev())
        .map_while(|(a, b)| common(a, b))
        .sum::<usize>();
    let prefix = escape(&old[..start]);
    let suffix = escape(&old[old.len() - end..]);
    let marked = |title: &str, class: &str| {
        let changed = escape(&title[start..title.len() - end]);
        let span = if changed.is_empty() {
            String::new()
        } else {
            format!(r#"<span class="idiff left right {class}">{changed}</span>"#)
        };
        format!(r#"<code class="idiff">{prefix}{span}{suffix}</code>"#)
    };
    format!(
        "changed title from {} to {}",
        marked(old, "deletion"),
        marked(new, "addition")
    )
}

#[derive(Deserialize)]
struct NoteAuthor {
    id: i64,
    name: String,
    username: String,
}

#[derive(SimpleObject)]
#[graphql(name = "Discussion", complex)]
struct WorkItemDiscussion {
    #[graphql(skip)]
    design_id: Option<i64>,
    id: ID,
    resolved: bool,
    resolvable: bool,
    resolved_by: Option<PipelineUser>,
    reply_id: ID,
    resolved_at: Option<Time>,
    user_permissions: DiscussionPermissions,
    notes: NoteConnection,
}

#[ComplexObject]
impl WorkItemDiscussion {
    async fn noteable(&self, ctx: &Context<'_>) -> Result<Option<super::designs::Design>> {
        match self.design_id {
            Some(id) => super::designs::Design::find(ctx.data::<ApiRequest>()?, id, None)
                .await
                .map(Some),
            None => Ok(None),
        }
    }
}

#[derive(SimpleObject)]
struct DiscussionPermissions {
    resolve_note: bool,
}

pub(in crate::v4::graphql) struct NoteConnection {
    nodes: Vec<WorkItemNote>,
    offset: i64,
    total: Option<i64>,
}

impl NoteConnection {
    fn all(nodes: Vec<WorkItemNote>) -> Self {
        Self {
            nodes,
            offset: 0,
            total: None,
        }
    }
}

#[Object]
impl NoteConnection {
    async fn nodes(&self) -> &[WorkItemNote] {
        &self.nodes
    }

    async fn count(&self) -> i64 {
        self.total.unwrap_or(self.nodes.len() as i64)
    }

    async fn page_info(&self) -> PageInfo {
        let end = self.offset + self.nodes.len() as i64;
        PageInfo {
            has_previous_page: self.offset > 0,
            has_next_page: self.total.is_some_and(|total| end < total),
            start_cursor: self
                .nodes
                .first()
                .map(|_| OpaqueCursor(self.offset).encode_cursor()),
            end_cursor: self
                .nodes
                .last()
                .map(|_| OpaqueCursor(end - 1).encode_cursor()),
        }
    }
}

#[derive(SimpleObject, Deserialize)]
struct DiffPosition {
    old_path: String,
    new_path: String,
    old_line: Option<i32>,
    new_line: Option<i32>,
    // Repository positions omit the image coordinates from CE design queries.
    #[serde(skip)]
    diff_refs: Option<super::designs::DiffRefs>,
    x: Option<i32>,
    y: Option<i32>,
    width: Option<i32>,
    height: Option<i32>,
}

#[derive(SimpleObject)]
#[graphql(name = "Note")]
pub(in crate::v4::graphql) struct WorkItemNote {
    id: ID,
    body: String,
    body_html: String,
    system: bool,
    internal: bool,
    imported: bool,
    resolved: bool,
    system_note_icon_name: Option<&'static str>,
    created_at: Option<Time>,
    updated_at: Option<Time>,
    position: Option<DiffPosition>,
    last_edited_at: Option<Time>,
    url: String,
    author_is_contributor: Option<bool>,
    max_access_level_of_author: Option<String>,
    external_author: Option<String>,
    last_edited_by: Option<PipelineUser>,
    author: PipelineUser,
    award_emoji: AwardEmojiConnection,
    user_permissions: NotePermissions,
    system_note_metadata: Option<SystemNoteMetadata>,
    discussion: Option<Arc<WorkItemDiscussion>>,
}

#[derive(SimpleObject)]
struct NotePermissions {
    reposition_note: bool,
    admin_note: bool,
    create_note: bool,
    resolve_note: bool,
    award_emoji: bool,
}

#[derive(SimpleObject)]
struct SystemNoteMetadata {
    id: ID,
}

#[derive(Clone, Copy)]
pub(super) enum Target {
    Item(i64),
    MergeRequest(i64),
    Wiki(i64),
    Design(i64),
    Note(i64),
}

impl Target {
    pub(super) fn parse(text: &str) -> Option<Self> {
        let (kind, id) = text.strip_prefix("gid://gitlab/")?.split_once('/')?;
        let id = id.parse::<i64>().ok().filter(|id| *id > 0)?;
        match kind {
            "WorkItem" => Some(Self::Item(id)),
            "MergeRequest" => Some(Self::MergeRequest(id)),
            "WikiPage::Meta" => Some(Self::Wiki(id)),
            "DesignManagement::Design" => Some(Self::Design(id)),
            "Note" => Some(Self::Note(id)),
            _ => None,
        }
    }

    pub(super) fn value(self) -> Value {
        let (kind, id) = match self {
            Self::Item(id) => ("WorkItem", id),
            Self::MergeRequest(id) => ("MergeRequest", id),
            Self::Wiki(id) => ("WikiPage::Meta", id),
            Self::Design(id) => ("DesignManagement::Design", id),
            Self::Note(id) => ("Note", id),
        };
        Value::String(format!("gid://gitlab/{kind}/{id}"))
    }
}

struct NoteableId(Target);

#[Scalar(name = "NoteableID")]
impl ScalarType for NoteableId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(text) = value else {
            return Err(InputValueError::expected_type(value));
        };
        Target::parse(&text)
            .filter(|target| !matches!(target, Target::Note(_)))
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid noteable ID"))
    }

    fn to_value(&self) -> Value {
        self.0.value()
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct CreateNoteInput {
    noteable_id: NoteableId,
    body: String,
    discussion_id: Option<ID>,
    internal: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct CreateNotePayload {
    note: Option<WorkItemNote>,
    quick_actions_status: Option<QuickActionsStatus>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
struct QuickActionsStatus {
    error_messages: Vec<String>,
    messages: Vec<String>,
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: CreateNoteInput,
) -> Result<CreateNotePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let id = match input.noteable_id.0 {
        Target::Item(id) => id,
        Target::MergeRequest(id) => {
            return merge_request::create(request, id, input)
                .await
                .map_err(graphql_error);
        }
        Target::Wiki(page) => return wiki::create(request, page, input).await,
        Target::Design(id) => return design::reply(request, id, input).await,
        Target::Note(_) => return Err(Error::new(DENIED)),
    };
    let (project, iid) = readable_path(request, id)
        .await?
        .ok_or_else(|| Error::new(DENIED))?;
    let destination = match input.discussion_id.as_ref() {
        Some(id) => NoteDestination::Reply(
            id.strip_prefix("gid://gitlab/Discussion/")
                .ok_or_else(|| Error::new("Invalid discussion ID"))?,
        ),
        None => NoteDestination::Individual,
    };
    let (issue, id, group) = issue_discussions::write(
        &request.app,
        &request.headers,
        &project,
        iid,
        WriteNote {
            body: &input.body,
            destination,
            internal: input.internal.unwrap_or_default(),
        },
    )
    .await
    .map_err(graphql_error)?;
    let saved = group
        .notes
        .iter()
        .find(|item| item.value["id"].as_i64() == Some(id))
        .ok_or_else(|| Error::new("The saved note is missing from its discussion"))?;
    let row = NoteRow::deserialize(&saved.value).map_err(|error| graphql_error(internal(error)))?;
    let tracker = crate::v4::integrations::tracker::load(&request.app, &issue.project)
        .await
        .map_err(graphql_error)?;
    let mut note = note_object(request, &issue, &project, iid, row, tracker.as_ref());
    let discussion = discussion_object(request, &issue, &project, iid, group, tracker.as_ref())?;
    note.discussion = Some(Arc::new(discussion));
    Ok(CreateNotePayload {
        note: Some(note),
        quick_actions_status: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(Clone, Copy)]
struct NoteId(i64);

#[Scalar(name = "NoteID")]
impl ScalarType for NoteId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(value) = value else {
            return Err(InputValueError::expected_type(value));
        };
        value
            .strip_prefix("gid://gitlab/Note/")
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid note ID"))
    }

    fn to_value(&self) -> Value {
        Value::String(format!("gid://gitlab/Note/{}", self.0))
    }
}

async fn note_path(request: &ApiRequest, note: NoteId) -> Result<(String, i64)> {
    let item: i64 = sqlx::query_scalar("SELECT issue_id FROM issue_notes WHERE id=$1")
        .bind(note.0)
        .fetch_optional(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?
        .ok_or_else(|| Error::new(DENIED))?;
    readable_path(request, item)
        .await?
        .ok_or_else(|| Error::new(DENIED))
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct UpdateNoteInput {
    id: NoteId,
    body: String,
    confidential: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct UpdateNotePayload {
    note: Option<WorkItemNote>,
    quick_actions_status: Option<QuickActionsStatus>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn update(
    ctx: &Context<'_>,
    input: UpdateNoteInput,
) -> Result<UpdateNotePayload> {
    let request = ctx.data::<ApiRequest>()?;
    if let Some(id) = design::note_design(request, input.id.0).await? {
        return design::update(request, id, input).await;
    }
    if let Some(page) = wiki::note_page(request, input.id.0).await? {
        return wiki::update(request, page, input).await;
    }
    if let Some(note) = merge_request::update(request, &input)
        .await
        .map_err(graphql_error)?
    {
        return Ok(UpdateNotePayload {
            note: Some(note),
            quick_actions_status: None,
            errors: vec![],
            client_mutation_id: input.client_mutation_id,
        });
    }
    let (project, iid) = note_path(request, input.id).await?;
    let (issue, note) = issue_notes::update(
        &request.app,
        &request.headers,
        issue_notes::ISSUE,
        &issue_notes::NotePath::direct(project.clone(), iid, input.id.0),
        Some(&input.body),
        input.confidential,
    )
    .await
    .map_err(graphql_error)?;
    let row = NoteRow::read(
        note.json(issue_notes::ISSUE, issue.project.api_id, iid),
        note.editor,
    )?;
    let tracker = crate::v4::integrations::tracker::load(&request.app, &issue.project)
        .await
        .map_err(graphql_error)?;
    Ok(UpdateNotePayload {
        note: Some(note_object(
            request,
            &issue,
            &project,
            iid,
            row,
            tracker.as_ref(),
        )),
        quick_actions_status: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct DestroyNoteInput {
    id: NoteId,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct DestroyNotePayload {
    note: Option<WorkItemNote>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn destroy(
    ctx: &Context<'_>,
    input: DestroyNoteInput,
) -> Result<DestroyNotePayload> {
    let request = ctx.data::<ApiRequest>()?;
    if let Some(id) = design::note_design(request, input.id.0).await? {
        return design::destroy(request, id, input).await;
    }
    if let Some(page) = wiki::note_page(request, input.id.0).await? {
        return wiki::destroy(request, page, input).await;
    }
    let (project, iid) = note_path(request, input.id).await?;
    issue_notes::delete(
        &request.app,
        &request.headers,
        issue_notes::ISSUE,
        &issue_notes::NotePath::direct(project.clone(), iid, input.id.0),
    )
    .await
    .map_err(graphql_error)?;
    Ok(DestroyNotePayload {
        note: None,
        errors: Vec::new(),
        client_mutation_id: input.client_mutation_id,
    })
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
    let id = &input.id.0;
    let discussion = match id.strip_prefix("gid://gitlab/Discussion/") {
        Some(thread) if thread.starts_with("design-") => {
            design::resolve(req, id, input.resolve).await?
        }
        Some(thread) if thread.len() == 40 && thread.bytes().all(|b| b.is_ascii_hexdigit()) => {
            merge_request::resolve(req, thread, input.resolve)
                .await
                .map_err(graphql_error)?
        }
        _ => wiki::resolve(req, id, input.resolve).await?,
    };
    Ok(DiscussionToggleResolvePayload {
        discussion,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}
