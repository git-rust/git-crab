use super::datadog;
use crate::{
    App,
    access::Permission,
    repository::Repo,
    v4::{bad_request, input::WriteResult, merge_requests, webhooks::REQUEST_BODY_LIMIT},
};
use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use chrono::Utc;
use serde_json::Value;
use url::Url;
use uuid::Uuid;

mod build;
mod mobile;
mod variables;
pub(in crate::v4) use variables::runner_variables;

pub(super) const SUPPORTED: &[&str] = &[
    "jenkins",
    "drone-ci",
    "packagist",
    "squash-tm",
    "buildkite",
    "bamboo",
    "teamcity",
    "datadog",
    "diffblue-cover",
    "harbor",
    "apple-app-store",
    "google-play",
];

pub(super) fn text<'a>(fields: &'a Value, name: &str) -> Option<&'a str> {
    fields[name].as_str().filter(|s| !s.trim().is_empty())
}

fn buildkite_key(properties: &Value) -> Option<&str> {
    text(properties, "token")?
        .split(':')
        .next()
        .filter(|s| !matches!(*s, "" | "." | ".."))
}

// An omitted flag follows the current URL. An explicit setting survives host changes.
fn provider_ssl(properties: &Value, field: &str, saas: fn(&str) -> bool) -> bool {
    properties["enable_ssl_verification"]
        .as_bool()
        .unwrap_or_else(|| {
            text(properties, field)
                .and_then(|raw| Url::parse(raw).ok())
                .is_some_and(|url| url.scheme() == "https" && url.domain().is_some_and(saas))
        })
}

pub(super) fn drone_ssl(properties: &Value) -> bool {
    provider_ssl(properties, "drone_url", |host| host == "cloud.drone.io")
}

pub(super) fn teamcity_ssl(properties: &Value) -> bool {
    provider_ssl(properties, "teamcity_url", |host| {
        host.strip_suffix(".teamcity.com")
            .is_some_and(|name| !name.is_empty() && !name.contains('.'))
    })
}

pub(super) async fn validate(app: &App, slug: &str, properties: &mut Value) -> WriteResult<()> {
    if slug == "buildkite"
        || (matches!(slug, "jenkins" | "bamboo") && properties["enable_ssl_verification"].is_null())
    {
        properties["enable_ssl_verification"] = Value::Bool(true);
    }
    let mut errors = Vec::new();
    let mut invalid = |field: &str, reason: &str| {
        let messages =
            if reason == "can't be blank" && matches!(field, "teamcity_url" | "bamboo_url") {
                vec![reason, "must be a valid URL"]
            } else if slug == "harbor" && field == "url" && reason == "can't be blank" {
                vec!["must be a valid URL", reason]
            } else {
                vec![reason]
            };
        errors.push(format!(":{field}=>{messages:?}"));
    };
    let token = text(properties, "token");
    let username = text(properties, "username");
    let url = match slug {
        "datadog" => return datadog::validate(app, properties).await,
        "diffblue-cover" => {
            for (field, _) in variables::DIFFBLUE_FIELDS {
                if text(properties, field).is_none() {
                    invalid(field, "can't be blank");
                }
            }
            return validation_result(errors, false);
        }
        "bamboo" => "bamboo_url",
        "teamcity" => "teamcity_url",
        "jenkins" => {
            match text(properties, "project_name") {
                None => invalid("project_name", "can't be blank"),
                Some(name)
                    if name.split('/').any(|p| matches!(p, "" | "." | ".."))
                        || name.chars().any(char::is_control) =>
                {
                    invalid("project_name", "is invalid")
                }
                _ => {}
            }
            if username.is_some_and(|s| s.contains(':')) {
                invalid("username", "is invalid");
            }
            let password = text(properties, "password");
            if username.is_some() && password.is_none() {
                invalid("password", "can't be blank");
            } else if username.is_none() && password.is_some() {
                invalid("username", "can't be blank");
            }
            "jenkins_url"
        }
        "drone-ci" => "drone_url",
        "packagist" => {
            if username.is_none() {
                invalid("username", "can't be blank");
            }
            "server"
        }
        "apple-app-store" | "google-play" => return mobile::validate(slug, properties),
        "harbor" | "squash-tm" => "url",
        "buildkite" => "project_url",
        _ => return Err(bad_request("Unknown service").into()),
    };
    let mut blocked_hook = false;
    if let Some(raw) = text(properties, url) {
        if app.webhook_remote.webhook_url(raw).await.is_err() {
            let parsed = Url::parse(raw).ok();
            if slug == "packagist" {
                blocked_hook = true;
            } else if parsed
                .as_ref()
                .is_none_or(|u| !matches!(u.scheme(), "http" | "https"))
            {
                invalid(url, "is blocked: Only allowed schemes are http, https");
            } else if slug == "jenkins" {
                blocked_hook = true;
            } else {
                invalid(url, blocked_host(parsed.as_ref()));
            }
        }
    } else if slug != "packagist" {
        invalid(url, "can't be blank");
    }
    if slug == "harbor" {
        static PROJECT: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
            regex::Regex::new(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$").unwrap()
        });
        match text(properties, "project_name") {
            None => invalid("project_name", "can't be blank"),
            Some(name) if name.chars().count() > 255 => {
                invalid("project_name", "is too long (maximum is 255 characters)")
            }
            Some(name) if !PROJECT.is_match(name) => invalid("project_name", "is invalid"),
            _ => {}
        }
        if username.is_none() {
            invalid("username", "can't be blank");
        }
        if !text(properties, "password")
            .is_some_and(|s| crate::v4::ci_variables::maskable(s, false))
        {
            invalid("password", "is invalid");
        }
    }
    if matches!(slug, "bamboo" | "teamcity") {
        let plan = if slug == "bamboo" {
            "build_key"
        } else {
            "build_type"
        };
        for field in [plan, "username", "password"] {
            if text(properties, field).is_none() {
                invalid(field, "can't be blank");
            }
        }
        if username.is_some_and(|user| user.contains(':')) {
            invalid("username", "is invalid");
        }
    }
    match slug {
        "squash-tm" if token.is_some_and(|s| s.chars().count() > 255) => {
            invalid("token", "is too long (maximum is 255 characters)")
        }
        "drone-ci" | "packagist" | "buildkite" if token.is_none() => {
            invalid("token", "can't be blank")
        }
        "buildkite" if buildkite_key(properties).is_none() => invalid("token", "is invalid"),
        _ => {}
    }
    validation_result(errors, blocked_hook)
}

pub(super) fn blocked_host(url: Option<&Url>) -> &'static str {
    match url.and_then(Url::host) {
        Some(url::Host::Ipv4(ip)) if ip.is_loopback() => {
            "is blocked: Requests to localhost are not allowed"
        }
        Some(url::Host::Ipv6(ip)) if ip.is_loopback() => {
            "is blocked: Requests to localhost are not allowed"
        }
        Some(url::Host::Domain("localhost")) => "is blocked: Requests to localhost are not allowed",
        _ => "is invalid or disallowed",
    }
}

pub(super) fn validation_result(errors: Vec<String>, blocked_hook: bool) -> WriteResult<()> {
    if blocked_hook || !errors.is_empty() {
        let message = format!("Failed to update integration. {{{}}}", errors.join(", "));
        return Err((
            axum::http::StatusCode::BAD_REQUEST,
            axum::Json(serde_json::json!({"message":message})),
        )
            .into());
    }
    Ok(())
}

fn valid_push(payload: &Value) -> bool {
    payload["total_commits_count"]
        .as_u64()
        .is_some_and(|n| n > 0)
        && text(payload, "after").is_some_and(|after| !after.bytes().all(|b| b == b'0'))
}

fn valid_merge_request(payload: &Value) -> bool {
    let attrs = &payload["object_attributes"];
    attrs["state"] == "opened"
        && (matches!(attrs["action"].as_str(), Some("open" | "reopen"))
            || (attrs["action"] == "update" && text(attrs, "oldrev").is_some()))
}

fn hook(slug: &str, event: &str, payload: &Value) -> Option<&'static str> {
    match (slug, event) {
        ("datadog", _) => datadog::hook(event, payload),
        ("jenkins", "push") => Some("Push Hook"),
        ("jenkins", "tag_push") => Some("Tag Push Hook"),
        ("jenkins", "merge_request") => Some("Merge Request Hook"),
        // Squash TM names hooks by object_kind. Confidentiality is in event_type.
        ("squash-tm", "issue" | "confidential_issue") => Some("Issue Hook"),
        ("packagist" | "buildkite", "push" | "tag_push" | "merge_request") => Some("Service Hook"),
        ("drone-ci", "push" | "tag_push") if valid_push(payload) => Some("Service Hook"),
        ("drone-ci", "merge_request") if valid_merge_request(payload) => Some("Service Hook"),
        _ => None,
    }
}

// Drone and TeamCity prefer an open MR's update to a second build for its source push.
async fn has_open_review(app: &App, payload: &Value) -> Result<bool> {
    let branch = text(payload, "ref")
        .and_then(|name| name.strip_prefix("refs/heads/"))
        .context("missing push branch")?;
    let project = payload["project"]["id"]
        .as_i64()
        .context("missing project ID")?;
    let candidates: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT r.project_id,r.id FROM reviews r JOIN forge_projects p ON p.id=r.project_id
         WHERE p.api_id=$1 AND r.source_branch=$2 AND r.imported_state IS NULL
         AND NOT EXISTS(SELECT FROM review_sources s WHERE s.review_id=r.id)",
    )
    .bind(project)
    .bind(branch)
    .fetch_all(&app.db)
    .await?;
    let Some(&(id, _)) = candidates.first() else {
        return Ok(false);
    };
    let repo = Repo::authorized(app, String::new(), id, Permission::Read)
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let inactive = merge_requests::states(&app.db, &repo)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    Ok(candidates.iter().any(|(_, id)| !inactive.contains_key(id)))
}

fn append<'a>(url: &mut Url, parts: impl IntoIterator<Item = &'a str>) -> Result<()> {
    url.path_segments_mut()
        .map_err(|_| anyhow::anyhow!("invalid service URL"))?
        .pop_if_empty()
        .extend(parts);
    Ok(())
}

fn endpoint(slug: &str, props: &Value, payload: &Value) -> Result<Url> {
    let field = |key| text(props, key).context("missing integration setting");
    let mut url = Url::parse(match slug {
        "datadog" => return datadog::endpoint(props),
        "jenkins" => field("jenkins_url")?,
        "drone-ci" => field("drone_url")?,
        "packagist" => text(props, "server").unwrap_or("https://packagist.org"),
        "squash-tm" => field("url")?,
        "buildkite" => "https://webhook.buildkite.com/deliver",
        _ => anyhow::bail!("unknown service"),
    })?;
    match slug {
        "jenkins" => {
            append(
                &mut url,
                std::iter::once("project").chain(field("project_name")?.split('/')),
            )?;
        }
        "drone-ci" => {
            append(&mut url, ["hook"])?;
            let (owner, name) = text(&payload["project"], "path_with_namespace")
                .and_then(|full| full.rsplit_once('/'))
                .context("missing Drone project path")?;
            url.query_pairs_mut()
                .append_pair("owner", owner)
                .append_pair("name", name)
                .append_pair("access_token", field("token")?);
        }
        "packagist" => {
            append(&mut url, ["api", "update-package"])?;
            url.query_pairs_mut()
                .append_pair("username", field("username")?)
                .append_pair("apiToken", field("token")?);
        }
        "squash-tm" => {
            if let Some(token) = text(props, "token") {
                url.query_pairs_mut().append_pair("token", token);
            }
        }
        "buildkite" => {
            append(
                &mut url,
                [buildkite_key(props).context("missing Buildkite webhook token")?],
            )?;
        }
        _ => unreachable!(),
    }
    Ok(url)
}

pub(super) async fn send(
    app: &App,
    slug: &str,
    properties: &Value,
    event: &str,
    payload: &Value,
    key: &str,
) -> Result<Option<u16>> {
    if matches!(slug, "bamboo" | "teamcity") {
        return build::send(app, slug, properties, event, payload, key).await;
    }
    let Some(name) = hook(slug, event, payload) else {
        return Ok(None);
    };
    if slug == "drone-ci" && event == "push" && has_open_review(app, payload).await? {
        return Ok(None);
    }
    let body = if slug == "datadog" && matches!(event, "job" | "pipeline" | "archive_trace") {
        serde_json::to_vec(&datadog::prepare(app, event, payload)?)?
    } else {
        serde_json::to_vec(payload)?
    };
    ensure!(
        body.len() <= REQUEST_BODY_LIMIT,
        "integration request too large"
    );
    let mut headers = vec![
        ("Content-Type", "application/json".to_owned()),
        (
            "User-Agent",
            concat!("GitCrab/", env!("CARGO_PKG_VERSION")).to_owned(),
        ),
        ("X-Gitlab-Event", name.to_owned()),
        (
            "X-Gitlab-Instance",
            app.origin.as_str().trim_end_matches('/').to_owned(),
        ),
        ("X-Gitlab-Webhook-UUID", Uuid::new_v4().to_string()),
        ("Idempotency-Key", key.to_owned()),
        ("webhook-id", key.to_owned()),
        ("webhook-timestamp", Utc::now().timestamp().to_string()),
    ];
    if slug == "jenkins" && text(properties, "username").is_some() {
        headers.push(("Authorization", basic_auth(properties)?));
    }
    let verify = match slug {
        "drone-ci" => drone_ssl(properties),
        "jenkins" => properties["enable_ssl_verification"] != false,
        _ => true,
    };
    let url = endpoint(slug, properties, payload)?;
    let response = app
        .webhook_remote
        .post_webhook(url, &headers, &body, verify)
        .await?;
    Ok(Some(response.status))
}

fn basic_auth(properties: &Value) -> Result<String> {
    let user = text(properties, "username").context("missing service account")?;
    let password = text(properties, "password").context("missing service password")?;
    let auth = STANDARD.encode(format!("{user}:{password}"));
    Ok(format!("Basic {auth}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn buildkite_uses_the_webhook_token_only_and_packagist_defaults_to_its_public_server() {
        let fields = json!({"project_url":"https://example.test/pipeline","token":"hook:status"});
        assert_eq!(
            endpoint("buildkite", &fields, &Value::Null)
                .unwrap()
                .as_str(),
            "https://webhook.buildkite.com/deliver/hook"
        );
        let fields = json!({"username":"user","token":"token&other"});
        assert_eq!(
            endpoint("packagist", &fields, &Value::Null)
                .unwrap()
                .as_str(),
            "https://packagist.org/api/update-package?username=user&apiToken=token%26other"
        );
    }

    #[test]
    fn drone_ssl_tracks_the_current_url_only_when_the_flag_is_absent() {
        let mut settings = json!({});
        let cloud = "https://cloud.drone.io/builds";
        let custom = "https://drone.example.test";
        for (url, expected) in [
            (custom, false),
            (cloud, true),
            ("http://cloud.drone.io", false),
            (cloud, true),
            (custom, false),
        ] {
            settings["drone_url"] = json!(url);
            assert_eq!(drone_ssl(&settings), expected, "{url}");
        }
        for explicit in [false, true] {
            settings["enable_ssl_verification"] = json!(explicit);
            for url in [cloud, custom, cloud] {
                settings["drone_url"] = json!(url);
                assert_eq!(drone_ssl(&settings), explicit, "{url}");
            }
        }
    }

    #[test]
    fn drone_skips_deletions_empty_pushes_and_metadata_only_edits() {
        for event in ["push", "tag_push"] {
            let mut data = json!({"total_commits_count":1,"after":"a".repeat(40)});
            assert!(hook("drone-ci", event, &data).is_some());
            data["total_commits_count"] = json!(0);
            assert!(hook("drone-ci", event, &data).is_none());
            data["total_commits_count"] = json!(1);
            data["after"] = json!("0".repeat(40));
            assert!(hook("drone-ci", event, &data).is_none());
        }
        let mut mr = json!({"object_attributes":{"state":"opened","action":"update"}});
        assert!(hook("drone-ci", "merge_request", &mr).is_none());
        mr["object_attributes"]["oldrev"] = json!("old");
        assert!(hook("drone-ci", "merge_request", &mr).is_some());
        mr["object_attributes"]["state"] = json!("closed");
        assert!(hook("drone-ci", "merge_request", &mr).is_none());
        for slug in SUPPORTED {
            assert!(hook(slug, "pipeline", &Value::Null).is_none());
        }
    }
}
