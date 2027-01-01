use super::{Target, groups};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    sessions::{
        authenticate_browser, page_locale,
        recovery::{MailResult, mail_attempt},
        valid_email,
    },
    v4::web_repository::stock_shell,
    web::{auxiliary_page, escape},
};
use axum::{
    extract::{Path, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
};
use sha2::{Digest, Sha256};
use std::time::Duration;
use uuid::Uuid;

pub(crate) async fn worker(app: App) {
    loop {
        match app.probe.workers.mail.observe(next(&app).await) {
            Ok(true) => continue,
            Ok(false) => {}
            Err(_) => eprintln!("Could not process thread mail queue"),
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
}

#[derive(sqlx::FromRow)]
struct Letter {
    id: i64,
    project_name: String,
    project_path: String,
    issue_iid: Option<i64>,
    review_iid: Option<i64>,
    title: String,
    body: String,
    note: Option<i64>,
    address: String,
    author: String,
    reason: String,
}

impl Letter {
    fn render(&self, app: &App, reply: &str, unsubscribe: &str) -> String {
        let host = app.origin.host_str().unwrap_or("localhost");
        let (kind, reference) = match self.issue_iid {
            Some(iid) => ("issues", format!("#{iid}")),
            None => ("merge_requests", format!("!{}", self.review_iid.unwrap())),
        };
        let iid = self.issue_iid.or(self.review_iid).unwrap();
        let anchor = self
            .note
            .map_or_else(String::new, |id| format!("#note_{id}"));
        let url = format!("{}{}/-/{kind}/{iid}{anchor}", app.origin, self.project_path);
        let unsub = format!(
            "{}-/sent_notifications/{unsubscribe}/unsubscribe",
            app.origin
        );
        let reply = super::incoming::address(reply)
            .map_or_else(String::new, |email| format!("Reply-To: {email}\n"));
        let subject = format!("{} | {} ({reference})", self.project_name, self.title)
            .chars()
            .filter(|c| !c.is_control())
            .take(200)
            .collect::<String>();
        format!(
            "From: GitCrab <noreply@{host}>\nTo: {}\n{reply}Subject: {subject}\n\
            Message-ID: <forge-notification-{}@{host}>\nAuto-Submitted: auto-generated\n\
            X-GitLab-NotificationReason: {}\nList-Unsubscribe: <{unsub}>\n\
            List-Unsubscribe-Post: List-Unsubscribe=One-Click\nMIME-Version: 1.0\n\
            Content-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n\
            @{}\n\n{}\n\n-- \nView it on GitCrab: {url}\nUnsubscribe: {unsub}\n",
            self.address, self.id, self.reason, self.author, self.body
        )
    }
}

async fn next(app: &App) -> WebResult<bool> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    // Acquire the ancestry lock before any row that might be cascaded by a purge.
    groups::lock_shared(&mut tx).await?;
    let Some((id,attempts)) = sqlx::query_as::<_, (i64,i32)>(
        "SELECT id,attempts FROM notification_deliveries d WHERE next_attempt<=now()
         AND NOT EXISTS(SELECT FROM delivery_effects e WHERE e.destination='mail' AND e.queue_id=d.id
             AND e.state<>'retry') ORDER BY next_attempt,id
         LIMIT 1 FOR UPDATE SKIP LOCKED",
    )
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    else {
        return Ok(false);
    };
    let message:Option<Letter>=sqlx::query_as(
        "SELECT d.id,p.owner||'/'||p.name AS project_path,coalesce(p.display_name,p.name) AS project_name,
           t.title,d.author,d.issue_iid,d.review_iid,coalesce(d.issue_note_id,d.review_note_id) AS note,
           CASE WHEN d.event IN ('close_issue','close_merge_request') THEN 'Closed'
                WHEN d.event IN ('reopen_issue','reopen_merge_request') THEN 'Reopened'
                ELSE coalesce(n.body,c.body,t.description) END AS body,addr.address,
           CASE WHEN d.username=d.author THEN 'own_activity' WHEN d.mentioned THEN 'mentioned' ELSE 'subscribed' END AS reason
         FROM notification_deliveries d JOIN forge_projects p ON p.id=d.project_id
         JOIN accounts a ON a.username=d.username AND NOT a.blocked
         JOIN personal_targets t ON t.project_id=d.project_id AND
             ((t.kind='Issue' AND t.iid=d.issue_iid) OR (t.kind='MergeRequest' AND t.iid=d.review_iid))
         LEFT JOIN issue_notes n ON n.id=d.issue_note_id LEFT JOIN review_comments c ON c.id=d.review_note_id
         CROSS JOIN LATERAL forge_mail_address(d.username,d.project_id,d.issue_iid,d.review_iid,d.author,d.event,d.mentioned) addr(address)
         WHERE d.id=$1 AND addr.address IS NOT NULL AND p.deletion_marked_at IS NULL
           AND forge_thread_visible(d.username,d.project_id,d.issue_iid,d.review_iid,d.issue_note_id)
         FOR SHARE OF a,p")
        .bind(id).fetch_optional(&mut *tx).await.map_err(internal)?;
    let reply = Uuid::new_v4().simple().to_string();
    let unsubscribe = Uuid::new_v4().simple().to_string();
    let mut sent = false;
    let mut retry = false;
    if let Some(message) = message.filter(|m| valid_email(&m.address)) {
        let body = message.render(app, &reply, &unsubscribe);
        let source_id = id.to_string();
        let attempt = crate::cutover::dispatch::Attempt {
            destination: "mail",
            queue_id: id,
            part: 0,
            source_id: &source_id,
            object_id: message.issue_iid.or(message.review_iid),
            object_kind: if message.issue_iid.is_some() {
                "issue"
            } else {
                "merge_request"
            },
        };
        attempt
            .claim(&app.db, body.as_bytes(), Some((&reply, &unsubscribe)))
            .await
            .map_err(internal)?;
        let outcome = mail_attempt(&body).await;
        sent = matches!(outcome, MailResult::Accepted);
        retry = matches!(outcome, MailResult::Rejected);
        let (state, receipt) = match outcome {
            MailResult::Accepted => ("delivered", Some("sendmail".to_owned())),
            MailResult::Rejected if attempts < 7 => ("retry", None),
            MailResult::Rejected => ("failed", Some("rejected".to_owned())),
            MailResult::Uncertain => ("uncertain", None),
        };
        attempt
            .record(&mut tx, state, receipt)
            .await
            .map_err(internal)?;
    }
    // A successful SMTP handoff cannot be rolled back. Message-ID stays the same
    // across a crash between sendmail's exit and commit.
    sqlx::query(
        "UPDATE notification_deliveries SET attempts=attempts+1,
           sent_at=CASE WHEN $2 THEN clock_timestamp() END,
           reply_digest=CASE WHEN $2 THEN $3::bytea END,unsubscribe_digest=CASE WHEN $2 THEN $4::bytea END,
           next_attempt=CASE WHEN $5 AND attempts<7 THEN clock_timestamp()+interval '2 seconds'*power(3,attempts) END
         WHERE id=$1")
        .bind(id).bind(sent).bind(Sha256::digest(reply).to_vec()).bind(Sha256::digest(unsubscribe).to_vec())
        .bind(retry).execute(&mut *tx).await.map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(true)
}

#[derive(sqlx::FromRow)]
struct Thread {
    project_id: Uuid,
    issue_iid: Option<i64>,
    review_iid: Option<i64>,
    issue_note_id: Option<i64>,
    username: String,
}

async fn lookup(db: &mut sqlx::PgConnection, token: String) -> WebResult<Thread> {
    sqlx::query_as(
        "SELECT project_id,issue_iid,review_iid,issue_note_id,username FROM notification_deliveries
        WHERE unsubscribe_digest=$1 AND sent_at>now()-interval '2 years'",
    )
    .bind(Sha256::digest(token).to_vec())
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

fn private_page(mut page: Response) -> Response {
    let headers = page.headers_mut();
    headers.insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("no-referrer"),
    );
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    page
}

// CE app/views/sent_notifications/unsubscribe.html.haml. The link authorizes
// unsubscribing the recipient, never access to their project or thread.
pub(super) async fn confirm(
    State(app): State<App>,
    Path(token): Path<String>,
    headers: HeaderMap,
) -> WebResult<Response> {
    let viewer = match authenticate_browser(&app.db, &headers).await {
        Ok((actor, _)) => Some(actor),
        Err(WebError(StatusCode::UNAUTHORIZED, _)) => None,
        Err(error) => return Err(error),
    };
    let mut conn = app.db.acquire().await.map_err(internal)?;
    let thread = lookup(&mut conn, token).await?;
    let ru = page_locale(&headers) == "ru";
    let (iid, route, prefix, kind) = match (thread.issue_iid, thread.review_iid) {
        (Some(iid), None) => (iid, "issues", "#", if ru { "задачи" } else { "issue" }),
        (None, Some(iid)) => (
            iid,
            "merge_requests",
            "!",
            if ru {
                "запроса на слияние"
            } else {
                "merge request"
            },
        ),
        _ => return Err(missing()),
    };
    let visible: Option<(String, String)> = if let Some(viewer) = &viewer {
        sqlx::query_as(
            "SELECT p.owner||'/'||p.name, t.title
             FROM forge_projects p JOIN personal_targets t ON t.project_id=p.id
             WHERE p.id=$2 AND ((t.kind='Issue' AND t.iid=$3) OR (t.kind='MergeRequest' AND t.iid=$4))
               AND forge_thread_visible($1,p.id,$3,$4,$5)",
        )
        .bind(viewer)
        .bind(thread.project_id)
        .bind(thread.issue_iid)
        .bind(thread.review_iid)
        .bind(thread.issue_note_id)
        .fetch_optional(&mut *conn)
        .await
        .map_err(internal)?
    } else {
        None
    };
    let reference = format!("{prefix}{iid}");
    let (url, noteable) = if let Some((project, title)) = visible {
        let path = format!("{project}/-/{route}/{iid}");
        let url = stock_shell::with_path(&app.origin, path.split('/'))?;
        (
            escape(url.path()),
            format!("{} ({reference})", escape(&title)),
        )
    } else {
        ("/".to_owned(), reference)
    };
    let (heading, prompt, unsubscribe, cancel) = if ru {
        (
            format!("Отписаться от {kind}"),
            format!("Вы уверены, что хотите отписаться от {kind}:"),
            "Отписаться",
            "Отмена",
        )
    } else {
        (
            format!("Unsubscribe from {kind}"),
            format!("Are you sure you want to unsubscribe from the {kind}:"),
            "Unsubscribe",
            "Cancel",
        )
    };
    let body = format!(
        include_str!("../../../web/notifications/unsubscribe.html"),
        heading = heading,
        prompt = prompt,
        url = url,
        noteable = noteable,
        unsubscribe = unsubscribe,
        cancel = cancel
    );
    Ok(private_page(auxiliary_page(
        &headers,
        unsubscribe,
        &body,
        viewer.is_none(),
        r#"<meta name="referrer" content="no-referrer">"#,
    )))
}

pub(super) async fn unsubscribe(
    State(app): State<App>,
    Path(token): Path<String>,
) -> WebResult<Response> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    let thread = lookup(&mut tx, token).await?;
    Target {
        project: thread.project_id,
        issue: thread.issue_iid,
        review: thread.review_iid,
    }
    .set(&mut tx, &thread.username, false)
    .await?;
    tx.commit().await.map_err(internal)?;
    Ok(private_page(Redirect::to("/users/sign_in").into_response()))
}
