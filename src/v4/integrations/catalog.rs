use super::{delivery, service, tasks, tracker, wiki};
use crate::{
    App,
    v4::{
        bad_request,
        input::{WriteError, WriteResult},
    },
};
use axum::{
    Json,
    http::{HeaderMap, StatusCode, header},
};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use std::{
    collections::{BTreeMap, HashSet},
    sync::LazyLock,
};

// CE 19.6.2 API::Integrations::INTEGRATIONS, excluding development mocks.
// Command credentials have no public fields. Discord's
// per-event channels are themselves webhook URLs and must stay private.
#[derive(Deserialize)]
pub(in crate::v4) struct Spec {
    pub title: String,
    pub required: Vec<String>,
    pub text: Vec<String>,
    pub booleans: Vec<String>,
    #[serde(default)]
    project_only: bool,
    #[serde(default)]
    public: Vec<String>,
}

static CATALOG: LazyLock<BTreeMap<String, Spec>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("catalog.json")).expect("invalid integration catalog")
});

fn error(message: impl Into<String>) -> WriteError {
    (
        StatusCode::BAD_REQUEST,
        Json(json!({"error":message.into()})),
    )
        .into()
}

pub(super) fn spec(slug: &str, put: bool, group: bool) -> WriteResult<&'static Spec> {
    let spec = CATALOG.get(slug).ok_or_else(|| {
        if put {
            (
                StatusCode::NOT_FOUND,
                Json(json!({"error":"404 Not Found"})),
            )
                .into()
        } else {
            error("slug does not have a valid value")
        }
    })?;
    if group && spec.project_only {
        return Err(bad_request("400 Integration not available").into());
    }
    Ok(spec)
}

pub(super) fn events() -> Value {
    json!({
        "commit_events":true, "push_events":true, "issues_events":true,
        "incident_events":false, "alert_events":true, "confidential_issues_events":true,
        "merge_requests_events":true, "tag_push_events":true, "deployment_events":false,
        "note_events":true, "confidential_note_events":true, "pipeline_events":true,
        "wiki_page_events":true, "job_events":true, "comment_on_event_enabled":true
    })
}

pub(super) fn initial_settings(slug: &str) -> (Value, Value) {
    if slug == "jira" {
        return (
            json!({"jira_auth_type":0,"issues_enabled":false,"project_keys":[]}),
            json!({"commit_events":true,"merge_requests_events":true,"comment_on_event_enabled":true}),
        );
    }
    if slug == super::commands::SLUG {
        return (json!({}), json!({}));
    }
    if slug == "emails-on-push" {
        return (
            json!({"branches_to_be_notified":"all"}),
            json!({"push_events":true,"tag_push_events":true}),
        );
    }
    if slug == "pipelines-email" {
        return (
            json!({"branches_to_be_notified":"default","notify_only_broken_pipelines":true,"notify_only_when_pipeline_status_changes":false,"notify_child_pipelines":true}),
            json!({"pipeline_events":true}),
        );
    }
    if wiki::is_link(slug)
        || matches!(
            slug,
            "zentao" | "diffblue-cover" | "harbor" | "apple-app-store" | "google-play"
        )
    {
        return (json!({}), json!({}));
    }
    if tracker::is_tracker(slug)
        || tasks::SUPPORTED.contains(&slug)
        || matches!(slug, "bamboo" | "pushover" | "campfire" | "irker")
    {
        return (json!({}), json!({"push_events":true}));
    }
    let mut flags = events();
    if service::SUPPORTED.contains(&slug) {
        if slug == "jenkins" {
            flags["merge_requests_events"] = json!(false);
            flags["tag_push_events"] = json!(false);
        }
        return (json!({}), flags);
    }
    (
        json!({
            "notify_only_broken_pipelines":true,
            "notify_only_when_pipeline_status_changes":false,
            "branches_to_be_notified":"default",
            "labels_to_be_notified_behavior":"match_any"
        }),
        flags,
    )
}

fn supported(slug: &str) -> bool {
    slug == super::commands::SLUG
        || slug == "irker"
        || delivery::SUPPORTED.contains(&slug)
        || delivery::mail::SUPPORTED.contains(&slug)
        || service::SUPPORTED.contains(&slug)
        || tasks::SUPPORTED.contains(&slug)
        || wiki::is_link(slug)
        || tracker::is_tracker(slug)
}

pub(in crate::v4) fn settings() -> impl Iterator<Item = (&'static str, &'static Spec)> {
    CATALOG
        .iter()
        .filter(|(slug, _)| supported(slug))
        .map(|(slug, spec)| (slug.as_str(), spec))
}

pub(super) fn params(
    headers: &HeaderMap,
    query: Option<&str>,
    body: &[u8],
) -> WriteResult<Map<String, Value>> {
    let parse_form = |raw: &[u8]| {
        let mut result = Map::new();
        let mut keys = Vec::new();
        for (field, value) in url::form_urlencoded::parse(raw) {
            if field == "project_keys[]" {
                keys.push(Value::String(value.into_owned()));
            } else {
                result.insert(field.into_owned(), Value::String(value.into_owned()));
            }
        }
        if !keys.is_empty() {
            result.insert("project_keys".into(), Value::Array(keys));
        }
        result
    };
    let mut params = parse_form(query.unwrap_or_default().as_bytes());
    if !body.is_empty() {
        let form = headers
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.split(';').next())
            .is_some_and(|v| {
                v.trim()
                    .eq_ignore_ascii_case("application/x-www-form-urlencoded")
            });
        if form {
            params.extend(parse_form(body));
        } else {
            params.extend(
                crate::v4::input::json_object::<Map<String, Value>>(body)
                    .ok_or_else(|| error("Invalid JSON"))?,
            );
        }
    }
    Ok(params)
}

pub(super) struct Changes {
    pub inherit: Option<bool>,
    pub events: Map<String, Value>,
    pub properties: Map<String, Value>,
}

// Grape accepts form spellings such as "on" and numeric JSON 0/1.
fn flag(value: &Value) -> Option<bool> {
    match value {
        Value::Bool(v) => Some(*v),
        Value::String(s) => match s.to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" | "on" | "t" => Some(true),
            "false" | "0" | "no" | "off" | "f" => Some(false),
            _ => None,
        },
        _ => match value.as_u64()? {
            1 => Some(true),
            0 => Some(false),
            _ => None,
        },
    }
}

impl Spec {
    // The edit page also displays delivery history. Never include a service
    // hook destination there, even when the REST API considers it public.
    pub(in crate::v4) fn masked(&self, slug: &str, field: &str) -> bool {
        !self.public.iter().any(|key| key == field)
            || (super::history::supported(slug)
                && (field.ends_with("_url") || matches!(field, "url" | "server")))
    }

    pub(super) fn retain_secrets(
        &self,
        slug: &str,
        current: &Value,
        params: &mut Map<String, Value>,
    ) -> WriteResult<()> {
        // Do not repoint a saved credential, even through a forged form.
        // Compare under the same advisory lock as the actual write.
        let changed = params.iter().any(|(key, new)| {
            let name = key.as_str();
            (name.ends_with("_url")
                || matches!(
                    name,
                    "url"
                        | "server"
                        | "hostname"
                        | "subdomain"
                        | "datadog_site"
                        | "username"
                        | "jira_auth_type"
                ))
                && !(name == "username" && matches!(slug, "mattermost" | "slack"))
                && *new != current[key]
                && !(new == "" && current[key].is_null())
                && !(name == "jira_auth_type"
                    && new
                        .as_str()
                        .and_then(|s| s.parse::<i64>().ok())
                        .is_some_and(|n| Some(n) == current[key].as_i64()))
        });
        for field in self.required.iter().chain(&self.text) {
            if !self.masked(slug, field) || params.contains_key(field) || current[field].is_null() {
                continue;
            }
            if changed && !self.public.contains(field) && current[field] != "" {
                return Err(error("Enter new credentials when changing the connection."));
            }
            params.insert(field.clone(), current[field].clone());
        }
        Ok(())
    }

    // A project may override an inherited destination, but never borrow
    // credentials for that destination from its parent. The same applies
    // when an administrator repoints a local service without a new secret.
    pub(super) fn clear_destinations(
        &self,
        slug: &str,
        inherited: bool,
        properties: &mut Value,
        changes: &Map<String, Value>,
    ) {
        if inherited {
            properties
                .as_object_mut()
                .unwrap()
                .retain(|key, _| self.public.contains(key));
        }
        if slug == "jira" {
            // A new connection must supply its own password. In particular,
            // never send a local override's secret to an inherited API host.
            let reset = inherited
                || changes.get("url").is_some_and(|new| {
                    new.as_str().map(|s| s.trim_end_matches('/')) != properties["url"].as_str()
                });
            let fields = properties.as_object_mut().unwrap();
            fields.remove("password");
            if reset {
                fields.remove("api_url");
                fields.remove("username");
                fields.remove("deployment_type");
            }
            return;
        }
        let (endpoint, secret) = match slug {
            "jenkins" => ("jenkins_url", "password"),
            "bamboo" => ("bamboo_url", "password"),
            "harbor" => ("url", "password"),
            "teamcity" => ("teamcity_url", "password"),
            "matrix" | "telegram" => ("hostname", "token"),
            "assembla" | "campfire" => ("subdomain", "token"),
            "squash-tm" => ("url", "token"),
            _ => return,
        };
        if changes
            .get(endpoint)
            .is_some_and(|url| url != &properties[endpoint])
        {
            properties.as_object_mut().unwrap().remove(secret);
        }
    }

    pub(super) fn public_properties(&self, slack_group: bool, properties: &Value) -> Value {
        let mut result = Map::new();
        for field in &self.public {
            result.insert(field.clone(), properties[field].clone());
        }
        if slack_group {
            result.insert("group_mention_channel".to_owned(), Value::Null);
            result.insert("group_confidential_mention_channel".to_owned(), Value::Null);
        }
        Value::Object(result)
    }

    pub(super) fn changes(
        &self,
        slug: &str,
        group: bool,
        params: &Map<String, Value>,
    ) -> WriteResult<Changes> {
        let mut errors = Vec::new();
        let mut properties = Map::new();
        let mut events = Map::new();
        for field in &self.required {
            if !params.contains_key(field) {
                errors.push(format!("{field} is missing"));
            }
        }
        let mut inherit = None;
        for field in self
            .booleans
            .iter()
            .map(String::as_str)
            .chain(["use_inherited_settings"])
        {
            let Some(value) = params.get(field) else {
                continue;
            };
            if value.is_null() && field.starts_with("notify_only_") {
                properties.insert(field.into(), Value::Null);
                continue;
            }
            let Some(value) = flag(value) else {
                errors.push(format!("{field} is invalid"));
                continue;
            };
            if field == "use_inherited_settings" {
                inherit = Some(value);
            } else if slug == "datadog"
                && matches!(field, "subgroup_events" | "project_events" | "build_events")
            {
                // These names are advertised in CE's API but have no model setters.
                errors.push(format!("{field} is not supported"));
            } else if field.ends_with("_events") || field == "comment_on_event_enabled" {
                events.insert(field.into(), Value::Bool(value));
            } else {
                properties.insert(field.into(), Value::Bool(value));
            }
        }
        if !errors.is_empty() {
            return Err(error(errors.join(", ")));
        }
        if matches!(slug, "gitlab-slack-application" | "jira-cloud-app")
            || (!group && slug == "zentao")
        {
            return Err(bad_request("400 Integration not available").into());
        }
        if !supported(slug) || (self.public.is_empty() && slug != super::commands::SLUG) {
            return Err((
                StatusCode::NOT_IMPLEMENTED,
                Json(json!({"message":"This integration is not supported."})),
            )
                .into());
        }
        for field in self.required.iter().chain(&self.text) {
            if let Some(value) = params.get(field) {
                if slug == "jira" {
                    match field.as_str() {
                        "project_keys" => {
                            if !value
                                .as_array()
                                .is_some_and(|keys| keys.iter().all(Value::is_string))
                            {
                                return Err(error("project_keys is invalid"));
                            }
                            properties.insert(field.clone(), value.clone());
                            continue;
                        }
                        "jira_auth_type" => {
                            let kind = value
                                .as_i64()
                                .or_else(|| value.as_str()?.parse().ok())
                                .ok_or_else(|| error("jira_auth_type is invalid"))?;
                            if !(0..=2).contains(&kind) {
                                return Err(invalid(
                                    "jira_auth_type",
                                    "is not included in the list",
                                ));
                            }
                            properties.insert(field.clone(), json!(kind));
                            continue;
                        }
                        "issues_enabled" if value.is_boolean() || value.is_number() => {
                            let enabled =
                                flag(value).ok_or_else(|| error("issues_enabled is invalid"))?;
                            properties.insert(field.clone(), json!(enabled));
                            continue;
                        }
                        _ => {}
                    }
                }
                if value.is_number()
                    && matches!(
                        (slug, field.as_str()),
                        ("matrix" | "telegram" | "campfire", "room")
                            | ("telegram", "thread")
                            | ("pushover", "priority")
                            | ("irker", "server_port")
                            | ("zentao", "zentao_product_xid")
                    )
                {
                    properties.insert(field.clone(), Value::String(value.to_string()));
                    continue;
                }
                if !(value.is_string() || value.is_null()) {
                    return Err(error(format!("{field} is invalid")));
                }
                properties.insert(field.clone(), value.clone());
            }
        }
        if slug == super::commands::SLUG {
            super::commands::validate(&properties)?;
        }
        Ok(Changes {
            inherit,
            events,
            properties,
        })
    }
}

pub(super) fn invalid(field: &str, reason: &str) -> WriteError {
    let message = format!("Failed to update integration. {{:{field}=>[\"{reason}\"]}}");
    (StatusCode::BAD_REQUEST, Json(json!({"message":message}))).into()
}

pub(super) async fn validate(app: &App, slug: &str, properties: &mut Value) -> WriteResult<()> {
    if slug == "jira" {
        return super::jira::validate(&app.webhook_remote,properties).await.map_err(|error|{
            match error.to_string().as_str(){
                "missing Jira username"=>invalid("username","can't be blank"),
                "invalid Jira username"=>invalid("username","is invalid"),
                "invalid Jira password"=>invalid("password","can't be blank"),
                "missing Jira API URL"=>bad_request(r#"Failed to update integration. {:api_url=>["must be a valid URL", "can't be blank"]}"#).into(),
                "invalid Jira transition list"=>invalid("jira_issue_transition_id","IDs must be a list of numbers that can be split with , or ;"),
                "invalid jira_issue_prefix"=>invalid("jira_issue_prefix","not valid RE2 syntax"),
                "invalid jira_issue_regex"|"invalid Jira pattern"=>invalid("jira_issue_regex","not valid RE2 syntax"),
                "Jira Cloud does not support personal access tokens"=>invalid("base","For Jira Cloud, the authentication type must be Basic or Jira service account."),
                "invalid api_url"=>invalid("api_url","is blocked: URL is not allowed"),
                _=>invalid("url","is blocked: URL is not allowed"),
            }
        });
    }
    if slug == super::commands::SLUG {
        return Ok(());
    }
    if slug == "irker" {
        return super::irker::validate(properties);
    }
    if delivery::mail::SUPPORTED.contains(&slug) {
        return delivery::mail::validate(slug, properties);
    }
    if tasks::SUPPORTED.contains(&slug) {
        return tasks::validate(slug, properties);
    }
    if slug == "campfire" {
        return delivery::validate_campfire(properties);
    }
    if matches!(slug, "matrix" | "telegram" | "pushover") {
        return delivery::validate_chat(app, slug, properties).await;
    }
    if service::SUPPORTED.contains(&slug) {
        return service::validate(app, slug, properties).await;
    }
    if tracker::is_tracker(slug) {
        return tracker::validate(app, slug, properties).await;
    }
    if wiki::is_link(slug) {
        return wiki::validate(app, slug, properties)
            .await
            .map_err(Into::into);
    }
    for (field, value) in properties
        .as_object()
        .ok_or_else(|| bad_request("Invalid properties"))?
    {
        let text = value.as_str().unwrap_or_default();
        if field == "webhook"
            || (slug == "discord" && field.ends_with("_channel") && !text.is_empty())
        {
            if text.trim().is_empty() {
                return Err(invalid(field, "can't be blank"));
            }
            if slug == "discord"
                && !matches!(
                    text.strip_prefix("https://")
                        .and_then(|v| v.split('/').next()),
                    Some("discord.com" | "canary.discord.com" | "ptb.discord.com")
                )
            {
                return Err(invalid(field, "URL must point to discord.com"));
            }
            app.webhook_remote
                .webhook_url(text)
                .await
                .map_err(|_| invalid(field, "is invalid or disallowed"))?;
        } else if field == "labels_to_be_notified_behavior"
            && !matches!(text, "" | "match_any" | "match_all")
        {
            return Err(invalid(field, "is not included in the list"));
        } else if field == "channel" || field.ends_with("_channel") {
            let mut channels = HashSet::new();
            for name in text.split(',').map(str::trim) {
                channels.insert(name);
                if channels.len() > 10 {
                    return Err(invalid(field, "cannot have more than 10 channels"));
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn supported_integrations_have_an_explicit_public_projection() {
        assert_eq!(CATALOG.len(), 45);
        for (slug, spec) in CATALOG.iter() {
            assert_eq!(
                supported(slug),
                !spec.public.is_empty() || slug == super::super::commands::SLUG,
                "{slug}"
            );
            assert!(
                spec.public.iter().all(|field| field != "webhook"
                    && (slug != "discord" || !field.ends_with("_channel")))
            );
        }
    }
}
