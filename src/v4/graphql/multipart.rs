//! Keep JSON and form requests on the same query budget. Multipart operations use
//! the same schema and authorization path, with a separate bounded file budget.
use crate::{
    App,
    access::{WebError, WebResult, authenticated_v4, v4_header_token},
    v4::bad_request,
};
use async_graphql::{BatchRequest, InputValueError, InputValueResult, Scalar, ScalarType, Value};
use axum::{
    Form, Json,
    body::{Body, Bytes, to_bytes},
    extract::{FromRequest, Multipart, Request},
    http::{StatusCode, header},
    response::{IntoResponse, Response},
};
use std::collections::HashMap;
use uuid::Uuid;

const DOCUMENT_LIMIT: usize = 128 * 1024;
pub(super) const BODY_LIMIT: usize = 16 * 1024 * 1024;
pub(super) const MAX_FILES: usize = 10;

pub(super) struct Payload(pub(super) BatchRequest);

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct QueryForm {
    query: String,
    operation_name: Option<String>,
    variables: Option<String>,
}

pub(super) struct File {
    pub(super) name: String,
    pub(super) bytes: Bytes,
}
pub(super) type Files = HashMap<Uuid, File>;

// Use request-local handles. A value supplied by a JSON client or a literal
// in the query can never index an unchecked multipart file slot.
pub(super) struct Upload(pub(super) Uuid);

#[Scalar(name = "Upload")]
impl ScalarType for Upload {
    fn parse(value: Value) -> InputValueResult<Self> {
        let Value::String(handle) = value else {
            return Err(InputValueError::expected_type(value));
        };
        Uuid::parse_str(&handle)
            .map(Self)
            .map_err(|_| InputValueError::custom("Expected a multipart upload"))
    }
    fn to_value(&self) -> Value {
        Value::Null
    }
}

impl FromRequest<App> for Payload {
    type Rejection = Response;
    async fn from_request(request: Request, app: &App) -> Result<Self, Response> {
        let multipart = request
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.split(';').next())
            .is_some_and(|s| s.trim().eq_ignore_ascii_case("multipart/form-data"));
        if !multipart {
            let (parts, body) = request.into_parts();
            let bytes = to_bytes(body, DOCUMENT_LIMIT)
                .await
                .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE.into_response())?;
            let request = Request::from_parts(parts, Body::from(bytes));
            if crate::v4::input::is_form(&request) {
                if v4_header_token(request.headers())
                    .map_err(IntoResponse::into_response)?
                    .is_none()
                {
                    return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE.into_response());
                }
                let Form(fields) = Form::<QueryForm>::from_request(request, app)
                    .await
                    .map_err(|_| bad_request("Invalid GraphQL form").into_response())?;
                let mut query = async_graphql::Request::new(fields.query);
                query.operation_name = fields.operation_name;
                if let Some(variables) = fields.variables {
                    query.variables = serde_json::from_str(&variables)
                        .map_err(|_| bad_request("Invalid GraphQL variables").into_response())?;
                }
                return Ok(Self(BatchRequest::Single(query)));
            }
            let Json(query) = Json::<BatchRequest>::from_request(request, app)
                .await
                .map_err(IntoResponse::into_response)?;
            return Ok(Self(query));
        }
        authenticated_v4(&app.db, request.headers())
            .await
            .map_err(IntoResponse::into_response)?;
        let form = Multipart::from_request(request, app)
            .await
            .map_err(IntoResponse::into_response)?;
        parse(form)
            .await
            .map(Self)
            .map_err(IntoResponse::into_response)
    }
}

fn invalid() -> WebError {
    bad_request("Invalid GraphQL multipart request")
}

async fn parse(mut form: Multipart) -> WebResult<BatchRequest> {
    let mut request = None;
    let mut paths: Option<HashMap<String, Vec<String>>> = None;
    let mut parts = HashMap::new();
    while let Some(field) = form
        .next_field()
        .await
        .map_err(|error| WebError(error.status(), "Invalid GraphQL multipart request"))?
    {
        let key = field.name().ok_or_else(invalid)?.to_owned();
        let name = field.file_name().map(str::to_owned);
        let bytes = field
            .bytes()
            .await
            .map_err(|error| WebError(error.status(), "Invalid GraphQL multipart request"))?;
        match key.as_str() {
            "operations" if request.is_none() && bytes.len() <= DOCUMENT_LIMIT => {
                request = Some(
                    serde_json::from_slice::<async_graphql::Request>(&bytes)
                        .map_err(|_| invalid())?,
                );
            }
            "map" if paths.is_none() && bytes.len() <= DOCUMENT_LIMIT => {
                paths = Some(serde_json::from_slice(&bytes).map_err(|_| invalid())?);
            }
            _ if key != "map" && key != "operations" && parts.len() < MAX_FILES => {
                let name = name.ok_or_else(invalid)?;
                if parts.insert(key, File { name, bytes }).is_some() {
                    return Err(invalid());
                }
            }
            _ => return Err(invalid()),
        }
    }
    let mut request = request.ok_or_else(invalid)?;
    let paths = paths.ok_or_else(invalid)?;
    if paths.is_empty() || paths.len() != parts.len() {
        return Err(invalid());
    }
    let mut files = Files::new();
    for (key, targets) in paths {
        let file = parts.remove(&key).ok_or_else(invalid)?;
        let handle = Uuid::new_v4();
        if targets.is_empty() {
            return Err(invalid());
        }
        for target in targets {
            let mut steps = target
                .strip_prefix("variables.")
                .ok_or_else(invalid)?
                .split('.');
            let mut slot = request
                .variables
                .get_mut(steps.next().ok_or_else(invalid)?)
                .ok_or_else(invalid)?;
            for step in steps {
                slot = match slot {
                    Value::List(items) => {
                        items.get_mut(step.parse::<usize>().map_err(|_| invalid())?)
                    }
                    Value::Object(object) => object.get_mut(step),
                    _ => None,
                }
                .ok_or_else(invalid)?;
            }
            if !matches!(slot, Value::Null) {
                return Err(invalid());
            }
            *slot = Value::String(handle.to_string());
        }
        files.insert(handle, file);
    }
    Ok(BatchRequest::Single(request.data(files)))
}
