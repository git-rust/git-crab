//! Search only topics attached to projects visible to this viewer.
use super::{
    ApiRequest, ID, InputValueError, InputValueResult, Result, Scalar, ScalarType, SimpleObject,
    Value, graphql_error, internal,
};

pub(super) struct OrganizationId;

#[Scalar(name = "OrganizationsOrganizationID")]
impl ScalarType for OrganizationId {
    fn parse(value: Value) -> InputValueResult<Self> {
        if value == Self.to_value() {
            Ok(Self)
        } else {
            Err(InputValueError::custom("Unknown organization"))
        }
    }

    fn to_value(&self) -> Value {
        Value::String("gid://gitlab/Organizations::Organization/1".into())
    }
}

#[derive(SimpleObject)]
#[graphql(name = "ProjectsTopic")]
struct Topic {
    id: ID,
    name: String,
    title: String,
    avatar_url: Option<String>,
}

#[derive(SimpleObject)]
#[graphql(name = "TopicConnection")]
pub(super) struct Topics {
    nodes: Vec<Topic>,
}

pub(super) async fn search(
    request: &ApiRequest,
    term: Option<String>,
    limit: i32,
) -> Result<Topics> {
    let topics: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT t.name FROM forge_visible_projects($1) v
         JOIN projects p ON p.id=v.id CROSS JOIN LATERAL unnest(p.topics) t(name)
         WHERE strpos(lower(t.name),lower($2))>0 ORDER BY t.name LIMIT $3",
    )
    .bind(&request.actor)
    .bind(term.unwrap_or_default().trim())
    .bind(limit)
    .fetch_all(&request.app.db)
    .await
    .map_err(|e| graphql_error(internal(e)))?;
    Ok(Topics {
        nodes: topics
            .into_iter()
            .map(|name| Topic {
                id: ID(format!(
                    "gid://gitlab/Projects::Topic/{}",
                    percent_encoding::utf8_percent_encode(
                        &name,
                        percent_encoding::NON_ALPHANUMERIC
                    )
                )),
                title: name.clone(),
                name,
                avatar_url: None,
            })
            .collect(),
    })
}
