use super::{Setting, catalog, jira, wiki};
use crate::{
    App,
    access::{self, WebError, WebResult, internal},
    v4::{
        self, Project,
        input::{Input, WriteResult},
        parameter_error,
        web_repository::markdown,
    },
    web::escape,
};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::Response,
    routing::post,
};
use regex::Regex;
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::sync::LazyLock;
use uuid::Uuid;

pub(super) const SLUGS: &[&str] = &[
    "bugzilla",
    "clickup",
    "custom-issue-tracker",
    "ewm",
    "jira",
    "linear",
    "phorge",
    "redmine",
    "youtrack",
    "zentao",
];

pub(super) fn is_tracker(slug: &str) -> bool {
    SLUGS.contains(&slug)
}

pub(super) async fn validate(app: &App, slug: &str, properties: &mut Value) -> WriteResult<()> {
    static LINEAR: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^https://linear\.app/[a-z0-9-]{3,32}/?$").unwrap());
    if slug == "phorge"
        && let Some(url) = properties["issues_url"].as_str()
    {
        properties["issues_url"] = Value::String(url.replace("T:id", ":id"));
    }
    let spec = catalog::spec(slug, false, false)?;
    let mut invalid = Vec::new();
    let fields = spec
        .required
        .iter()
        .map(String::as_str)
        .chain((slug == "zentao").then_some("api_url"));
    for key in fields {
        let raw = properties[key].as_str().unwrap_or_default();
        let mut errors = Vec::new();
        if matches!(key, "api_token" | "zentao_product_xid") {
            if raw.trim().is_empty() {
                errors.push("can't be blank");
            }
        } else if key == "api_url" && raw.trim().is_empty() {
            continue;
        } else if raw.trim().is_empty() {
            errors.extend(["can't be blank", "must be a valid URL"]);
        } else if !raw.split_once(':').is_some_and(|(scheme, _)| {
            scheme.eq_ignore_ascii_case("https") || scheme.eq_ignore_ascii_case("http")
        }) {
            errors.push("is blocked: Only allowed schemes are http, https");
        } else if let Some(mut url) = wiki::safe_url(raw)
            && raw
                .split_once(':')
                .is_some_and(|(_, path)| path.starts_with("//"))
        {
            // Path templates may substitute :id, but never change the origin.
            let fixed = key != "issues_url"
                || !raw.contains(":id")
                || wiki::safe_url(&raw.replace(":id", "1"))
                    .is_some_and(|link| link.origin() == url.origin());
            url.set_fragment(None);
            if !fixed
                || (slug != "linear" && app.webhook_remote.webhook_url(url.as_str()).await.is_err())
            {
                errors.push("is blocked: URL is not allowed");
            }
        } else {
            errors.push("is blocked: Hostname or IP address invalid");
        }
        if slug == "linear" && !LINEAR.is_match(raw) {
            errors.push("URL must point to a workspace URL like https://linear.app/example");
        }
        if !errors.is_empty() {
            invalid.push(format!(":{key}=>{errors:?}"));
        }
    }
    if !invalid.is_empty() {
        let message = format!("Failed to update integration. {{{}}}", invalid.join(", "));
        return Err((StatusCode::BAD_REQUEST, Json(json!({"message":message}))).into());
    }
    Ok(())
}

// CE applies the single-tracker rule only to manual project changes. Groups
// can have multiple active trackers, all of which are inherited by children.
pub(super) async fn available(
    db: &mut PgConnection,
    project: Option<Uuid>,
    slug: &str,
) -> WebResult<()> {
    let Some(project) = project else {
        return Ok(());
    };
    let other:bool=sqlx::query_scalar(
      "SELECT EXISTS(SELECT FROM integration_sources($1,NULL) WHERE active AND slug=ANY($2) AND slug<>$3)"
    ).bind(project).bind(SLUGS).bind(slug).fetch_one(db).await.map_err(internal)?;
    if other {
        return Err(v4::bad_request(
            r#"Failed to update integration. {:base=>["Another issue tracker is already in use. Only one issue tracker service can be active at a time"]}"#,
        ));
    }
    Ok(())
}

pub(in crate::v4) struct Tracker {
    pub title: String,
    internal_disabled: bool,
    pub link: String,
    slug: String,
    issues: Option<String>,
    jira: Option<jira::Links>,
    project: i64,
}

pub(in crate::v4) async fn load(app: &App, project: &Project) -> WebResult<Option<Tracker>> {
    let row = sqlx::query_as::<_, Setting>(&format!(
        "SELECT {} FROM integration_sources($1,NULL) i
         WHERE i.active AND i.slug=ANY($2) ORDER BY i.id LIMIT 1",
        Setting::COLUMNS
    ))
    .bind(project.id)
    .bind(SLUGS)
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?;
    let Some(row) = row else { return Ok(None) };
    let props = row.decrypt(&app.ci_key)?;
    let jira = (row.slug == "jira")
        .then(|| jira::Links::new(&props))
        .transpose()
        .map_err(internal)?;
    let (link, issues) = if let Some(links) = jira.as_ref() {
        (links.project.as_str(), None)
    } else if row.slug == "linear" {
        let url = props["workspace_url"].as_str().unwrap_or_default();
        (
            url,
            Some(format!("{}/issue/:id", url.trim_end_matches('/'))),
        )
    } else if row.slug == "zentao" {
        // CE inherits the group web link, but exposes no per-issue URL
        // template. Leave references as text, never use the authenticated API.
        (props["url"].as_str().unwrap_or_default(), None)
    } else {
        (
            props["project_url"].as_str().unwrap_or_default(),
            Some(props["issues_url"].as_str().unwrap_or_default().to_owned()),
        )
    };
    if wiki::safe_url(link).is_none()
        || issues
            .as_deref()
            .is_some_and(|url| wiki::safe_url(url).is_none())
    {
        return Ok(None);
    }
    let spec =
        catalog::spec(&row.slug, false, false).map_err(|_| internal("Missing issue tracker"))?;
    let internal_disabled =
        sqlx::query_scalar("SELECT issues_access_level='disabled' FROM forge_projects WHERE id=$1")
            .bind(project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?;
    Ok(Some(Tracker {
        internal_disabled,
        title: spec.title.clone(),
        link: link.to_owned(),
        slug: row.slug,
        issues,
        jira,
        project: project.api_id,
    }))
}

impl Tracker {
    fn pattern(&self) -> &'static Regex {
        static GENERIC: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"\b[A-Z][A-Z0-9_]*-([0-9]{1,20})\b").unwrap());
        static EXTERNAL: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"(?:\b[A-Z][A-Z0-9_]*-|#)([0-9]{1,20})\b").unwrap());
        static CLICKUP: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"(?:(?:#|CU-)([a-z0-9]+)|[A-Z0-9_]{2,10}-[0-9]+)\b").unwrap()
        });
        static EWM: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"(?i)\b(?:bug|task|work item|workitem|rtcwi|defect)\b\s+([0-9]+)").unwrap()
        });
        static LINEAR: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"\b[A-Z0-9]{1,7}-[0-9]+\b").unwrap());
        static PHORGE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\bT[0-9]+\b").unwrap());
        static YOUTRACK: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"\b[A-Za-z][A-Za-z0-9_]*-[0-9]+\b|#([0-9]{1,20})\b").unwrap()
        });
        match self.slug.as_str() {
            "clickup" => &CLICKUP,
            "ewm" => &EWM,
            "linear" => &LINEAR,
            "phorge" => &PHORGE,
            "youtrack" => &YOUTRACK,
            _ if self.internal_disabled => &EXTERNAL,
            _ => &GENERIC,
        }
    }

    // The parser calls this only for plain text outside links and code.
    // Escape the entire text node because we are returning trusted HTML.
    pub(in crate::v4) fn linkify(&self, text: &str, remaining: &mut usize) -> Option<String> {
        let ordinary = self
            .issues
            .iter()
            .flat_map(|_| self.pattern().captures_iter(text))
            .filter_map(|captures| {
                let whole = captures.get(0)?;
                Some((whole, captures.get(1).unwrap_or(whole).as_str()))
            });
        let jira = self.jira.iter().flat_map(|links| links.references(text));
        let mut result = String::new();
        let mut offset = 0;
        for (whole, id) in ordinary.chain(jira) {
            if *remaining == 0 {
                break;
            }
            let previous = text[..whole.start()].chars().next_back();
            if (self.slug == "phorge" && matches!(previous, Some('@' | '-')))
                || (self.slug == "youtrack"
                    && !whole.as_str().starts_with('#')
                    && previous == Some('-'))
            {
                continue;
            }
            if id.len() > 128 {
                continue;
            }
            let issue = if self.slug == "ewm" {
                whole.as_str()
            } else {
                id
            };
            // Generic GitLab issue references can include a + or +s display
            // suffix. It belongs to the label but not to the tracker identifier.
            let mut end = whole.end();
            if matches!(
                self.slug.as_str(),
                "bugzilla" | "custom-issue-tracker" | "redmine"
            ) || (self.slug == "youtrack" && whole.as_str().starts_with('#'))
            {
                for suffix in ["+s", "+"] {
                    if let Some(rest) = text[end..].strip_prefix(suffix)
                        && !rest.starts_with(|c: char| c.is_alphanumeric() || c == '_')
                    {
                        end += suffix.len();
                        break;
                    }
                }
            }
            let url = if let Some(links) = &self.jira {
                links.issue_url(id)?
            } else {
                self.issues.as_ref()?.replace(":id", id)
            };
            if wiki::safe_url(&url).is_none() {
                continue;
            }
            result.push_str(&escape(&text[offset..whole.start()]));
            result.push_str(&format!(r#"<a title="Issue in {}" class="gfm gfm-issue has-tooltip" data-project="{}" data-external-issue="{}" data-container="body" data-placement="top" data-reference-type="external_issue" href="{}">{}</a>"#,
                escape(&self.title),self.project,escape(issue),escape(&url),escape(&text[whole.start()..end])));
            offset = end;
            *remaining -= 1;
        }
        if offset == 0 {
            return None;
        }
        result.push_str(&escape(&text[offset..]));
        Some(result)
    }
}

pub(super) fn routes() -> Router<App> {
    Router::new().route("/markdown", post(render))
}

#[derive(Deserialize)]
struct Markdown {
    text: Option<String>,
    project: Option<String>,
    #[serde(default, deserialize_with = "crate::v4::boolean")]
    gfm: bool,
}

async fn render(
    State(app): State<App>,
    headers: HeaderMap,
    Input(input): Input<Markdown>,
) -> WriteResult<Response> {
    let actor = access::READ_API_REQUEST
        .scope((), v4::viewer(&app, &headers))
        .await?;
    if actor.is_empty() {
        return Err(WebError(StatusCode::UNAUTHORIZED, "401 Unauthorized").into());
    }
    let Some(text) = input.text else {
        return Err(parameter_error("text is missing").into());
    };
    let project = match input.project {
        Some(path) => Some(v4::find_from(&app, &actor, &path, v4::VISIBLE_PROJECTS).await?),
        None => None,
    };
    let html = if input.gfm {
        markdown::render_gfm(&app, &actor, project.as_ref(), &text).await?
    } else {
        markdown::render(&text)
    };
    let mut response = super::private(json!({"html":html}));
    *response.status_mut() = StatusCode::CREATED;
    Ok(response)
}

#[derive(Deserialize)]
pub(crate) struct ProjectText {
    text: String,
}

// The CE Markdown API requires a token, while public project pages also
// display references for signed-out readers. Keep this renderer scoped to
// the visible project and its active tracker, including after revocation.
pub(crate) async fn preview(
    State(app): State<App>,
    headers: HeaderMap,
    Path(path): Path<String>,
    Json(input): Json<ProjectText>,
) -> WebResult<Response> {
    let actor = access::READ_API_REQUEST
        .scope((), v4::viewer(&app, &headers))
        .await?;
    let project = v4::find_from(&app, &actor, &path, v4::VISIBLE_PROJECTS).await?;
    let Some(tracker) = load(&app, &project).await? else {
        return Ok(super::private(json!({})));
    };
    let html = markdown::render_tracked(&input.text, Some(project.api_id), Some(&tracker));
    Ok(super::private(json!({"html":html})))
}
