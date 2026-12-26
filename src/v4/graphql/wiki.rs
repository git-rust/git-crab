use super::{
    ApiRequest, graphql_error,
    project_id::ProjectId,
    work_items::detail::{awards::AwardEmojiConnection, notes::DiscussionConnection},
};
use async_graphql::{
    Context, ID, InputObject, InputValueError, InputValueResult, Result, Scalar, ScalarType,
    SimpleObject, Value,
};

pub(super) struct NamespaceId(String);

#[Scalar(name = "NamespaceID")]
impl ScalarType for NamespaceId {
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

const PREFIX: &str = "gid://gitlab/WikiPage::Meta/";
struct MetaId(i64);
#[Scalar(name = "WikiPageMetaID")]
impl ScalarType for MetaId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(s) = value else {
            return Err(InputValueError::expected_type(value));
        };
        s.strip_prefix(PREFIX)
            .and_then(|v| v.parse().ok())
            .filter(|v| *v > 0)
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid wiki page ID"))
    }
    fn to_value(&self) -> Value {
        Value::String(format!("{PREFIX}{}", self.0))
    }
}
#[derive(SimpleObject)]
struct WikiPagePermissions {
    mark_note_as_internal: bool,
    award_emoji: bool,
}
#[derive(SimpleObject)]
pub(super) struct WikiPageMeta {
    id: ID,
    title: String,
    subscribed: bool,
    award_emoji: AwardEmojiConnection,
    user_permissions: WikiPagePermissions,
    discussions: DiscussionConnection,
}

impl WikiPageMeta {
    async fn new(req: &ApiRequest, (id, title, subscribed): (i64, String, bool)) -> Result<Self> {
        let (award_emoji, discussions, allowed, internal) =
            super::work_items::detail::notes::wiki::read(req, id).await?;
        Ok(Self {
            id: ID(format!("{PREFIX}{id}")),
            title,
            subscribed,
            award_emoji,
            user_permissions: WikiPagePermissions {
                mark_note_as_internal: internal,
                award_emoji: allowed,
            },
            discussions,
        })
    }
}
pub(super) async fn read(
    ctx: &Context<'_>,
    project: Option<ProjectId>,
    slug: Option<String>,
) -> Result<Option<WikiPageMeta>> {
    let (Some(project), Some(slug)) = (project, slug) else {
        return Ok(None);
    };
    let req = ctx.data::<ApiRequest>()?;
    let row = crate::v4::wiki::metadata(&req.app, &req.headers, project.number(), &slug)
        .await
        .map_err(graphql_error)?;
    match row {
        Some(row) => WikiPageMeta::new(req, row).await.map(Some),
        None => Ok(None),
    }
}
#[derive(InputObject)]
pub(super) struct WikiPageSubscribeInput {
    id: MetaId,
    subscribed: bool,
    client_mutation_id: Option<String>,
}
#[derive(SimpleObject)]
pub(super) struct WikiPageSubscribePayload {
    wiki_page: WikiPageMeta,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(super) async fn subscribe(
    ctx: &Context<'_>,
    input: WikiPageSubscribeInput,
) -> Result<WikiPageSubscribePayload> {
    let req = ctx.data::<ApiRequest>()?;
    let title = crate::v4::wiki::subscribe(&req.app, &req.headers, input.id.0, input.subscribed)
        .await
        .map_err(graphql_error)?;
    Ok(WikiPageSubscribePayload {
        wiki_page: WikiPageMeta::new(req, (input.id.0, title, input.subscribed)).await?,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(SimpleObject)]
pub(super) struct WikiPageConnection {
    nodes: Vec<WikiPage>,
    page_info: async_graphql::connection::PageInfo,
}

#[derive(SimpleObject)]
pub(super) struct WikiPage {
    pub(super) id: ID,
    pub(super) title: String,
    pub(super) slug: Option<String>,
    pub(super) web_url: String,
}

pub(super) async fn list(
    ctx: &Context<'_>,
    project: &crate::v4::Project,
    first: Option<i32>,
    after: Option<String>,
) -> Result<Option<WikiPageConnection>> {
    use base64::{Engine as _, engine::general_purpose::STANDARD};
    let req = ctx.data::<ApiRequest>()?;
    if !project.code_visible() {
        return Ok(None);
    }
    let mut tx = req
        .app
        .db
        .begin()
        .await
        .map_err(crate::access::internal)
        .map_err(graphql_error)?;
    if let Err(error) = crate::v4::wiki::access(&mut tx, project.id, &req.actor).await {
        if error.0.is_client_error() {
            return Ok(None);
        }
        return Err(graphql_error(error));
    }
    let limit = i64::from(first.unwrap_or(100).clamp(0, 100));
    let offset = match after.filter(|value| !value.trim().is_empty()) {
        None => 0,
        Some(cursor) => STANDARD
            .decode(cursor)
            .ok()
            .and_then(|bytes| String::from_utf8(bytes).ok())
            .and_then(|offset| offset.parse::<i64>().ok())
            .ok_or_else(|| async_graphql::Error::new("Invalid pagination cursor"))?
            .max(0),
    };
    // Probe for one extra result. CE omits the cursor even on a full final page.
    let mut rows: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT page_id,title,slug FROM (SELECT DISTINCT ON (slug) page_id,title,slug,removed
         FROM wiki_edits WHERE project_id=$1 ORDER BY slug,seq DESC) AS current
         WHERE NOT removed ORDER BY slug COLLATE \"C\" LIMIT $2 OFFSET $3",
    )
    .bind(project.id)
    .bind(if limit == 0 { 0 } else { limit + 1 })
    .bind(offset)
    .fetch_all(&mut *tx)
    .await
    .map_err(crate::access::internal)
    .map_err(graphql_error)?;
    let more = rows.len() > limit as usize;
    rows.truncate(limit as usize);
    let mut nodes = Vec::with_capacity(rows.len());
    for (id, title, slug) in rows {
        let path =
            crate::v4::wiki::web::article_path(&req.app, &project.owner, &project.name, &slug)
                .map_err(graphql_error)?;
        nodes.push(WikiPage {
            id: ID(format!("{PREFIX}{id}")),
            title,
            slug: Some(slug),
            web_url: format!("{}{}", req.app.origin, path.trim_start_matches('/')),
        });
    }
    Ok(Some(WikiPageConnection {
        nodes,
        page_info: async_graphql::connection::PageInfo {
            has_previous_page: false,
            has_next_page: more,
            start_cursor: None,
            end_cursor: more.then(|| STANDARD.encode((offset + limit).to_string())),
        },
    }))
}
