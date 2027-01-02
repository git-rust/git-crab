use super::*;
use crate::{
    sessions::{browser_session_digest, page_locale, redirect_to_login, same_origin},
    v4::web_repository::stock_shell,
    web::{escape, stock_settings::SPRITE},
};
use axum::{
    Form,
    extract::{DefaultBodyLimit, OriginalUri},
    response::Redirect,
};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use sha2_hmac::Sha256;

const ROOT: &str = "/{owner}/{project}/-/pages";
pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route(ROOT, get(show).post(change))
        .route("/{owner}/{project}/-/pages/new", get(show))
        .route("/-/pages/auth/{project}", get(site::login))
        .layer(DefaultBodyLimit::max(16 * 1024))
}

fn mac(key: [u8; 32], id: Uuid) -> Hmac<Sha256> {
    let mut mac = Hmac::new_from_slice(&key).expect("session digest");
    mac.update(b"forge/pages/v1");
    mac.update(id.as_bytes());
    mac
}

pub(crate) async fn show(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let Some(session) = browser_session_digest(&headers) else {
        return Ok(redirect_to_login(&app, &uri));
    };
    let mut auth = authorize(&app, &headers, &format!("{owner}/{name}"))
        .await
        .map_err(|e| {
            if e.0 == StatusCode::FORBIDDEN {
                missing()
            } else {
                e
            }
        })?;

    // CE shows the setup wizard before a project's first Pages pipeline,
    // a waiting page while it runs, and the deployments app afterwards.
    let (deployed, running): (bool, bool) = sqlx::query_as(
        "SELECT EXISTS(SELECT FROM pages_deployments WHERE project_id=$1
            AND (status='active' OR (status='stopped' AND delete_at>now()))),
          EXISTS(SELECT FROM pages_deployments WHERE project_id=$1 AND status='pending')
          OR EXISTS(SELECT FROM ci_jobs j JOIN ci_pipelines p ON p.id=j.pipeline_id
            WHERE p.project_id=$2 AND j.pages_publish IS NOT NULL
              AND j.status IN ('created','pending','running'))",
    )
    .bind(auth.project.api_id)
    .bind(auth.site.id)
    .fetch_one(&mut *auth.tx)
    .await
    .map_err(internal)?;
    auth.tx.commit().await.map_err(internal)?;
    let path = escape(&format!("{}/{}", auth.site.owner, auth.site.name));
    let token = URL_SAFE_NO_PAD.encode(mac(session, auth.site.id).finalize().into_bytes());
    let (id, script, body) = if uri.path().ends_with("/pages/new") || (!deployed && !running) {
        (
            "projects:pages:new",
            "pages.projects.pages.new",
            format!(
                include_str!("../../../web/pages/new.html"),
                path = path,
                branch = escape(&auth.project.default_branch)
            ),
        )
    } else if running && !deployed {
        (
            "projects:pages:show",
            "pages.projects.pages.show",
            format!(include_str!("../../../web/pages/waiting.html"), path = path),
        )
    } else {
        let url = escape(auth.site.url(auth.cfg)?.as_str().trim_end_matches('/'));
        let checked = |selected| if selected { " checked" } else { "" };
        let unique = auth.site.pages_unique_domain_enabled;
        let access = if auth.site.private(auth.cfg) {
            format!(include_str!("../../../web/pages/access.html"), path = path)
        } else {
            String::new()
        };
        let regenerate = if unique {
            format!(
                include_str!("../../../web/pages/regenerate.html"),
                path = path,
                token = token
            )
        } else {
            String::new()
        };
        let content = format!(
            include_str!("../../../web/pages/show.html"),
            path = path,
            token = token,
            url = url,
            access = access,
            regenerate = regenerate,
            sprite = SPRITE,
            unique = checked(unique),
            https = if auth.cfg.https {
                checked(auth.site.pages_https_only)
            } else {
                " disabled"
            },
        );
        ("projects:pages:show", "pages.projects.pages.show", content)
    };
    stock_shell::render(
        &app,
        &auth.project,
        &auth.actor,
        stock_shell::Page {
            lang: page_locale(&headers),
            active: "pages",
            body: &body,
            assets: &stock_shell::scripts(&["pages.projects.pages", script]),
            id,
            type_id: "",
            title: "Pages",
            reference: None,
            globals: None,
        },
    )
    .await
}

#[derive(Deserialize)]
struct Changes {
    authenticity_token: String,
    action: String,
    deployment: Option<i64>,
    unique: Option<bool>,
    https: Option<bool>,
}

async fn change(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Form(input): Form<Changes>,
) -> WebResult<Response> {
    let session = browser_session_digest(&headers)
        .filter(|_| same_origin(&app, &headers))
        .ok_or_else(super::super::issues::forbidden)?;
    let mut auth = authorize(&app, &headers, &format!("{owner}/{name}")).await?;
    if !URL_SAFE_NO_PAD
        .decode(input.authenticity_token)
        .is_ok_and(|bytes| mac(session, auth.site.id).verify_slice(&bytes).is_ok())
    {
        return Err(access::WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Invalid authenticity token.",
        ));
    }
    super::super::lifecycle::writable(&mut auth.tx, auth.site.id).await?;
    match input.action.as_str() {
        "save" => {
            auth.change(
                Settings {
                    pages_unique_domain_enabled: Some(input.unique.unwrap_or(false)),
                    pages_https_only: Some(input.https.unwrap_or(false)),
                    ..Default::default()
                },
                false,
            )
            .await?
        }
        "regenerate" => auth.change(Settings::default(), true).await?,
        "remove" => auth.unpublish().await?,
        "stop" | "restore" => {
            auth.transition(
                input.deployment.ok_or_else(missing)?,
                input.action == "restore",
            )
            .await?
        }
        _ => return Err(bad_request("Unknown Pages operation")),
    }
    auth.tx.commit().await.map_err(internal)?;
    let tab = if matches!(input.action.as_str(), "save" | "regenerate") {
        "#domains-settings"
    } else {
        ""
    };
    Ok(Redirect::to(&format!(
        "/{}/{}/-/pages{tab}",
        auth.site.owner, auth.site.name
    ))
    .into_response())
}

impl Authorized<'_> {
    pub(super) async fn transition(&mut self, deployment: i64, restore: bool) -> WebResult<()> {
        let active: bool = sqlx::query_scalar(
            "SELECT status='active' FROM pages_deployments WHERE id=$1 AND project_id=$2
            AND (status='active' OR (status='stopped' AND delete_at>now())) FOR UPDATE",
        )
        .bind(deployment)
        .bind(self.project.api_id)
        .fetch_optional(&mut *self.tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
        if active != restore {
            worker::stop(&mut self.tx, self.site.id)
                .await
                .map_err(internal)?;
            if restore {
                sqlx::query(
                    "UPDATE pages_deployments SET status='active',updated_at=now(),delete_at=NULL WHERE id=$1",
                )
                .bind(deployment)
                .execute(&mut *self.tx)
                .await
                .map_err(internal)?;
            }
        }
        Ok(())
    }
}
