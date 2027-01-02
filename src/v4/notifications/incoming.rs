//! GitLab MailRoom's signed webhook. Only existing conversations can be replied to.
use super::groups;
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::valid_email,
    v4::{
        self, discussions,
        issue_discussions::{self, NoteDestination, WriteNote},
        issues, notes,
    },
};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, StatusCode},
};
use base64::{
    Engine,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use chrono::Utc;
use hmac::{Hmac, KeyInit, Mac};
use serde_json::{Value, json};
use sha2_hmac::{Digest, Sha256};
use std::collections::BTreeMap;

pub(super) fn address(key: &str) -> Option<String> {
    std::env::var_os("FORGE_MAILROOM_SECRET_FILE")?;
    let pattern = std::env::var("FORGE_INCOMING_EMAIL").ok()?;
    let (left, right) = pattern.split_once("%{key}")?;
    let email = format!("{left}{key}{right}");
    (right.contains('@') && !right.contains("%{key}") && valid_email(&email)).then_some(email)
}

fn verify(jwt: &str, secret: &[u8], now: i64) -> Option<()> {
    if secret.len() != 32 {
        return None;
    }
    let (data, signature) = jwt.rsplit_once('.')?;
    let mut mac = Hmac::<Sha256>::new_from_slice(secret).ok()?;
    mac.update(data.as_bytes());
    mac.verify_slice(&URL_SAFE_NO_PAD.decode(signature).ok()?)
        .ok()?;
    let (header, body) = data.split_once('.')?;
    let decode =
        |field: &str| serde_json::from_slice::<Value>(&URL_SAFE_NO_PAD.decode(field).ok()?).ok();
    let header = decode(header)?;
    let claims = decode(body)?;
    let issued = claims["iat"].as_i64()?;
    (header["alg"] == "HS256"
        && header.get("kid").is_none()
        && claims["iss"] == "gitlab-mailroom"
        && (now - 300..=now).contains(&issued)
        && claims
            .get("exp")
            .is_none_or(|v| v.as_i64().is_some_and(|exp| exp > now))
        && claims
            .get("nbf")
            .is_none_or(|v| v.as_i64().is_some_and(|nbf| nbf <= now)))
    .then_some(())
}

type Headers = BTreeMap<String, String>;
fn parts(raw: &str) -> Option<(Headers, &str)> {
    let (fields, body) = raw.split_once("\n\n")?;
    if fields.len() > 32768 {
        return None;
    }
    let mut headers = Headers::new();
    let mut previous = String::new();
    for line in fields.lines() {
        if line.starts_with([' ', '\t']) {
            let last = headers.get_mut(&previous)?;
            last.push(' ');
            last.push_str(line.trim());
            continue;
        }
        let (key, value) = line.split_once(':')?;
        previous = key.to_ascii_lowercase();
        if matches!(
            previous.as_str(),
            "from"
                | "to"
                | "message-id"
                | "content-type"
                | "content-transfer-encoding"
                | "auto-submitted"
        ) && headers.contains_key(&previous)
        {
            return None;
        }
        headers.insert(previous.clone(), value.trim().to_owned());
    }
    Some((headers, body))
}

fn mailbox(value: &str) -> Option<&str> {
    if value.contains(',') {
        return None;
    }
    let value = if let Some((display, addr)) = value.split_once('<') {
        if display.contains(['@', '>']) {
            return None;
        }
        addr.strip_suffix('>')?
    } else {
        value
    };
    valid_email(value).then_some(value)
}

fn plain(headers: &Headers, body: &str, depth: usize) -> Option<String> {
    if depth > 3
        || headers
            .get("content-disposition")
            .is_some_and(|v| v.to_ascii_lowercase().starts_with("attachment"))
    {
        return None;
    }
    let content = headers
        .get("content-type")
        .map_or("text/plain", String::as_str);
    let mut params = content.split(';');
    let kind = params.next()?.trim().to_ascii_lowercase();
    if matches!(kind.as_str(), "multipart/alternative" | "multipart/mixed") {
        let boundary = params
            .filter_map(|v| v.trim().split_once('='))
            .find(|(k, _)| k.eq_ignore_ascii_case("boundary"))?
            .1
            .trim()
            .trim_matches('"');
        if boundary.is_empty() || boundary.len() > 70 {
            return None;
        }
        let delimiter = format!("\n--{boundary}");
        let wrapped = format!("\n{body}");
        for entry in wrapped.split(&delimiter).skip(1) {
            if entry.starts_with("--") {
                break;
            }
            if let Some((fields, text)) = entry.strip_prefix('\n').and_then(parts)
                && let Some(message) = plain(&fields, text, depth + 1)
            {
                return Some(message);
            }
        }
        return None;
    }
    if kind != "text/plain" {
        return None;
    }
    let encoding = headers
        .get("content-transfer-encoding")
        .map(|v| v.to_ascii_lowercase());
    match encoding.as_deref() {
        Some("base64") => String::from_utf8(
            STANDARD
                .decode(body.split_ascii_whitespace().collect::<String>())
                .ok()?,
        )
        .ok(),
        Some("quoted-printable") => {
            let mut out = Vec::new();
            let raw = body.replace("=\n", "");
            let mut bytes = raw.bytes();
            while let Some(b) = bytes.next() {
                out.push(if b == b'=' {
                    let high = char::from(bytes.next()?).to_digit(16)?;
                    let low = char::from(bytes.next()?).to_digit(16)?;
                    (high * 16 + low) as u8
                } else {
                    b
                });
            }
            String::from_utf8(out).ok()
        }
        None | Some("7bit" | "8bit") => Some(body.to_owned()),
        _ => None,
    }
}

#[derive(sqlx::FromRow)]
struct Conversation {
    project_number: i64,
    username: String,
    issue_iid: Option<i64>,
    review_iid: Option<i64>,
    internal: bool,
    discussion: Option<String>,
}

pub(super) async fn receive(
    State(app): State<App>,
    headers: HeaderMap,
    raw: String,
) -> WebResult<Json<Value>> {
    let denied = || WebError(StatusCode::UNAUTHORIZED, "Invalid MailRoom credentials");
    let jwt = headers
        .get("Gitlab-Mailroom-Api-Request")
        .and_then(|v| v.to_str().ok())
        .ok_or_else(denied)?;
    let file = std::env::var_os("FORGE_MAILROOM_SECRET_FILE").ok_or_else(denied)?;
    let key = tokio::fs::read_to_string(file)
        .await
        .map_err(|_| denied())?;
    let secret = STANDARD.decode(key.trim_end()).map_err(|_| denied())?;
    verify(jwt, &secret, Utc::now().timestamp()).ok_or_else(denied)?;
    let invalid = || v4::bad_request("Invalid incoming message");
    let normalized = raw.replace("\r\n", "\n");
    let (fields, raw) = parts(&normalized).ok_or_else(invalid)?;
    let sender = fields
        .get("from")
        .and_then(|v| mailbox(v))
        .ok_or_else(invalid)?;
    let to = fields
        .get("to")
        .and_then(|v| mailbox(v))
        .ok_or_else(invalid)?;
    let pattern = address("%{key}").ok_or_else(denied)?;
    let (left, right) = pattern.split_once("%{key}").ok_or_else(denied)?;
    let token = to
        .strip_prefix(left)
        .and_then(|s| s.strip_suffix(right))
        .filter(|s| s.len() == 32)
        .ok_or_else(missing)?;
    let message = fields
        .get("message-id")
        .filter(|s| !s.is_empty() && s.len() <= 998)
        .ok_or_else(invalid)?;
    let success = || Json(json!({"success":true}));
    if fields
        .get("auto-submitted")
        .is_some_and(|v| !v.eq_ignore_ascii_case("no"))
        || fields.contains_key("x-autoreply")
        || fields.contains_key("x-autorespond")
    {
        return Ok(success());
    }
    let body = plain(&fields, raw, 0).ok_or_else(invalid)?;
    let body = body.split("\n-- \n").next().unwrap_or_default().trim();
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let context:Conversation=sqlx::query_as(
        "SELECT p.api_id AS project_number,d.username,d.issue_iid,d.review_iid,
           coalesce(n.internal,false) AS internal,coalesce(n.discussion_id,c.thread_id) AS discussion
         FROM notification_deliveries d JOIN forge_projects p ON p.id=d.project_id JOIN accounts a ON a.username=d.username
         LEFT JOIN issue_discussion_notes n ON n.id=d.issue_note_id
         LEFT JOIN review_comments c ON c.id=d.review_note_id
         WHERE d.reply_digest=$1 AND NOT a.blocked AND d.sent_at>now()-interval '2 years'
           AND (a.login_locked_until IS NULL OR a.login_locked_until<=statement_timestamp())
           AND ((lower(a.primary_email)=lower($2) AND a.primary_email_verified_at IS NOT NULL)
             OR EXISTS(SELECT FROM account_secondary_emails s WHERE s.username=d.username
                       AND lower(s.email)=lower($2) AND s.confirmed_at IS NOT NULL))
           AND forge_thread_visible(d.username,d.project_id,d.issue_iid,d.review_iid,d.issue_note_id)
         FOR SHARE OF a,p")
        .bind(Sha256::digest(token).to_vec()).bind(sender)
        .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    let project = v4::find_from_connection(
        &mut *tx,
        &context.username,
        &context.project_number.to_string(),
        v4::PROJECT_MEMBERSHIP,
    )
    .await?;
    v4::lifecycle::writable(&mut tx, project.id).await?;
    let ctx = issues::Context::with_project(context.username, project)?;
    let fresh = sqlx::query(
        "INSERT INTO incoming_note_messages(username,message_digest)
        VALUES($1,$2) ON CONFLICT DO NOTHING",
    )
    .bind(&ctx.actor)
    .bind(Sha256::digest(message).to_vec())
    .execute(&mut *tx)
    .await
    .map_err(internal)?
    .rows_affected();
    if fresh == 0 {
        return Ok(success());
    }
    if let Some(iid) = context.issue_iid {
        sqlx::query("SELECT FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE")
            .bind(ctx.project.id)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
        let show_internal = notes::ISSUE.visibility(&mut tx, &ctx, iid).await?;
        let input = WriteNote {
            body,
            destination: context
                .discussion
                .as_deref()
                .map_or(NoteDestination::Individual, NoteDestination::Reply),
            internal: context.internal,
        };
        issue_discussions::insert_locked(&app, &mut tx, &ctx, iid, input, show_internal).await?;
    } else {
        let iid = context.review_iid.ok_or_else(missing)?;
        notes::REVIEW.validate(body)?;
        let review = discussions::parent(&mut tx, &ctx, iid).await?;
        discussions::publish_review_note(
            &app,
            &mut tx,
            &ctx,
            &review,
            iid,
            discussions::ReviewNote {
                body,
                position: None,
                discussion_id: context.discussion.as_deref(),
                new_thread: false,
                resolve: None,
            },
        )
        .await?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(success())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn plain_text_alternative_is_decoded() {
        let (headers,body)=parts("Content-Type: multipart/alternative;\n boundary=\"abcd\"\n\n--abcd\nContent-Type: text/plain\nContent-Transfer-Encoding: quoted-printable\n\nreply=20here=\n!\n--abcd\nContent-Type: text/html\n\n<p>reply</p>\n--abcd--").unwrap();
        assert_eq!(plain(&headers, body, 0).as_deref(), Some("reply here!"));
        assert!(parts("From: a@example.invalid\nFrom: b@example.invalid\n\nbad").is_none());
        assert!(mailbox("a@example.invalid <b@example.invalid>").is_none());
    }
}
