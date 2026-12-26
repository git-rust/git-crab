use crate::{
    access::internal,
    v4::{
        graphql::{ApiRequest, graphql_error, pipeline_header::PipelineUser},
        issue_awards,
    },
};
use async_graphql::{
    Context, Error, InputObject, InputValueError, InputValueResult, Object, Result, Scalar,
    ScalarType, SimpleObject, Value,
    connection::{Connection, CursorType, Edge, OpaqueCursor},
};
use axum::http::StatusCode;
use uuid::Uuid;

use super::{
    WidgetType,
    notes::{Target, wiki},
};

pub(in crate::v4::graphql) type AwardEmojiConnection = Connection<OpaqueCursor<i64>, AwardEmoji>;

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct AwardEmoji {
    pub(super) name: String,
    pub(super) user: PipelineUser,
}

struct AwardableId(Target);

#[Scalar(name = "AwardableID")]
impl ScalarType for AwardableId {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(text) = value else {
            return Err(InputValueError::expected_type(value));
        };
        Target::parse(&text)
            .filter(|target| !matches!(target, Target::MergeRequest(_) | Target::Design(_)))
            .map(Self)
            .ok_or_else(|| InputValueError::custom("Invalid awardable ID"))
    }

    fn to_value(&self) -> Value {
        self.0.value()
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct AwardEmojiToggleInput {
    awardable_id: AwardableId,
    name: String,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct AwardEmojiTogglePayload {
    award_emoji: Option<AwardEmoji>,
    toggled_on: bool,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn toggle(
    ctx: &Context<'_>,
    input: AwardEmojiToggleInput,
) -> Result<AwardEmojiTogglePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let result = match input.awardable_id.0 {
        Target::Item(id) => {
            issue_awards::toggle_work_item(&request.app, &request.headers, id, &input.name).await
        }
        target => wiki::toggle(request, target, &input.name).await,
    };
    let (award_emoji, errors) = match result {
        Ok(award) => (
            award.map(|award| AwardEmoji {
                name: award.name,
                user: PipelineUser::account(
                    &request.app,
                    award.user_id,
                    award.username,
                    award.display_name,
                ),
            }),
            Vec::new(),
        ),
        Err(error) if error.0 == StatusCode::UNPROCESSABLE_ENTITY => {
            (None, vec![error.1.to_owned()])
        }
        Err(error) => return Err(graphql_error(error)),
    };
    Ok(AwardEmojiTogglePayload {
        toggled_on: award_emoji.is_some(),
        award_emoji,
        errors,
        client_mutation_id: input.client_mutation_id,
    })
}

pub(super) struct WorkItemWidgetAwardEmoji {
    pub(super) project: Uuid,
    pub(super) issue: i64,
    pub(super) upvotes: i32,
    pub(super) downvotes: i32,
}

#[Object]
impl WorkItemWidgetAwardEmoji {
    #[graphql(name = "type")]
    async fn kind(&self) -> WidgetType {
        WidgetType::AwardEmoji
    }

    async fn upvotes(&self) -> i32 {
        self.upvotes
    }

    async fn downvotes(&self) -> i32 {
        self.downvotes
    }

    async fn new_custom_emoji_path(&self) -> Option<String> {
        None
    }

    async fn award_emoji(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        after: Option<String>,
    ) -> Result<AwardEmojiConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let first = first.unwrap_or(20);
        if !(0..=100).contains(&first) {
            return Err(Error::new("Award page size must be between 0 and 100"));
        }
        let after = after
            .map(|cursor| {
                OpaqueCursor::<i64>::decode_cursor(&cursor)
                    .ok()
                    .map(|cursor| cursor.0)
                    .filter(|id| *id > 0)
                    .ok_or_else(|| Error::new("Invalid award cursor"))
            })
            .transpose()?;
        let rows: Vec<(i64, String, i64, String, String)> = sqlx::query_as(
            "SELECT w.id,w.name,u.api_id,u.username,coalesce(u.display_name,u.username)
             FROM issue_awards w JOIN accounts u ON u.username=w.username
             WHERE w.issue_id=$3 AND w.id>$4
               AND EXISTS(SELECT FROM forge_readable_issues($1,$2) visible WHERE visible.id=w.issue_id)
             ORDER BY w.id LIMIT $5",
        )
        .bind(&request.actor)
        .bind(self.project)
        .bind(self.issue)
        .bind(after.unwrap_or_default())
        .bind(i64::from(first) + 1)
        .fetch_all(&request.app.db)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
        let first = first as usize;
        let mut connection = Connection::new(after.is_some(), rows.len() > first);
        connection.edges.extend(rows.into_iter().take(first).map(
            |(id, name, user_id, username, display_name)| {
                Edge::new(
                    OpaqueCursor(id),
                    AwardEmoji {
                        name,
                        user: PipelineUser::account(&request.app, user_id, username, display_name),
                    },
                )
            },
        ));
        Ok(connection)
    }
}
