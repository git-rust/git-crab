use super::{input::Input, viewer};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::{Deserialize, Deserializer};
use serde_json::{Value, json};
use std::{collections::HashMap, sync::LazyLock};

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route("/user/status", get(own_status).put(set).patch(set))
        .route("/users/{id}/status", get(public_status))
}

pub(crate) const EMOJIS: &str = include_str!("../../web/dashboard/emojis.json");

#[derive(Deserialize)]
struct Emoji {
    n: String,
    e: String,
    d: String,
    u: String,
}

struct Catalog {
    symbols: Vec<Emoji>,
    names: HashMap<String, usize>,
    unicode: HashMap<char, Vec<usize>>,
}

impl Catalog {
    fn by_name(&self, name: &str) -> Option<&Emoji> {
        let name = name
            .strip_prefix(':')
            .and_then(|s| s.strip_suffix(':'))
            .unwrap_or(name);
        self.names.get(name).map(|&i| &self.symbols[i])
    }
}

static CATALOG: LazyLock<Catalog> = LazyLock::new(|| {
    let symbols: Vec<Emoji> = serde_json::from_str(EMOJIS).expect("pinned CE emoji index");
    let mut names = HashMap::new();
    let mut unicode: HashMap<char, Vec<usize>> = HashMap::new();
    for (i, e) in symbols.iter().enumerate() {
        names.insert(e.n.clone(), i);
        if let Some(first) = e.e.chars().next() {
            unicode.entry(first).or_default().push(i);
        }
    }
    for ids in unicode.values_mut() {
        ids.sort_by_key(|&i| std::cmp::Reverse(symbols[i].e.len()));
    }
    let aliases: HashMap<String, String> =
        serde_json::from_str(include_str!("dashboard/emoji-aliases.json"))
            .expect("pinned CE emoji aliases");
    for (alias, canonical) in aliases {
        if let Some(&i) = names.get(&canonical) {
            names.insert(alias, i);
        }
    }
    Catalog {
        symbols,
        names,
        unicode,
    }
});

fn escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('\n', "&#x000A;")
}

impl Emoji {
    fn html(&self) -> String {
        format!(
            r#"<gl-emoji title="{}" data-name="{}" data-unicode-version="{}">{}</gl-emoji>"#,
            escape(&self.d).replace('"', "&quot;"),
            escape(&self.n).replace('"', "&quot;"),
            self.u,
            self.e
        )
    }
}

fn shortcode(text: &str, index: usize) -> Option<(&'static Emoji, usize)> {
    let rest = text[index..].strip_prefix(':')?;
    if text[..index].ends_with(char::is_alphanumeric) {
        return None;
    }
    let (name, after) = rest.split_once(':')?;
    if after.starts_with(char::is_alphanumeric) {
        return None;
    }
    Some((CATALOG.by_name(name)?, name.len() + 2))
}

/// Match named emoji in Markdown prose, leaving literal Unicode untouched.
pub(super) fn shortcodes(text: &str) -> impl Iterator<Item = (std::ops::Range<usize>, String)> {
    let mut end = 0;
    text.match_indices(':').filter_map(move |(start, _)| {
        if start < end {
            return None;
        }
        let (emoji, bytes) = shortcode(text, start)?;
        end = start + bytes;
        Some((start..end, emoji.html()))
    })
}

pub(super) fn render_message(text: &str) -> String {
    let mut out = String::new();
    let mut index = 0;
    while index < text.len() {
        let tail = &text[index..];
        let first = tail.chars().next().expect("at a character boundary");
        let mut found = shortcode(text, index);
        if found.is_none()
            && let Some(indices) = CATALOG.unicode.get(&first)
        {
            found = indices
                .iter()
                .map(|&i| &CATALOG.symbols[i])
                .find(|e| tail.starts_with(&e.e))
                .map(|e| (e, e.e.len()));
        }
        if let Some((emoji, bytes)) = found {
            out.push_str(&emoji.html());
            index += bytes;
        } else {
            let end = index + first.len_utf8();
            out.push_str(&escape(&text[index..end]));
            index = end;
        }
    }
    out
}

#[derive(sqlx::FromRow)]
struct Status {
    emoji: String,
    message: Option<String>,
    availability: String,
    clear_status_at: Option<DateTime<Utc>>,
}

fn entity(row: Option<Status>) -> Value {
    match row {
        Some(r) => json!({"emoji":r.emoji,"message":r.message,"availability":r.availability,
            "message_html":render_message(r.message.as_deref().unwrap_or("")),"clear_status_at":r.clear_status_at.map(|dt|dt.to_rfc3339_opts(SecondsFormat::Millis,true))}),
        None => {
            json!({"emoji":null,"message":null,"availability":null,"message_html":"","clear_status_at":null})
        }
    }
}

async fn current(app: &App, user: &str) -> WebResult<Option<Status>> {
    sqlx::query_as("SELECT * FROM user_statuses WHERE username=$1 AND (clear_status_at IS NULL OR clear_status_at>now())")
        .bind(user).fetch_optional(&app.db).await.map_err(internal)
}

pub(crate) async fn read(app: &App, user: &str) -> WebResult<Value> {
    current(app, user).await.map(entity)
}

/// Bootstrap for CE's super_sidebar/components/user_menu.vue.
pub(crate) async fn sidebar(app: &App, user: &str) -> WebResult<Value> {
    let Some(status) = current(app, user).await? else {
        return Ok(json!({"can_update": true, "busy": false, "customized": false}));
    };
    Ok(json!({
        "can_update": true,
        "busy": status.availability == "busy",
        "customized": true,
        "emoji": status.emoji,
        "message": status.message,
        "availability": status.availability,
        "clear_after": status.clear_status_at,
    }))
}

async fn own_status(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    let user = identify_v4(&app.db, &headers).await?;
    read(&app, &user).await.map(Json)
}

async fn public_status(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    viewer(&app, &headers).await?;
    let user: String = sqlx::query_scalar(
        "SELECT username FROM accounts WHERE api_id=$1 OR lower(username)=lower($2)",
    )
    .bind(id.parse::<i64>().ok())
    .bind(id)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    read(&app, &user).await.map(Json)
}

// Absent and explicit null have different PATCH semantics.
fn present<'de, D: Deserializer<'de>>(d: D) -> Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(d).map(Some)
}
#[derive(Deserialize, Default)]
pub(crate) struct Changes {
    #[serde(default, deserialize_with = "present")]
    pub(crate) emoji: Option<Option<String>>,
    #[serde(default, deserialize_with = "present")]
    pub(crate) message: Option<Option<String>>,
    #[serde(default, deserialize_with = "present")]
    pub(crate) availability: Option<Option<String>>,
    #[serde(default, deserialize_with = "present")]
    pub(crate) clear_status_after: Option<Option<String>>,
}

pub(crate) enum StatusChange {
    Remove,
    Set {
        emoji: String,
        message: Option<String>,
        availability: &'static str,
        expiry: Option<i32>,
        preserve_message: bool,
        preserve_expiry: bool,
    },
}

async fn set(
    State(app): State<App>,
    headers: HeaderMap,
    method: Method,
    Input(changes): Input<Changes>,
) -> WebResult<Response> {
    let user = identify_v4(&app.db, &headers).await?;
    let change = match changes.validate(method == Method::PATCH) {
        Ok(Some(change)) => change,
        Ok(None) => return Ok(Json(Value::Null).into_response()),
        Err(error) => return Ok((StatusCode::BAD_REQUEST, Json(error)).into_response()),
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR UPDATE")
        .bind(&user)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let status = change.apply(&mut tx, &user).await?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(status).into_response())
}

impl Changes {
    pub(crate) fn validate(self, patch: bool) -> Result<Option<StatusChange>, Value> {
        let changes = self;
        if patch
            && changes.emoji.is_none()
            && changes.availability.is_none()
            && changes.message.is_none()
            && changes.clear_status_after.is_none()
        {
            return Ok(None);
        }
        let expiry = match changes
            .clear_status_after
            .as_ref()
            .and_then(|e| e.as_deref())
        {
            None => None,
            Some("30_minutes") => Some(1800),
            Some("3_hours") => Some(10800),
            Some("8_hours") => Some(28800),
            Some("1_day") => Some(86400),
            Some("3_days") => Some(259200),
            Some("7_days") => Some(604800),
            Some("30_days") => Some(2592000),
            _ => {
                return Err(json!({"error":"clear_status_after does not have a valid value"}));
            }
        };
        let clear_omitted = changes.clear_status_after.is_none();
        let message_omitted = changes.message.is_none();
        let emoji = changes.emoji.flatten().filter(|e| !e.trim().is_empty());
        let message = changes.message.flatten();
        let busy = changes.availability.flatten().as_deref() == Some("busy");
        let remove = emoji.is_none() && message.as_deref().unwrap_or("").trim().is_empty() && !busy;
        let mut errors = serde_json::Map::new();
        if emoji
            .as_deref()
            .is_some_and(|e| CATALOG.by_name(e).is_none())
        {
            errors.insert("emoji".into(), json!(["is not a valid emoji name"]));
        }
        if let Some(message) = message.as_deref() {
            if message.chars().count() > 100 {
                errors.insert(
                    "message".into(),
                    json!(["is too long (maximum is 100 characters)"]),
                );
            } else if message.contains('\0') {
                errors.insert("message".into(), json!(["contains an invalid character"]));
            }
        }
        if !errors.is_empty() {
            return Err(json!({"message":errors}));
        }

        if remove {
            return Ok(Some(StatusChange::Remove));
        }
        Ok(Some(StatusChange::Set {
            emoji: emoji.unwrap_or_else(|| "speech_balloon".into()),
            message,
            availability: if busy { "busy" } else { "not_set" },
            expiry,
            preserve_message: patch && message_omitted,
            preserve_expiry: patch && clear_omitted,
        }))
    }
}

impl StatusChange {
    // Both entry points hold an account row lock while changing the status.
    pub(crate) async fn apply(self, conn: &mut sqlx::PgConnection, user: &str) -> WebResult<Value> {
        let Self::Set {
            emoji,
            message,
            availability,
            expiry,
            preserve_message,
            preserve_expiry,
        } = self
        else {
            sqlx::query("DELETE FROM user_statuses WHERE username=$1")
                .bind(user)
                .execute(conn)
                .await
                .map_err(internal)?;
            return Ok(Value::Null);
        };
        let row:Status=sqlx::query_as("INSERT INTO user_statuses (username,emoji,message,availability,clear_status_at)
        VALUES ($1,$2,$3,$4,statement_timestamp()+$5::int*interval '1 second') ON CONFLICT (username) DO UPDATE
        SET emoji=excluded.emoji,availability=excluded.availability,
            message=CASE WHEN $6 AND (user_statuses.clear_status_at IS NULL OR user_statuses.clear_status_at>statement_timestamp())
                THEN user_statuses.message ELSE excluded.message END,
            clear_status_at=CASE WHEN $7 AND user_statuses.clear_status_at>statement_timestamp() THEN user_statuses.clear_status_at
                ELSE excluded.clear_status_at END RETURNING emoji,message,availability,clear_status_at")
        .bind(user).bind(emoji).bind(message).bind(availability).bind(expiry)
        .bind(preserve_message).bind(preserve_expiry)
        .fetch_one(conn).await.map_err(internal)?;
        Ok(entity(Some(row)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_handles_named_and_literal_emoji_with_the_same_markup() {
        let party = render_message("🎉");
        assert!(party.contains(r#"data-name="tada""#));
        assert_eq!(render_message(":party_popper:"), party);
        assert_eq!(
            render_message("a:tada:b <tag>\n:tada: & 🎉"),
            format!("a:tada:b &lt;tag&gt;&#x000A;{party} &amp; {party}")
        );
    }
}
