//! Mattermost callbacks use their own project credential. They never inherit a
//! browser's authorization and must not run a shell, follow a response URL or
//! reveal project data before a member has explicitly approved the link.
use super::{Target, catalog, groups, private};
use crate::{
    App,
    access::{self, WebResult, internal},
    v4::{
        self,
        input::{WriteError, WriteResult},
        issues::Context,
    },
};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::post,
};
use ring::hmac;
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

mod browser;
mod issue;
mod pipeline;
pub(crate) use browser::routes as browser_routes;
pub(super) const SLUG: &str = "mattermost-slash-commands";
const ACCOUNTS: &str = "/-/user_settings/integration_accounts";
const ACCESS_DENIED: &str = "You are not allowed to perform the given chatops command.";
const UNKNOWN: &str = ":sweat_smile: Couldn't identify you, nor can I authorize you!";

pub(super) fn routes() -> Router<App> {
    Router::new()
        .route(
            "/projects/{id}/integrations/mattermost_slash_commands/trigger",
            post(trigger),
        )
        .route(
            "/projects/{id}/services/mattermost_slash_commands/trigger",
            post(trigger),
        )
        .layer(DefaultBodyLimit::max(16 * 1024))
}

fn credential(s: &str) -> bool {
    !s.trim().is_empty() && s.len() <= 1024 && !s.chars().any(char::is_control)
}
pub(super) fn validate(properties: &serde_json::Map<String, Value>) -> WriteResult<()> {
    if !properties
        .get("token")
        .and_then(Value::as_str)
        .is_some_and(credential)
    {
        return Err(catalog::invalid("token", "is invalid"));
    }
    Ok(())
}

fn matches_token(stored: &str, supplied: &str) -> bool {
    // Use fixed-size tags and ring's constant-time comparison.
    let key = hmac::Key::new(hmac::HMAC_SHA256, b"mattermost-command-comparison-v1");
    credential(stored)
        && credential(supplied)
        && hmac::verify(
            &key,
            supplied.as_bytes(),
            hmac::sign(&key, stored.as_bytes()).as_ref(),
        )
        .is_ok()
}

fn label(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-' | b'_'))
}

fn ephemeral(text: &str) -> Response {
    private(json!({"response_type":"ephemeral","status":200,"text":text}))
}

async fn permission(
    db: &mut PgConnection,
    project: Uuid,
    username: &str,
) -> WebResult<Option<(v4::Project, i64)>> {
    // Membership writers take a conflicting account lock. Read the actual
    // role only after waiting for any pending membership changes.
    let account:Option<i64>=sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1
        AND NOT blocked AND NOT resource_bot AND (login_locked_until IS NULL OR login_locked_until <= statement_timestamp())
        FOR SHARE")
        .bind(username).fetch_optional(&mut *db).await.map_err(internal)?;
    let Some(account) = account else {
        return Ok(None);
    };
    let member = sqlx::query_as(&format!(
        "SELECT {} {} WHERE p.id=$1 AND p.actor=$2",
        v4::PROJECT_FIELDS,
        v4::PROJECT_MEMBERSHIP
    ))
    .bind(project)
    .bind(username)
    .fetch_optional(db)
    .await
    .map_err(internal)?;
    Ok(member.map(|p| (p, account)))
}

async fn trigger(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    body: Bytes,
) -> WriteResult<Response> {
    let params = catalog::params(&headers, None, &body)?;
    let Some(token) = params.get("token") else {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"token is missing"})),
        )
            .into());
    };
    let hidden = || {
        (
            StatusCode::NOT_FOUND,
            Json(json!({"message":"404 Integration Not Found"})),
        )
    };
    let supplied = token
        .as_str()
        .filter(|s| credential(s))
        .ok_or_else(hidden)?;
    let (owner, name) = id.rsplit_once('/').unwrap_or(("", ""));
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let project:Uuid=sqlx::query_scalar("SELECT id FROM forge_projects WHERE ready AND NOT archived
        AND deletion_marked_at IS NULL AND (api_id=$1 OR id=forge_project_for_route($2,$3)) FOR KEY SHARE")
        .bind(id.parse::<i64>().ok()).bind(owner).bind(name)
        .fetch_optional(&mut *tx).await.map_err(internal)?.ok_or_else(hidden)?;
    let target = Target {
        project: Some(project),
        group: None,
    };
    target.lock(&mut tx, SLUG).await?;
    let setting = target
        .lookup(&mut tx, SLUG)
        .await?
        .filter(|s| s.active)
        .ok_or_else(hidden)?;
    if !setting.decrypt(&app.ci_key)?["token"]
        .as_str()
        .is_some_and(|s| matches_token(s, supplied))
    {
        return Err(hidden().into());
    }

    let read = |field: &str| {
        params
            .get(field)
            .and_then(Value::as_str)
            .unwrap_or_default()
    };
    let (team, chat, domain, nickname) = (
        read("team_id"),
        read("user_id"),
        read("team_domain"),
        read("user_name"),
    );
    if ![team, chat, domain, nickname].into_iter().all(label) {
        return Ok(ephemeral(UNKNOWN));
    }
    let actor: Option<(String, bool)> = sqlx::query_as(
        "SELECT username,can_execute FROM mattermost_command_accounts
        WHERE project_id=$1 AND integration_id=$2 AND team_id=$3 AND chat_id=$4
        AND team_domain=$5 AND username IS NOT NULL FOR SHARE",
    )
    .bind(project)
    .bind(setting.id)
    .bind(team)
    .bind(chat)
    .bind(domain)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    if let Some((user, can_execute)) = actor {
        if !can_execute {
            return Ok(ephemeral(&format!(
                "This connection only authorized command help. Revoke the connection at {}{ACCOUNTS} and reconnect to authorize commands.",
                app.origin.origin().ascii_serialization()
            )));
        }
        let Some((member, account)) = permission(&mut tx, project, &user).await? else {
            return Ok(ephemeral(ACCESS_DENIED));
        };
        let ctx = Context::with_project(user, member)?;
        let text = read("text");
        if let Some(action) = pipeline::parse(text, read("channel_id"), chat) {
            return match pipeline::start(&app, tx, &ctx, action).await {
                Err(e) if matches!(e.0, StatusCode::FORBIDDEN | StatusCode::NOT_FOUND) => {
                    Ok(ephemeral(ACCESS_DENIED))
                }
                other => other.map_err(Into::into),
            };
        }
        if let Some(action) = issue::parse(text) {
            let response = match issue::execute(&app, &mut tx, &ctx, account, action).await {
                Ok(reply) => reply,
                Err(WriteError::Access(e)) if e.0 == StatusCode::FORBIDDEN => {
                    return Ok(ephemeral(ACCESS_DENIED));
                }
                Err(WriteError::Access(e)) if e.0 == StatusCode::NOT_FOUND => {
                    return Ok(ephemeral(issue::NOT_FOUND));
                }
                Err(WriteError::Validation(StatusCode::BAD_REQUEST, Json(errors))) => {
                    let message = errors["message"]["title"][0]
                        .as_str()
                        .unwrap_or("is invalid");
                    return Ok(ephemeral(&format!(
                        "The action was not successful, because:\n- Title {message}"
                    )));
                }
                Err(error) => return Err(error),
            };
            tx.commit().await.map_err(internal)?;
            return Ok(response);
        }
        let command = read("command").trim_start_matches('/');
        let command = if label(command) { command } else { "gitlab" };
        let prefix = if text.starts_with("help") {
            ""
        } else {
            "The specified command is not valid.\n\n"
        };
        let root = app.origin.origin().ascii_serialization();
        let path = format!("{}/{}", ctx.project.owner, ctx.project.name);
        let reply = format!(
            "{prefix}*Available commands*\n\n/{command} help\n/{command} issue show <id>\n/{command} issue new <title> *`⇧ Shift`*+*`↵ Enter`* <description>\n/{command} issue search <your query>\n/{command} issue close <id>\n/{command} issue comment <id> *`⇧ Shift`*+*`↵ Enter`* <comment>\n/{command} deploy <environment> to <target-environment>\n/{command} run <command> <arguments>\n\n*Project*\n\n{root}/{path}\n\nManage or revoke this account at {root}{ACCOUNTS}."
        );
        return Ok(ephemeral(&reply));
    }
    // Keep at most one live authorization request per identity. An existing
    // approved identity cannot be replaced by a different team domain.
    sqlx::query(
        "DELETE FROM mattermost_command_accounts WHERE project_id=$1 AND
        (expires_at<=statement_timestamp() OR integration_id<>$2)",
    )
    .bind(project)
    .bind(setting.id)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let (secret, digest) = access::random_credential("");
    let added=sqlx::query("INSERT INTO mattermost_command_accounts
        (project_id,integration_id,team_id,chat_id,team_domain,chat_name,challenge_digest,expires_at)
        SELECT $1,$2,$3,$4,$5,$6,$7,clock_timestamp()+interval '10 minutes'
        WHERE (SELECT count(*) FROM mattermost_command_accounts WHERE project_id=$1 AND username IS NULL)<128
        ON CONFLICT(project_id,team_id,chat_id) DO UPDATE SET
          challenge_digest=excluded.challenge_digest,expires_at=excluded.expires_at,
          chat_name=excluded.chat_name,team_domain=excluded.team_domain
        WHERE mattermost_command_accounts.username IS NULL")
        .bind(project).bind(setting.id).bind(team).bind(chat).bind(domain).bind(nickname)
        .bind(digest.as_slice()).execute(&mut *tx).await.map_err(internal)?.rows_affected();
    if added != 1 {
        return Ok(ephemeral(UNKNOWN));
    }
    tx.commit().await.map_err(internal)?;
    let url = format!(
        "{}{ACCOUNTS}/new?token={secret}",
        app.origin.origin().ascii_serialization()
    );
    Ok(ephemeral(&format!(
        ":wave: Hi there! Before I do anything for you, please [connect your GitCrab account]({url})."
    )))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn credentials_must_match_exactly_and_be_nonblank() {
        assert!(matches_token("secret-1", "secret-1"));
        for value in ["", "  ", "secret", "secret-2", "secret-1\0"] {
            assert!(!matches_token("secret-1", value));
        }
        assert!(!matches_token(" ", " "));
        assert!(validate(json!({"token":"\t"}).as_object().unwrap()).is_err());
    }
}
