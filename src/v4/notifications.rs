//! Thread subscriptions, mention reminders, and notification delivery.
use super::{groups, issues, merge_requests, metadata::Kind};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing},
};
use axum::{
    Extension, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use pulldown_cmark::{Event, Parser, Tag, TagEnd};
use regex::Regex;
use sqlx::PgConnection;
use std::{collections::BTreeMap, sync::LazyLock};
use uuid::Uuid;

mod delivery;
mod incoming;
pub(crate) use delivery::worker;

pub(super) fn incoming_enabled() -> bool {
    incoming::address("test").is_some()
}

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/issues/{iid}/subscribe",
            post(change).layer(Extension((Kind::Issue, true))),
        )
        .route(
            "/projects/{id}/issues/{iid}/unsubscribe",
            post(change).layer(Extension((Kind::Issue, false))),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/subscribe",
            post(change).layer(Extension((Kind::Review, true))),
        )
        .route(
            "/projects/{id}/merge_requests/{iid}/unsubscribe",
            post(change).layer(Extension((Kind::Review, false))),
        )
        .route(
            "/internal/mail_room/incoming_email",
            post(incoming::receive),
        )
}

pub(crate) fn web_routes() -> Router<App> {
    Router::new().route(
        "/-/sent_notifications/{token}/unsubscribe",
        get(delivery::confirm).post(delivery::unsubscribe),
    )
}

#[derive(Clone, Copy)]
struct Target {
    project: Uuid,
    issue: Option<i64>,
    review: Option<i64>,
}

impl Target {
    fn new(project: Uuid, kind: Kind, iid: i64) -> Self {
        Self {
            project,
            issue: matches!(kind, Kind::Issue).then_some(iid),
            review: matches!(kind, Kind::Review).then_some(iid),
        }
    }

    async fn set(self, db: &mut PgConnection, actor: &str, value: bool) -> WebResult<()> {
        sqlx::query(
            "INSERT INTO thread_subscriptions(project_id,issue_iid,review_iid,username,subscribed)
            VALUES($1,$2,$3,$4,$5) ON CONFLICT(project_id,issue_iid,review_iid,username)
            DO UPDATE SET subscribed=excluded.subscribed",
        )
        .bind(self.project)
        .bind(self.issue)
        .bind(self.review)
        .bind(actor)
        .bind(value)
        .execute(db)
        .await
        .map_err(internal)?;
        Ok(())
    }
}

pub(super) async fn subscribed(
    db: impl sqlx::PgExecutor<'_>,
    actor: &str,
    project: Uuid,
    kind: Kind,
    iid: i64,
) -> WebResult<bool> {
    let target = Target::new(project, kind, iid);
    sqlx::query_scalar("SELECT forge_thread_subscribed($1,$2,$3,$4)")
        .bind(actor)
        .bind(project)
        .bind(target.issue)
        .bind(target.review)
        .fetch_one(db)
        .await
        .map_err(internal)
}

/// The sidebar changes only the authenticated reader's own preference.
/// Bulk updates also require write access and the selected global review ID.
pub(super) enum ReviewSubscription {
    Sidebar,
    Bulk(i64),
}

pub(super) async fn set_review_subscription(
    app: &App,
    headers: &HeaderMap,
    path: &str,
    iid: i64,
    want: bool,
    source: ReviewSubscription,
) -> WebResult<i64> {
    let (actor, digest) = authenticated_v4(&app.db, headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let project =
        super::find_from_connection(&mut *tx, &actor, path, super::READABLE_PROJECTS).await?;
    sqlx::query("SELECT FROM forge_projects WHERE id=$1 AND ready FOR SHARE")
        .bind(project.id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    // Transfers lock the project, membership changes lock the account.
    // Recheck the route and visibility after obtaining both locks.
    lock_token(&mut tx, &actor, &digest).await?;
    let selected = match source {
        ReviewSubscription::Sidebar => None,
        ReviewSubscription::Bulk(id) => {
            super::lifecycle::writable(&mut tx, project.id).await?;
            Some(id)
        }
    };
    let (namespace, name) = path.rsplit_once('/').ok_or_else(missing)?;
    let api_id = sqlx::query_scalar(
        "SELECT r.api_id FROM reviews r
         WHERE r.project_id=$2 AND r.iid=$3 AND forge_thread_visible($1,$2,NULL,$3,NULL)
           AND forge_project_for_route($4,$5)=$2
           AND ($6::bigint IS NULL OR (r.api_id=$6 AND EXISTS(
               SELECT FROM project_access p WHERE p.id=$2 AND p.actor=$1
                 AND greatest(p.direct_level,p.group_level)>=30))) FOR KEY SHARE OF r",
    )
    .bind(&actor)
    .bind(project.id)
    .bind(iid)
    .bind(namespace)
    .bind(name)
    .bind(selected)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Target::new(project.id, Kind::Review, iid)
        .set(&mut tx, &actor, want)
        .await?;
    tx.commit().await.map_err(internal)?;
    Ok(api_id)
}

pub(super) async fn change(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
    Extension((kind, want)): Extension<(Kind, bool)>,
) -> WebResult<Response> {
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let project =
        super::find_from_connection(&mut *tx, &actor, &id, super::VISIBLE_PROJECTS).await?;
    match kind {
        Kind::Issue => {
            sqlx::query("SELECT WHERE forge_thread_visible($1,$2,$3,NULL,NULL)")
                .bind(&actor)
                .bind(project.id)
                .bind(iid)
                .fetch_optional(&mut *tx)
                .await
                .map_err(internal)?
                .ok_or_else(missing)?;
        }
        Kind::Review => {
            sqlx::query("SELECT FROM reviews r JOIN project_access p ON p.id=r.project_id
                WHERE p.actor=$1 AND p.id=$2 AND r.iid=$3 AND forge_thread_visible($1,$2,NULL,$3,NULL)
                  AND (r.author=$1 OR greatest(p.direct_level,p.group_level)>=30)")
                .bind(&actor).bind(project.id).bind(iid).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
        }
    }
    sqlx::query("SELECT FROM accounts WHERE username=$1 FOR UPDATE")
        .bind(&actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    lock_token(&mut tx, &actor, &digest).await?;
    if subscribed(&mut *tx, &actor, project.id, kind, iid).await? == want {
        return Ok(StatusCode::NOT_MODIFIED.into_response());
    }
    Target::new(project.id, kind, iid)
        .set(&mut tx, &actor, want)
        .await?;
    tx.commit().await.map_err(internal)?;
    let detail = match kind {
        Kind::Issue => issues::detail(State(app), headers, Path((id, iid))).await?,
        Kind::Review => {
            merge_requests::detail(
                State(app),
                headers,
                Path((id, iid)),
                axum::extract::Query(Default::default()),
            )
            .await?
        }
    };
    Ok((StatusCode::CREATED, detail).into_response())
}

fn mentions(text: &str, out: &mut BTreeMap<String, bool>) {
    static USER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?m)(?:^|[\s(\[{,:;!?])@([a-zA-Z0-9_][a-zA-Z0-9_.-]*)").unwrap()
    });
    if !text.contains('@') {
        return;
    }
    let mut skip = 0;
    for (event, range) in Parser::new(text).into_offset_iter() {
        match event {
            Event::Start(Tag::CodeBlock(_) | Tag::Link { .. } | Tag::Image { .. }) => skip += 1,
            Event::End(TagEnd::CodeBlock | TagEnd::Link | TagEnd::Image) => skip -= 1,
            Event::Text(_) if skip == 0 => {
                for capture in USER.captures_iter(&text[range.clone()]) {
                    let name = capture.get(1).unwrap();
                    let at = range.start + name.start() - 1;
                    if text[..at].ends_with('\\')
                        || text[range.start + name.end()..].starts_with('/')
                    {
                        continue;
                    }
                    let name = name.as_str().trim_end_matches('.').to_ascii_lowercase();
                    let direct = at == 0;
                    out.entry(name)
                        .and_modify(|v| *v |= direct)
                        .or_insert(direct);
                }
            }
            _ => {}
        }
    }
}

pub(crate) async fn created(
    db: &mut PgConnection,
    project: Uuid,
    kind: Kind,
    iid: i64,
    author: &str,
    title: &str,
    description: &str,
) -> WebResult<()> {
    let mut users = BTreeMap::new();
    mentions(title, &mut users);
    mentions(description, &mut users);
    let event = match kind {
        Kind::Issue => "new_issue",
        Kind::Review => "new_merge_request",
    };
    enqueue(
        db,
        Target::new(project, kind, iid),
        None,
        event,
        author,
        users,
    )
    .await
}

pub(crate) async fn edited(
    db: &mut PgConnection,
    project: Uuid,
    kind: Kind,
    iid: i64,
    author: &str,
    before: (&str, &str),
    after: (&str, &str),
) -> WebResult<()> {
    let mut users = BTreeMap::new();
    mentions(after.0, &mut users);
    mentions(after.1, &mut users);
    if !users.is_empty() {
        let mut old = BTreeMap::new();
        mentions(before.0, &mut old);
        mentions(before.1, &mut old);
        users.retain(|name, _| !old.contains_key(name));
        if !users.is_empty() {
            enqueue(
                db,
                Target::new(project, kind, iid),
                None,
                "edited_thread",
                author,
                users,
            )
            .await?;
        }
    }
    Ok(())
}

pub(crate) async fn state_change(
    db: &mut PgConnection,
    project: Uuid,
    kind: Kind,
    iid: i64,
    author: &str,
    closed: bool,
) -> WebResult<()> {
    let event = match (kind, closed) {
        (Kind::Issue, true) => "close_issue",
        (Kind::Issue, false) => "reopen_issue",
        (Kind::Review, true) => "close_merge_request",
        (Kind::Review, false) => "reopen_merge_request",
    };
    enqueue(
        db,
        Target::new(project, kind, iid),
        None,
        event,
        author,
        BTreeMap::new(),
    )
    .await
}

pub(super) async fn note(
    db: &mut PgConnection,
    project: Uuid,
    kind: Kind,
    id: i64,
    editor: Option<&str>,
) -> WebResult<()> {
    let (iid,author,body):(i64,String,String)=sqlx::query_as(match kind{
        Kind::Issue=>"SELECT i.iid,n.author,n.body FROM issue_notes n JOIN forge_issues i ON i.id=n.issue_id WHERE n.id=$1 AND i.project_id=$2",
        Kind::Review=>"SELECT r.iid,n.author,n.body FROM review_comments n JOIN reviews r ON r.id=n.review_id WHERE n.id=$1 AND r.project_id=$2"
    }).bind(id).bind(project).fetch_one(&mut *db).await.map_err(internal)?;
    let mut users = BTreeMap::new();
    mentions(&body, &mut users);
    let target = Target::new(project, kind, iid);
    if editor.is_none() {
        sqlx::query("UPDATE personal_todos SET done_at=now() WHERE project_id=$1 AND (issue_iid=$2 OR review_iid=$3)
            AND username=$4 AND done_at IS NULL")
            .bind(project).bind(target.issue).bind(target.review).bind(&author).execute(&mut *db).await.map_err(internal)?;
    }
    enqueue(
        db,
        target,
        Some(id),
        if editor.is_some() {
            "edited_note"
        } else {
            "new_note"
        },
        editor.unwrap_or(&author),
        users,
    )
    .await
}

async fn enqueue(
    db: &mut PgConnection,
    target: Target,
    note: Option<i64>,
    event: &str,
    author: &str,
    users: BTreeMap<String, bool>,
) -> WebResult<()> {
    let (names, direct): (Vec<_>, Vec<_>) = users.into_iter().unzip();
    let issue_note = target.issue.and(note);
    let review_note = target.review.and(note);
    // Keep reminders independent of mail preferences. Editing a note only alerts
    // newly mentioned users. The unique indexes also cover concurrent retries.
    sqlx::query(
        "WITH candidates AS (
           SELECT a.username,m.direct, a.primary_email IS NOT NULL AS has_email
           FROM accounts a
           LEFT JOIN unnest($7::text[],$8::boolean[]) m(name,direct) ON lower(a.username)=m.name
           WHERE (a.primary_email IS NOT NULL OR m.name IS NOT NULL)
             AND (EXISTS(SELECT FROM project_membership p WHERE p.id=$1 AND p.actor=a.username)
                 OR m.name IS NOT NULL OR EXISTS(SELECT FROM thread_subscriptions s
                    WHERE s.project_id=$1 AND (s.issue_iid=$2 OR s.review_iid=$3)
                      AND s.username=a.username AND s.subscribed))
        ), visible AS MATERIALIZED (
           SELECT * FROM candidates c WHERE forge_thread_visible(c.username,$1,$2,$3,$4)
        ), todos AS (
           INSERT INTO personal_todos(project_id,issue_iid,review_iid,issue_note_id,review_note_id,author_name,username,action)
           SELECT $1,$2,$3,$4,$5,$6,username,CASE WHEN direct THEN 'directly_addressed' ELSE 'mentioned' END
           FROM visible WHERE direct IS NOT NULL AND username<>$6
           ON CONFLICT DO NOTHING RETURNING username
        )
        INSERT INTO notification_deliveries(project_id,issue_iid,review_iid,issue_note_id,review_note_id,author,username,event,mentioned,revision)
        SELECT $1,$2,$3,$4,$5,$6,v.username,$9,v.direct IS NOT NULL,
            CASE WHEN $9 IN ('new_issue','new_merge_request','new_note','edited_note') THEN '-infinity'::timestamptz
                 WHEN $2 IS NOT NULL THEN (SELECT updated_at FROM forge_issues WHERE project_id=$1 AND iid=$2)
                 ELSE (SELECT updated_at FROM reviews WHERE project_id=$1 AND iid=$3) END
        FROM visible v
        WHERE has_email AND ($9<>'edited_note' OR v.username IN (SELECT username FROM todos))
          AND ($9<>'edited_thread' OR v.direct IS NOT NULL)
          AND forge_mail_address(v.username,$1,$2,$3,$6,$9,v.direct IS NOT NULL) IS NOT NULL
        ON CONFLICT DO NOTHING")
        .bind(target.project).bind(target.issue).bind(target.review).bind(issue_note).bind(review_note)
        .bind(author).bind(names).bind(direct).bind(event).execute(db).await.map_err(internal)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_visible_markdown_mentions() {
        let mut users = BTreeMap::new();
        mentions(
            "@Peer and @peer, @reviewer. user@domain.org `@literal` [@url](https://example.com) @group/name\n\n~~~\n@code\n~~~",
            &mut users,
        );
        assert_eq!(
            users,
            BTreeMap::from([("peer".to_owned(), true), ("reviewer".to_owned(), false)])
        );
    }
}
