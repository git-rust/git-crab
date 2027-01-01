mod requests;

use super::{Pagination, bad_request, groups, input::Input, members::transaction};
use crate::{
    App,
    access::{WebResult, internal, missing},
    membership::{Expiry, validate_expiry},
    projects::{MemberChange, Role, change_member},
    sessions,
};
use axum::{
    Extension, Json, Router,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Redirect, Response},
    routing::{get, put},
};
use chrono::{DateTime, NaiveDate, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Acquire, PgConnection};
use std::collections::HashSet;
use uuid::Uuid;

#[derive(Clone, Copy)]
enum Source {
    Group,
    Project,
}

pub(super) fn routes() -> Router<App> {
    let mut routes = Router::new();
    for (name, source) in [("groups", Source::Group), ("projects", Source::Project)] {
        let singular = format!("/{name}/{{id}}/invitations");
        let scoped = requests::routes(name)
            .route(&singular, get(list).post(create))
            .route(&format!("{singular}/{{email}}"), put(update).delete(remove))
            .layer(Extension(source));
        routes = routes.merge(scoped);
    }
    routes
}

enum Target {
    Group(i64),
    Project {
        id: Uuid,
        owner: String,
        name: String,
    },
}

impl Target {
    fn ids(&self) -> (Option<i64>, Option<Uuid>) {
        match self {
            Self::Group(id) => (Some(*id), None),
            Self::Project { id, .. } => (None, Some(*id)),
        }
    }

    fn check_level(&self, level: i32) -> WebResult<()> {
        match self {
            Self::Group(_) if matches!(level, 10 | 15 | 20 | 30 | 40 | 50) => Ok(()),
            Self::Group(_) => Err(bad_request(
                "Supported group levels are 10, 15, 20, 30, 40 and 50",
            )),
            Self::Project { .. } => Role::from_level(level).map(|_| ()),
        }
    }

    async fn grant(
        &self,
        conn: &mut PgConnection,
        actor: &str,
        recipient: &Recipient,
        level: i32,
        expires_at: Expiry,
    ) -> WebResult<()> {
        match self {
            Self::Group(id) => {
                groups::accept_invitation(conn, actor, *id, recipient.api_id, level, expires_at)
                    .await
            }
            Self::Project { owner, name, .. } => {
                change_member(
                    conn,
                    actor,
                    owner,
                    name,
                    &recipient.username,
                    MemberChange::Add(Role::from_level(level)?),
                    expires_at,
                )
                .await
            }
        }
    }
}

async fn target(
    conn: &mut PgConnection,
    actor: &str,
    id: &str,
    source: Source,
) -> WebResult<Target> {
    match source {
        Source::Group => Ok(Target::Group(
            groups::invitation_group(conn, actor, id).await?,
        )),
        Source::Project => {
            let project = super::members::managed_project(conn, actor, id).await?;
            Ok(Target::Project {
                id: project.id,
                owner: project.owner,
                name: project.name,
            })
        }
    }
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Addresses {
    Text(String),
    List(Vec<String>),
}

impl Addresses {
    fn entries(self) -> Vec<String> {
        let values = match self {
            Self::Text(value) => vec![value],
            Self::List(values) => values,
        };
        let mut entries = Vec::new();
        let mut seen = HashSet::new();
        for value in values {
            for entry in value
                .split(',')
                .map(str::trim)
                .filter(|entry| !entry.is_empty())
            {
                if seen.insert(entry.to_ascii_lowercase()) {
                    entries.push(entry.to_owned());
                }
            }
        }
        entries
    }
}

// CE's invitations API accepts DateTime. Its Vue date picker sends an ISO
// timestamp, while REST clients commonly send a date without a time.
fn expiry<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Expiry, D::Error> {
    Option::<String>::deserialize(d)?
        .map(|value| {
            value
                .parse::<NaiveDate>()
                .or_else(|_| value.parse::<DateTime<Utc>>().map(|date| date.date_naive()))
                .map_err(serde::de::Error::custom)
        })
        .transpose()
        .map(Some)
}

#[derive(Deserialize)]
struct NewInvitation {
    email: Option<Addresses>,
    user_id: Option<Addresses>,
    access_level: i32,
    #[serde(default, deserialize_with = "expiry")]
    expires_at: Expiry,
}

#[derive(sqlx::FromRow)]
struct Recipient {
    api_id: i64,
    username: String,
}

const SCOPE: &str = "group_id IS NOT DISTINCT FROM $1 AND project_id IS NOT DISTINCT FROM $2";
const FIELDS: &str = "invite_email, encode(token_digest,'hex') AS invite_token,
    access_level, expires_at, created_at,
    (SELECT coalesce(display_name, username) FROM accounts WHERE username=invited_by) AS created_by_name";

async fn create(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(input): Input<NewInvitation>,
) -> WebResult<(StatusCode, Json<Value>)> {
    let emails = input.email.map(Addresses::entries).unwrap_or_default();
    let users = input.user_id.map(Addresses::entries).unwrap_or_default();
    if emails.is_empty() && users.is_empty() {
        return Err(bad_request(
            "Must provide either email or user_id as a parameter",
        ));
    }
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let target = target(&mut tx, &actor, &id, source).await?;
    target.check_level(input.access_level)?;
    validate_expiry(&mut tx, input.expires_at).await?;
    if emails.iter().any(|address| !sessions::valid_email(address)) {
        return Err(bad_request("email is invalid"));
    }

    let mut messages = serde_json::Map::new();
    let mut deliveries = Vec::new();
    for (entry, email) in users
        .iter()
        .map(|value| (value, false))
        .chain(emails.iter().map(|value| (value, true)))
    {
        let recipient: Option<Recipient> = sqlx::query_as(
            "SELECT api_id, username FROM accounts WHERE api_id=$1 OR lower(primary_email)=$2",
        )
        .bind(if email {
            None
        } else {
            entry.parse::<i64>().ok()
        })
        .bind(email.then(|| entry.to_ascii_lowercase()))
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?;
        if let Some(recipient) = recipient {
            let mut item = tx.begin().await.map_err(internal)?;
            match target
                .grant(
                    &mut item,
                    &actor,
                    &recipient,
                    input.access_level,
                    input.expires_at,
                )
                .await
            {
                Ok(()) => item.commit().await.map_err(internal)?,
                Err(error) => {
                    item.rollback().await.map_err(internal)?;
                    if error.0.is_server_error() {
                        return Err(error);
                    }
                    let key = if email {
                        entry.clone()
                    } else {
                        recipient.username
                    };
                    messages.insert(key, json!(error.1));
                }
            }
        } else if email {
            let (group, project) = target.ids();
            let (token, digest) = crate::access::random_credential("");
            let inserted = sqlx::query(
                "INSERT INTO membership_invitations(group_id,project_id,invite_email,token_digest,invited_by,access_level,expires_at)
                 VALUES($1,$2,lower($3),$4,$5,$6,$7)
                 ON CONFLICT(group_id,project_id,invite_email) DO UPDATE SET token_digest=excluded.token_digest,
                 invited_by=excluded.invited_by,access_level=excluded.access_level,expires_at=excluded.expires_at,
                 created_at=excluded.created_at WHERE NOT forge_membership_active(membership_invitations.expires_at)",
            )
            .bind(group).bind(project).bind(entry).bind(digest.as_slice()).bind(&actor)
            .bind(input.access_level).bind(input.expires_at.flatten())
            .execute(&mut *tx).await.map_err(internal)?.rows_affected();
            if inserted == 1 {
                deliveries.push((entry.clone(), token));
            } else {
                messages.insert(entry.clone(), json!("Invite email has already been taken"));
            }
        } else {
            messages.insert(entry.clone(), json!("User not found"));
        }
    }
    tx.commit().await.map_err(internal)?;
    if !deliveries.is_empty() {
        tokio::spawn(async move {
            for (email, token) in deliveries {
                if deliver(&app, &email, &token).await.is_err() {
                    eprintln!(
                        "Membership invitation mail delivery failed; verify the configured sendmail transport."
                    );
                }
            }
        });
    }
    let body = if messages.is_empty() {
        json!({"status":"success"})
    } else {
        json!({"status":"error","message":messages})
    };
    Ok((StatusCode::CREATED, Json(body)))
}

async fn deliver(app: &App, email: &str, token: &str) -> anyhow::Result<()> {
    let link = app
        .origin
        .join(&format!("-/invites/{token}?invite_type=initial_email"))?;
    let host = app.origin.host_str().unwrap_or("localhost");
    sessions::recovery::send_mail(&format!(
        "From: GitCrab <noreply@{host}>\nTo: {email}\nSubject: Invitation to join GitCrab\nContent-Type: text/plain; charset=utf-8\n\nYou have been invited to join a project or group.\n\n{link}\n"
    )).await
}

#[derive(sqlx::FromRow, serde::Serialize)]
struct Invitation {
    invite_email: String,
    invite_token: String,
    access_level: i32,
    expires_at: Option<NaiveDate>,
    created_at: DateTime<Utc>,
    created_by_name: String,
}

#[derive(Deserialize)]
struct List {
    #[serde(flatten)]
    pagination: Pagination,
    query: Option<String>,
}

async fn list(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(id): Path<String>,
    Query(input): Query<List>,
) -> WebResult<Response> {
    let page = input.pagination.validate()?;
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let (group, project) = target(&mut tx, &actor, &id, source).await?.ids();
    let filter = format!(
        "FROM membership_invitations WHERE {SCOPE} AND ($3::text IS NULL OR invite_email=lower($3))"
    );
    let total: i64 = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
        .bind(group)
        .bind(project)
        .bind(&input.query)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
    let rows: Vec<Invitation> = sqlx::query_as(&format!(
        "SELECT {FIELDS} {filter} ORDER BY created_at,invite_email LIMIT $4 OFFSET $5",
    ))
    .bind(group)
    .bind(project)
    .bind(&input.query)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(&app.origin, &uri, rows, total as u64)
}

#[derive(Deserialize)]
struct Edit {
    access_level: Option<i32>,
    #[serde(default, deserialize_with = "expiry")]
    expires_at: Expiry,
}

// The member UI identifies a pending invitation by row ID. Check the target
// inside the same locked transaction as the role or expiration change.
pub(super) async fn change_from_members(
    conn: &mut PgConnection,
    actor: &str,
    id: i64,
    project: bool,
    invite: i64,
    patch: Option<(Option<i32>, Expiry)>,
) -> WebResult<()> {
    let source = if project {
        Source::Project
    } else {
        Source::Group
    };
    let target = target(conn, actor, &id.to_string(), source).await?;
    let (group, project) = target.ids();
    let result=if let Some((role,expiry))=patch {
        if let Some(level)=role{target.check_level(level)?;}
        validate_expiry(conn,expiry).await?;
        sqlx::query(&format!("UPDATE membership_invitations SET access_level=coalesce($4,access_level),
             expires_at=CASE WHEN $5 THEN $6 ELSE expires_at END WHERE {SCOPE} AND id=$3 AND forge_membership_active(expires_at)"))
            .bind(group).bind(project).bind(invite).bind(role).bind(expiry.is_some()).bind(expiry.flatten())
            .execute(conn).await
    }else{
        sqlx::query(&format!("DELETE FROM membership_invitations WHERE {SCOPE} AND id=$3"))
            .bind(group).bind(project).bind(invite).execute(conn).await
    }.map_err(internal)?;
    if result.rows_affected() != 1 {
        return Err(missing());
    }
    Ok(())
}

async fn update(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path((id, email)): Path<(String, String)>,
    Input(input): Input<Edit>,
) -> WebResult<Json<Invitation>> {
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let target = target(&mut tx, &actor, &id, source).await?;
    if let Some(level) = input.access_level {
        target.check_level(level)?;
    } else if input.expires_at.is_none() {
        return Err(bad_request("Provide an access_level or expires_at"));
    }
    validate_expiry(&mut tx, input.expires_at).await?;
    let (group, project) = target.ids();
    let row = sqlx::query_as(&format!(
        "UPDATE membership_invitations SET access_level=coalesce($4,access_level),
         expires_at=CASE WHEN $5 THEN $6 ELSE expires_at END WHERE {SCOPE} AND invite_email=lower($3)
         RETURNING {FIELDS}",
    )).bind(group).bind(project).bind(email).bind(input.access_level).bind(input.expires_at.is_some())
        .bind(input.expires_at.flatten()).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(row))
}

async fn remove(
    State(app): State<App>,
    Extension(source): Extension<Source>,
    headers: HeaderMap,
    Path((id, email)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let (group, project) = target(&mut tx, &actor, &id, source).await?.ids();
    let removed = sqlx::query(&format!(
        "DELETE FROM membership_invitations WHERE {SCOPE} AND invite_email=lower($3)"
    ))
    .bind(group)
    .bind(project)
    .bind(email)
    .execute(&mut *tx)
    .await
    .map_err(internal)?
    .rows_affected();
    if removed == 0 {
        return Err(missing());
    }
    tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(sqlx::FromRow)]
struct Pending {
    path: String,
    group_id: Option<i64>,
    project_api_id: Option<i64>,
    invited_by: String,
    access_level: i32,
    expires_at: Option<NaiveDate>,
    api_id: i64,
    username: String,
}

pub(crate) async fn accept(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path(token): Path<String>,
) -> WebResult<Response> {
    let digest = Sha256::digest(token.as_bytes());
    // The browser middleware is the sole source of this authorization scheme.
    if !headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| value.starts_with("ForgeSession "))
    {
        let mut response = sessions::redirect_to_login(&app, &uri);
        if sessions::registration::signup_enabled(&app.db).await? {
            let email: Option<String> = sqlx::query_scalar(
                "SELECT i.invite_email FROM membership_invitations i
                 WHERE i.token_digest=$1 AND forge_membership_active(i.expires_at)
                 AND NOT EXISTS(SELECT FROM accounts a WHERE lower(a.primary_email)=i.invite_email)",
            )
            .bind(digest.as_slice())
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?;
            if let Some(email) = email {
                let query = url::form_urlencoded::Serializer::new(String::new())
                    .append_pair("invite_email", &email)
                    .finish();
                response.headers_mut().insert(
                    header::LOCATION,
                    format!("/users/sign_up?{query}")
                        .parse()
                        .map_err(internal)?,
                );
            }
        }
        response
            .headers_mut()
            .insert(header::REFERRER_POLICY, "no-referrer".parse().unwrap());
        return Ok(response);
    }
    let (actor, mut tx) = transaction(&app, &headers).await?;
    let pending: Pending = sqlx::query_as(
        "SELECT coalesce(n.full_path, p.owner || '/' || p.name) AS path, i.group_id,
         p.api_id AS project_api_id,i.invited_by,i.access_level,i.expires_at,a.api_id,a.username
         FROM membership_invitations i JOIN accounts a ON a.username=$1 AND lower(a.primary_email)=i.invite_email
         LEFT JOIN namespaces n ON n.id=i.group_id LEFT JOIN forge_projects p ON p.id=i.project_id
         WHERE i.token_digest=$2 AND forge_membership_active(i.expires_at) FOR UPDATE OF i",
    ).bind(actor).bind(digest.as_slice()).fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(missing)?;
    let (id, source) = match (pending.group_id, pending.project_api_id) {
        (Some(id), None) => (id, Source::Group),
        (None, Some(id)) => (id, Source::Project),
        _ => return Err(missing()),
    };
    let target = target(&mut tx, &pending.invited_by, &id.to_string(), source).await?;
    let recipient = Recipient {
        api_id: pending.api_id,
        username: pending.username,
    };
    match target
        .grant(
            &mut tx,
            &pending.invited_by,
            &recipient,
            pending.access_level,
            Some(pending.expires_at),
        )
        .await
    {
        Ok(()) => {}
        Err(error) if error.0 == StatusCode::CONFLICT => {}
        Err(error) => return Err(error),
    }
    sqlx::query("DELETE FROM membership_invitations WHERE token_digest=$1")
        .bind(digest.as_slice())
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut response = Redirect::to(&format!("/{}", pending.path)).into_response();
    response
        .headers_mut()
        .insert(header::REFERRER_POLICY, "no-referrer".parse().unwrap());
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    Ok(response)
}
