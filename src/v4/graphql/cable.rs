//! Same-origin Action Cable transport for CE's GraphQL and MR notes channels.
mod notes;

use super::{ApiRequest, ApiSchema, DENIED, mr_list};
use crate::{App, access::WebResult, sessions};
use async_graphql::{
    Context, Error, InputValueResult, Request, Result, Scalar, ScalarType, Subscription, Value,
    parser::types::OperationType,
};
use axum::{
    Extension,
    extract::{
        State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::HeaderMap,
    response::Response,
};
use futures_util::{Stream, StreamExt};
use serde::Deserialize;
use serde_json::json;
use sqlx::{PgPool, postgres::PgListener};
use std::sync::Arc;
use tokio::{
    sync::{Mutex, broadcast},
    time::{Duration, interval, sleep},
};
use tokio_stream::StreamMap;

// One PostgreSQL listener per process while at least one subscription
// is active. None means a reconnect may have missed changes, so refetch.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Update {
    Reviewers(i64),
    Notes(i64),
}

type Events = broadcast::Sender<Option<Update>>;
type Inbox = Mutex<broadcast::Receiver<Option<Update>>>;

#[derive(Clone, Default)]
pub(super) struct Updates(Arc<Mutex<Option<Events>>>);

async fn listen(db: &PgPool) -> sqlx::Result<PgListener> {
    let mut listener = PgListener::connect_with(db).await?;
    listener.listen("forge_mr_reviewers").await?;
    listener.listen("forge_mr_notes").await?;
    Ok(listener)
}

impl Updates {
    async fn subscribe(&self, db: &PgPool) -> sqlx::Result<Inbox> {
        let mut active = self.0.lock().await;
        if let Some(sender) = active.as_ref() {
            return Ok(Mutex::new(sender.subscribe()));
        }
        let listener = listen(db).await?;
        let (sender, inbox) = broadcast::channel(128);
        *active = Some(sender.clone());
        tokio::spawn(self.clone().forward(db.clone(), listener, sender));
        Ok(Mutex::new(inbox))
    }

    async fn forward(self, db: PgPool, listener: PgListener, sender: Events) {
        let mut listener = Some(listener);
        loop {
            let notification = tokio::select! {
                _ = sender.closed() => {
                    // A new subscriber may have arrived while acquiring the lock.
                    let mut active = self.0.lock().await;
                    if sender.receiver_count() == 0 {
                        *active = None;
                        return;
                    }
                    continue;
                }
                event = async {
                    if let Some(pg) = listener.as_mut() {
                        return pg.try_recv().await;
                    }
                    // SQLx reconnects after ordinary disconnects. Back off when
                    // the database itself is unavailable.
                    sleep(Duration::from_secs(1)).await;
                    listener = Some(listen(&db).await?);
                    Ok(None)
                } => event,
            };
            let update = match notification {
                Ok(Some(message)) => {
                    let Ok(id) = message.payload().parse() else {
                        continue;
                    };
                    Some(match message.channel() {
                        "forge_mr_reviewers" => Update::Reviewers(id),
                        "forge_mr_notes" => Update::Notes(id),
                        _ => continue,
                    })
                }
                Ok(None) => None,
                Err(sqlx::Error::PoolClosed) => {
                    *self.0.lock().await = None;
                    return;
                }
                Err(_) => {
                    listener = None;
                    continue;
                }
            };
            let _ = sender.send(update);
        }
    }
}

struct IssuableId(mr_list::MergeRequestId);

#[Scalar(name = "IssuableID")]
impl ScalarType for IssuableId {
    fn parse(value: Value) -> InputValueResult<Self> {
        mr_list::MergeRequestId::parse(value)
            .map(Self)
            .map_err(|e| e.propagate())
    }

    fn to_value(&self) -> Value {
        self.0.to_value()
    }
}

pub(super) struct Subscriptions;

#[Subscription]
impl Subscriptions {
    async fn merge_request_reviewers_updated<'a>(
        &self,
        ctx: &'a Context<'_>,
        issuable_id: IssuableId,
    ) -> Result<impl Stream<Item = Result<mr_list::MergeRequestObject>> + 'a> {
        let request = ctx.data::<ApiRequest>()?;
        let mut events = ctx.data::<Inbox>()?.lock().await;
        let IssuableId(mr_list::MergeRequestId(id)) = issuable_id;
        Ok(async_stream::try_stream! {
            loop {
                match events.recv().await {
                    Ok(Some(changed)) if changed != Update::Reviewers(id) => continue,
                    Err(broadcast::error::RecvError::Closed) => break,
                    // A slow client needs only the current state.
                    Ok(_) | Err(broadcast::error::RecvError::Lagged(_)) => {}
                }
                // A tab can outlive a session or membership. Recheck both before
                // resolving the GraphQL selection through the normal read path.
                let actor = super::super::viewer(&request.app, &request.headers).await
                    .map_err(|_| Error::new(DENIED))?;
                if actor != request.actor { break; }
                let Some(review) = mr_list::by_id(ctx, mr_list::MergeRequestId(id)).await? else { break };
                yield review;
            }
        })
    }
}

pub(super) async fn upgrade(
    State(app): State<App>,
    Extension(schema): Extension<ApiSchema>,
    Extension(updates): Extension<Updates>,
    headers: HeaderMap,
    socket: WebSocketUpgrade,
) -> WebResult<Response> {
    if !sessions::same_origin(&app, &headers)
        || sessions::browser_session_digest(&headers).is_none()
    {
        return Err(crate::access::missing());
    }
    let actor = super::super::viewer(&app, &headers).await?;
    let request = ApiRequest {
        app,
        actor,
        headers,
    };
    Ok(socket
        .protocols(["actioncable-v1-json"])
        .max_frame_size(128 * 1024)
        .max_message_size(128 * 1024)
        .on_upgrade(move |socket| async move {
            let _ = serve(socket, schema, request, updates).await;
        }))
}

#[derive(Deserialize)]
struct Command {
    command: String,
    identifier: String,
}

#[derive(Deserialize)]
struct Channel {
    channel: String,
    #[serde(flatten)]
    request: Request,
}

fn subscription(identifier: &str) -> Option<Request> {
    let Channel {
        channel,
        mut request,
    } = serde_json::from_str(identifier).ok()?;
    if channel != "GraphqlChannel"
        || request.operation_name.as_deref() != Some("mergeRequestReviewersUpdated")
    {
        return None;
    }
    let document = request.parsed_query().ok()?;
    if document
        .operations
        .iter()
        .any(|(_, op)| op.node.ty != OperationType::Subscription)
    {
        return None;
    }
    Some(request.disable_introspection())
}

async fn serve(
    mut socket: WebSocket,
    schema: ApiSchema,
    request: ApiRequest,
    updates: Updates,
) -> Result<(), axum::Error> {
    let mut streams = StreamMap::new();
    let mut ping = interval(Duration::from_secs(3));
    socket.send(Message::text(r#"{"type":"welcome"}"#)).await?;
    loop {
        let reply = tokio::select! {
            _ = ping.tick() => json!({"type":"ping", "message":chrono::Utc::now().timestamp()}),
            Some((identifier, message)) = streams.next(), if !streams.is_empty() => {
                json!({"identifier":identifier, "message":message})
            }
            incoming = socket.recv() => {
                let Some(incoming) = incoming else {break};
                let text = match incoming? {
                    Message::Text(text) => text,
                    Message::Close(_) => break,
                    _ => continue,
                };
                let Ok(Command { command, identifier }) = serde_json::from_str(&text) else { break };
                if command == "unsubscribe" {
                    streams.remove(&identifier);
                    continue;
                }
                if command != "subscribe" { continue; }
                // Register before confirming, so an immediate mutation cannot
                // race the first poll of the lazy GraphQL response stream.
                let stream = if streams.len() >= 16 {
                    None
                } else if let Some(query) = subscription(&identifier)
                    && let Ok(inbox) = updates.subscribe(&request.app.db).await {
                    Some(schema.execute_stream(query.data(request.clone()).data(inbox))
                        .map(|result| json!({"result":result, "more":true})).boxed())
                } else {
                    notes::subscribe(&identifier, &request, &updates).await
                };
                if let Some(stream) = stream {
                    streams.insert(identifier.clone(), stream);
                    json!({"type":"confirm_subscription", "identifier":identifier})
                } else {
                    json!({"type":"reject_subscription", "identifier":identifier})
                }
            }
        };
        socket.send(Message::text(reply.to_string())).await?;
    }
    Ok(())
}

#[test]
fn cable_accepts_subscriptions_only() {
    fn channel(query: &str) -> String {
        json!({
            "channel":"GraphqlChannel",
            "operationName":"mergeRequestReviewersUpdated",
            "nonce":"test",
            "variables":{"issuableId":"gid://gitlab/MergeRequest/42"},
            "query":query,
        })
        .to_string()
    }
    let watch = "subscription mergeRequestReviewersUpdated($issuableId: IssuableID!) {
        mergeRequestReviewersUpdated(issuableId: $issuableId) { id }
    }";
    assert!(subscription(&channel(watch)).is_some());
    assert!(
        subscription(&channel(
            "query mergeRequestReviewersUpdated { currentUser { id } }"
        ))
        .is_none()
    );
    assert!(subscription(&channel(&format!("{watch} mutation Other {{ update }}"))).is_none());
}
