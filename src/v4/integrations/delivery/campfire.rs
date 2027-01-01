use super::Delivery;
use crate::{
    App,
    ci::remote::Fetch,
    v4::{input::WriteResult, webhooks::REQUEST_BODY_LIMIT},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sqlx::PgConnection;
use url::{Url, form_urlencoded};

fn field<'a>(props: &'a Value, name: &str) -> Option<&'a str> {
    props[name].as_str().filter(|v| !v.trim().is_empty())
}

fn valid_label(name: &str) -> bool {
    name.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
        && name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-')
        && !name.ends_with('-')
}

pub(in crate::v4::integrations) fn validate(props: &Value) -> WriteResult<()> {
    let mut errors = Vec::new();
    if field(props, "token").is_none() {
        errors.push(":token=>[\"can't be blank\"]".to_owned());
    }
    if let Some(room) = field(props, "room") {
        let digits = room.strip_prefix(['+', '-']).unwrap_or(room);
        let reason = if digits.is_empty() || !digits.bytes().all(|c| c.is_ascii_digit()) {
            if room.trim().parse::<f64>().is_ok_and(f64::is_finite) {
                Some("must be an integer")
            } else {
                Some("is not a number")
            }
        } else if room.starts_with('-') || digits.bytes().all(|c| c == b'0') {
            Some("must be greater than 0")
        } else {
            None
        };
        if let Some(reason) = reason {
            errors.push(format!(":room=>[\"{reason}\"]"));
        }
    }
    if let Some(domain) = field(props, "subdomain") {
        let mut reasons = Vec::new();
        if !valid_label(domain) {
            reasons.push("\"is invalid\"");
        }
        if domain.chars().count() > 63 {
            reasons.push("\"is too long (maximum is 63 characters)\"");
        }
        if !reasons.is_empty() {
            errors.push(format!(":subdomain=>[{}]", reasons.join(", ")));
        }
    }
    if errors.is_empty() {
        return Ok(());
    }
    let message = format!("Failed to update integration. {{{}}}", errors.join(", "));
    Err((
        axum::http::StatusCode::BAD_REQUEST,
        axum::Json(json!({"message":message})),
    )
        .into())
}

fn message(data: &Value, full_name: &str, project: &Url) -> Result<String> {
    let value = |k: &str| data[k].as_str().context("missing Campfire push data");
    let user = value("user")?;
    let branch = value("ref")?;
    let before = value("before")?;
    let after = value("after")?;
    let text = if before.bytes().all(|c| c == b'0') {
        format!("pushed new branch {branch} \n")
    } else if after.bytes().all(|c| c == b'0') {
        format!("removed branch {branch} \n")
    } else {
        let count = &data["total_commits_count"];
        format!("pushed {count} commits to {branch}. {project}/compare/{before}...{after}")
    };
    Ok(format!("[{full_name}] {user} {text}"))
}

pub(super) async fn send(
    app: &App,
    db: &mut PgConnection,
    delivery: &Delivery,
    props: &Value,
    key: &str,
) -> Result<Option<u16>> {
    // CE permits incomplete settings. Do not send credentials without both
    // a valid tenant and an explicit destination room.
    let (Some(label), Some(room), Some(token)) = (
        field(props, "subdomain"),
        field(props, "room"),
        field(props, "token"),
    ) else {
        return Ok(None);
    };
    ensure!(
        valid_label(label) && label.len() <= 63,
        "invalid Campfire tenant"
    );
    let base = Url::parse(&format!("https://{label}.campfirenow.com"))?;
    let full_name: String = sqlx::query_scalar(
        "SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality) || ' / ' || coalesce(p.display_name,p.name)
         FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
         CROSS JOIN unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
         JOIN namespaces ancestor ON ancestor.id=k.id
         WHERE p.id=$1 GROUP BY p.id"
    )
    .bind(delivery.project_id)
    .fetch_one(db)
    .await?;
    let data = &delivery.payload;
    let project = app
        .origin
        .join(data["path"].as_str().context("missing project path")?)?;
    let text = message(data, &full_name, &project)?;
    speak(&app.webhook_remote, &base, room, token, &text, key).await
}

async fn speak(
    http: &Fetch,
    base: &Url,
    room: &str,
    token: &str,
    text: &str,
    key: &str,
) -> Result<Option<u16>> {
    let auth = format!("Basic {}", STANDARD.encode(format!("{token}:X")));
    let response = http
        .get_webhook(
            base.join("/rooms.json")?,
            &[("Authorization", auth.clone())],
            true,
        )
        .await?;
    if response.status != 200 {
        return Ok(Some(response.status));
    }
    // CE validates a positive integer but matches it against the room *name*.
    // Only the returned numeric ID may be interpolated in the POST path.
    let data: Value = serde_json::from_str(&response.body)?;
    let Some(found) = data["rooms"]
        .as_array()
        .context("invalid room listing")?
        .iter()
        .find(|r| r["name"] == room)
    else {
        return Ok(None);
    };
    let id = found["id"]
        .as_u64()
        .or_else(|| found["id"].as_str()?.parse().ok())
        .filter(|&id| id > 0)
        .context("invalid room ID")?;
    let body = form_urlencoded::Serializer::new(String::new())
        .append_pair("message[type]", "TextMessage")
        .append_pair("message[body]", text)
        .finish()
        .replace('+', "%20");
    ensure!(
        body.len() <= REQUEST_BODY_LIMIT,
        "integration request too large"
    );
    let headers = [
        ("Authorization", auth),
        (
            "Content-Type",
            "application/x-www-form-urlencoded".to_owned(),
        ),
        ("Idempotency-Key", key.to_owned()),
    ];
    let response = http
        .post_webhook(
            base.join(&format!("/room/{id}/speak.json"))?,
            &headers,
            body.as_bytes(),
            true,
        )
        .await?;
    Ok(Some(response.status))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        Json, Router,
        http::{HeaderMap, StatusCode},
        routing::{get, post},
    };

    #[test]
    fn push_text_matches_ce_for_created_updated_and_removed_branches() {
        let mut data = json!({
            "ref": "topic/one", "user": "Ada", "before": "a".repeat(40),
            "after": "b".repeat(40), "total_commits_count": 2
        });
        let project = Url::parse("https://forge.invalid/local/chat").unwrap();
        let render = |data: &Value| message(data, "Local / Chat", &project).unwrap();
        assert_eq!(
            render(&data),
            format!(
                "[Local / Chat] Ada pushed 2 commits to topic/one. {project}/compare/{}...{}",
                "a".repeat(40),
                "b".repeat(40)
            )
        );
        data["before"] = json!("0".repeat(40));
        assert_eq!(
            render(&data),
            "[Local / Chat] Ada pushed new branch topic/one \n"
        );
        data["before"] = data["after"].clone();
        data["after"] = json!("0".repeat(40));
        assert_eq!(
            render(&data),
            "[Local / Chat] Ada removed branch topic/one \n"
        );
    }

    #[tokio::test]
    #[ignore = "requires curl"]
    async fn campfire_matches_name_before_posting_an_authenticated_form() {
        fn authorized(headers: &HeaderMap) -> bool {
            headers["authorization"] == format!("Basic {}", STANDARD.encode("synthetic:X"))
        }
        let receiver = Router::new()
            .route(
                "/rooms.json",
                get(|headers: HeaderMap| async move {
                    assert!(authorized(&headers));
                    Json(json!({"rooms":[
                        {"id":42, "name":"unrelated"},
                        {"id":123, "name":"42"},
                        {"id":"../x", "name":"45"}
                    ]}))
                }),
            )
            .route(
                "/room/123/speak.json",
                post(|headers: HeaderMap, body: String| async move {
                    assert!(authorized(&headers));
                    assert_eq!(headers["content-type"], "application/x-www-form-urlencoded");
                    assert_eq!(headers["idempotency-key"], "campfire-1");
                    assert_eq!(
                        body,
                        "message%5Btype%5D=TextMessage&message%5Bbody%5D=A%20%2B%20B%0A"
                    );
                    StatusCode::CREATED
                }),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = Url::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let http = Fetch::new(base.as_str(), None).unwrap();
        let server = tokio::spawn(async move { axum::serve(listener, receiver).await.unwrap() });
        let post = |room| speak(&http, &base, room, "synthetic", "A + B\n", "campfire-1");
        assert_eq!(post("42").await.unwrap(), Some(201));
        assert_eq!(post("123").await.unwrap(), None);
        assert!(post("45").await.is_err());
        server.abort();
    }
}
