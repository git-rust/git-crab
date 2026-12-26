use crate::{App, v4::webhooks::REQUEST_BODY_LIMIT};
use anyhow::{Result, ensure};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use std::time::Duration;
use url::form_urlencoded;
use uuid::Uuid;

mod bots;
mod campfire;
mod jira_events;
pub(super) mod mail;
mod message;
pub(super) use bots::validate_chat;
pub(super) use campfire::validate as validate_campfire;

fn handles(event: &str) -> bool {
    matches!(
        event,
        "push"
            | "tag_push"
            | "issue"
            | "confidential_issue"
            | "merge_request"
            | "note"
            | "confidential_note"
    )
}

pub(super) const SUPPORTED: &[&str] = &[
    "slack",
    "mattermost",
    "discord",
    "microsoft-teams",
    "pumble",
    "hangouts-chat",
    "webex-teams",
    "unify-circuit",
    "matrix",
    "telegram",
    "pushover",
    "campfire",
];

pub(crate) async fn subscribed(
    db: &mut PgConnection,
    project: Uuid,
    event: &str,
) -> sqlx::Result<bool> {
    if !handles(event) {
        return Ok(false);
    }
    sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_event_integrations($1,$2))")
        .bind(project)
        .bind(event)
        .fetch_one(db)
        .await
}

pub(crate) async fn enqueue(
    db: &mut PgConnection,
    project: Uuid,
    event: &str,
    data: &Value,
) -> sqlx::Result<()> {
    if !handles(event) {
        return Ok(());
    }
    let snapshot = match event {
        "push" | "tag_push" => Some(push_snapshot(event, data)),
        _ => message::discussion::snapshot(event, data),
    };
    sqlx::query("SELECT enqueue_integration_event($1,$2,$3,$4)")
        .bind(project)
        .bind(event)
        .bind(snapshot)
        .bind(data)
        .execute(db)
        .await?;
    Ok(())
}

fn push_snapshot(event: &str, data: &Value) -> Value {
    // Keep the chat snapshot small. File lists, commit bodies, email addresses
    // and repository credentials are never needed by a chat receiver.
    let commits: Vec<_> = data["commits"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|c| json!({"id": c["id"], "title": c["title"], "author": c["author"]["name"]}))
        .collect();
    let reference = data["ref"].as_str().unwrap_or_default();
    let branch = reference.splitn(3, '/').nth(2).unwrap_or(reference);
    let p = &data["project"];
    json!({
        "ref": branch, "tag": event=="tag_push", "protected": data["ref_protected"],
        "default_branch": p["default_branch"], "name": p["name"],
        "namespace": p["namespace"], "path": p["path_with_namespace"],
        "username": data["user_username"], "user": data["user_name"], "user_id": data["user_id"],
        "before": data["before"], "after": data["after"], "commits": commits,
        "total_commits_count":data["total_commits_count"],
    })
}

#[derive(FromRow)]
struct Delivery {
    id: i64,
    integration_id: i64,
    project_id: Uuid,
    event_type: String,
    event_id: Uuid,
    payload: Value,
    created_at: DateTime<Utc>,
    attempts: i16,
    channel_index: i32,
    jira_progress: Option<Value>,
    manual_retry: bool,
}

enum Progress {
    Done,
    NextChannel,
    Retry,
}

impl Delivery {
    async fn deliver(&self, app: &App, db: &mut PgConnection) -> Result<Progress> {
        // A group setting may have been overridden or the project transferred
        // after the event. Never retarget old messages to a new destination.
        let Some(config) = super::active(
            db,
            &app.ci_key,
            self.project_id,
            &self.event_type,
            self.integration_id,
        )
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?
        else {
            return Ok(Progress::Done);
        };
        if config.slug == "jira" {
            return jira_events::send(app, db, &config, self).await;
        }
        if config.slug == "irker" {
            if self.event_type == "push" {
                super::irker::send(app, self.project_id, &config.properties, &self.payload).await?;
            }
            return Ok(Progress::Done);
        }
        if mail::SUPPORTED.contains(&config.slug.as_str()) {
            return mail::deliver(app, db, self, &config.properties).await;
        }
        if super::tracker::is_tracker(&config.slug) {
            // CE only checks reachability. No hook body or headers, even on a
            // private project. Any HTTP response completes the probe.
            let field = if config.slug == "linear" {
                "workspace_url"
            } else {
                "project_url"
            };
            let mut url = url::Url::parse(config.properties[field].as_str().unwrap_or_default())?;
            url.set_fragment(None);
            app.webhook_remote.head_webhook(url).await?;
            return Ok(Progress::Done);
        }
        let key = format!("{}-{}", self.event_id, self.channel_index);
        if config.slug == "campfire" {
            if self.event_type != "push" {
                return Ok(Progress::Done);
            }
            let status = campfire::send(app, db, self, &config.properties, &key).await?;
            return Ok(status.map_or(Progress::Done, |code| self.progress(Some(code), false)));
        }
        if super::tasks::SUPPORTED.contains(&config.slug.as_str()) && self.event_type == "push" {
            let Some((status, more)) = super::tasks::send(
                app,
                &config.slug,
                &config.properties,
                &self.payload,
                self.channel_index,
                &key,
            )
            .await?
            else {
                return Ok(Progress::Done);
            };
            return Ok(self.progress(status, more));
        }
        if super::service::SUPPORTED.contains(&config.slug.as_str()) {
            if self.manual_retry
                && matches!(
                    self.event_type.as_str(),
                    "issue" | "confidential_issue" | "note" | "merge_request"
                )
                && !jira_events::current_source(db, self).await?
            {
                return Ok(Progress::Done);
            }
            let started = std::time::Instant::now();
            let result = super::service::send(
                app,
                &config.slug,
                &config.properties,
                &self.event_type,
                &self.payload,
                &key,
            )
            .await;
            if super::history::supported(&config.slug) && !matches!(result, Ok(None)) {
                super::history::record(
                    db,
                    self.id,
                    result.as_ref().ok().copied().flatten(),
                    started.elapsed().as_secs_f64(),
                )
                .await?;
            }
            let status = result?;
            return Ok(status.map_or(Progress::Done, |code| self.progress(Some(code), false)));
        }
        let Some(mut request) = message::render(self, &config, &app.origin)? else {
            return Ok(Progress::Done);
        };
        // CE's Slack::Messenger client posts its JSON in a form field.
        let (content_type, body) = if matches!(config.slug.as_str(), "slack" | "mattermost") {
            let payload = form_urlencoded::Serializer::new(String::new())
                .append_pair("payload", &request.body.to_string())
                .finish();
            ("application/x-www-form-urlencoded", payload.into_bytes())
        } else if config.slug == "pushover" {
            (
                "application/x-www-form-urlencoded",
                bots::encode_form(&request.body),
            )
        } else {
            ("application/json", serde_json::to_vec(&request.body)?)
        };
        ensure!(
            body.len() <= REQUEST_BODY_LIMIT,
            "integration request too large"
        );
        let mut headers = vec![
            ("Content-Type", content_type.to_owned()),
            ("Idempotency-Key", key),
        ];
        let http = &app.webhook_remote;
        let response = if config.slug == "matrix" {
            let token = config.properties["token"].as_str().unwrap_or_default();
            headers.push(("Authorization", format!("Bearer {token}")));
            http.put_webhook(request.url, &headers, &body).await
        } else {
            let response = http
                .post_webhook(request.url.clone(), &headers, &body, true)
                .await;
            if config.slug == "telegram" && response.as_ref().is_ok_and(|r| r.status == 400) {
                // Telegram may reject valid HTML. CE retries once as plain text.
                bots::plaintext(&mut request.body);
                let fallback = serde_json::to_vec(&request.body)?;
                ensure!(
                    fallback.len() <= REQUEST_BODY_LIMIT,
                    "integration request too large"
                );
                http.post_webhook(request.url, &headers, &fallback, true)
                    .await
            } else {
                response
            }
        };
        Ok(self.progress(response.ok().map(|r| r.status), request.more))
    }

    fn progress(&self, status: Option<u16>, more: bool) -> Progress {
        if self.attempts < 2 && matches!(status, None | Some(408 | 429 | 500..=599)) {
            Progress::Retry
        } else if more {
            Progress::NextChannel
        } else {
            Progress::Done
        }
    }
}

async fn next(app: &App) -> Result<bool> {
    let mut tx = app.db.begin().await?;
    // Own the delivery exclusively. Share the configuration with producers
    // so a slow receiver cannot stall a job that enqueues the next event.
    // A settings change still has to wait for this attempt to finish.
    let delivery: Option<Delivery> = sqlx::query_as(
        "SELECT d.* FROM integration_deliveries d JOIN integrations i ON i.id=d.integration_id
         WHERE d.available_at<=clock_timestamp()
            AND NOT EXISTS (SELECT FROM delivery_effects e WHERE e.destination='integration_mail'
                AND e.queue_id=d.id AND e.part=d.channel_index AND e.state<>'retry')
            AND NOT EXISTS (SELECT FROM integration_deliveries prev
                            WHERE prev.integration_id=d.integration_id AND prev.id<d.id)
         ORDER BY d.available_at,d.id LIMIT 1
         FOR UPDATE OF d SKIP LOCKED FOR SHARE OF i SKIP LOCKED",
    )
    .fetch_optional(&mut *tx)
    .await?;
    let Some(delivery) = delivery else {
        return Ok(false);
    };
    // As with project hooks the receiver may have accepted an attempt when
    // the connection was lost. Reuse its key and don't repeat earlier channels.
    let progress = match delivery.deliver(app, &mut tx).await {
        Ok(progress) => progress,
        Err(_) if delivery.attempts < 2 => Progress::Retry,
        Err(_) => Progress::Done,
    };
    let sql = match progress {
        Progress::Done => "DELETE FROM integration_deliveries WHERE id=$1",
        Progress::Retry => "UPDATE integration_deliveries SET attempts=attempts+1,
                            available_at=clock_timestamp()+make_interval(secs=>2*(attempts+1)) WHERE id=$1",
        Progress::NextChannel => "UPDATE integration_deliveries SET attempts=0,
                               channel_index=channel_index+1,jira_progress=NULL,available_at=clock_timestamp() WHERE id=$1",
    };
    sqlx::query(sql).bind(delivery.id).execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(true)
}

pub(crate) async fn worker(app: &App) {
    loop {
        match app.probe.workers.integration.observe(next(app).await) {
            Ok(true) => continue,
            Ok(false) => {}
            Err(_) => eprintln!("integration queue could not be processed"),
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}
