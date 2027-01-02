//! Pages use a dedicated listener. User content must never share the GitCrab origin.
use super::{App, Permission, Project, WebResult, bad_request, internal, missing};
use crate::{access, package_policy::Level};
use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{PgConnection, Postgres, Transaction};
use std::{net::SocketAddr, sync::Arc};
use tokio::net::TcpListener;
use url::Url;
use uuid::Uuid;

pub(super) mod graphql;
mod site;
mod web;
pub(super) mod wizard;
mod worker;
pub(crate) use web::{routes as web_routes, show};
pub(super) use worker::enqueue;

#[derive(clap::Args)]
pub(crate) struct Options {
    /// Public Pages base origin on a separate domain.
    #[arg(long,env="FORGE_PAGES_URL",value_parser=crate::container_registry::public_origin,requires="pages_listen")]
    pages_url: Option<Box<Url>>,
    /// Dedicated HTTP listener, normally behind a reverse proxy.
    #[arg(long, env = "FORGE_PAGES_LISTEN", requires = "pages_url")]
    pages_listen: Option<SocketAddr>,
    /// Use a single host with a namespace path instead of wildcard DNS.
    #[arg(long, env = "FORGE_PAGES_NAMESPACE_IN_PATH")]
    pages_namespace_in_path: bool,
    /// An upstream proxy also accepts HTTPS on this Pages origin.
    #[arg(long, env = "FORGE_PAGES_EXTERNAL_HTTPS")]
    pages_external_https: bool,
    /// Set false only to publish all sites, including those in private projects.
    #[arg(long,env="FORGE_PAGES_ACCESS_CONTROL",action=clap::ArgAction::Set,default_value_t=true)]
    pages_access_control: bool,
}
pub(crate) struct Config {
    origin: Url,
    in_path: bool,
    control: bool,
    https: bool,
}

impl Config {
    pub(super) fn domain(&self) -> Option<&str> {
        self.origin.domain()
    }
}

impl Options {
    pub(crate) async fn configure(
        self,
        forge: &Url,
    ) -> anyhow::Result<(Option<Arc<Config>>, Option<TcpListener>)> {
        let (Some(origin), Some(addr)) = (self.pages_url, self.pages_listen) else {
            return Ok((None, None));
        };
        let domain = origin
            .domain()
            .ok_or_else(|| anyhow::anyhow!("Pages requires a separate DNS domain"))?;
        let main = forge.host_str().unwrap_or_default();
        anyhow::ensure!(
            !domain.ends_with('.')
                && main != domain
                && !main.ends_with(&format!(".{domain}"))
                && !domain.ends_with(&format!(".{main}")),
            "Pages and GitCrab require separate domains"
        );
        let sock = TcpListener::bind(addr).await?;
        eprintln!("Pages listening on {}", sock.local_addr()?);
        Ok((
            Some(Arc::new(Config {
                https: self.pages_external_https || origin.scheme() == "https",
                origin: *origin,
                in_path: self.pages_namespace_in_path,
                control: self.pages_access_control,
            })),
            Some(sock),
        ))
    }
}
pub(crate) async fn serve(app: App, socket: Option<TcpListener>) -> anyhow::Result<()> {
    let Some(socket) = socket else {
        return std::future::pending().await;
    };
    let router = Router::new()
        .fallback(get(site::serve))
        .with_state(app.clone());
    tokio::select! {
        result=std::future::IntoFuture::into_future(axum::serve(socket,router))=> result?,
        ()=worker::run(app)=>unreachable!(),
    }
    Ok(())
}

#[derive(sqlx::FromRow)]
struct Site {
    id: Uuid,
    owner: String,
    name: String,
    visibility: String,
    pages_access_level: Level,
    pages_unique_domain_enabled: bool,
    pages_suffix: String,
    pages_https_only: bool,
}
impl Site {
    const COLUMNS: &str = "id,owner,name,visibility,pages_access_level,pages_unique_domain_enabled,pages_suffix,pages_https_only";
    async fn load(db: &mut PgConnection, id: Uuid) -> WebResult<Option<Self>> {
        sqlx::query_as(&format!("SELECT {} FROM forge_projects WHERE id=$1 AND ready AND deletion_marked_at IS NULL AND pages_access_level<>'disabled'",Self::COLUMNS))
            .bind(id).fetch_optional(db).await.map_err(internal)
    }
    fn url(&self, config: &Config) -> WebResult<Url> {
        let mut url = config.origin.clone();
        let domain = config.origin.domain().ok_or_else(missing)?;
        let (namespace, subgroup) = self.owner.split_once('/').unwrap_or((&self.owner, ""));
        let homepage = subgroup.is_empty() && self.name == format!("{namespace}.{domain}");
        let mut path = if subgroup.is_empty() {
            self.name.clone()
        } else {
            format!("{subgroup}/{}", self.name)
        };
        let mut label = namespace.to_owned();
        if homepage {
            path.clear();
        } else if self.pages_unique_domain_enabled {
            let slug = crate::ci::ref_slug(&self.name);
            let name = slug.get(..50).unwrap_or(&slug);
            label = format!("{}-{}", name.trim_end_matches('-'), self.pages_suffix);
            path.clear();
        }
        if config.in_path {
            url.set_path(&format!("{label}/{path}"));
        } else {
            url.set_host(Some(&format!("{label}.{domain}")))
                .map_err(internal)?;
            url.set_path(&path);
        }
        Ok(url)
    }
    fn private(&self, config: &Config) -> bool {
        config.control
            && !(self.pages_access_level == Level::Public
                || self.pages_access_level == Level::Enabled && self.visibility == "public")
    }
}

pub(super) async fn runner_variables(
    app: &App,
    db: &mut PgConnection,
    id: Uuid,
    vars: &mut Vec<Value>,
) -> WebResult<()> {
    if let Some(config) = app.pages.as_deref()
        && let Some(site) = Site::load(db, id).await?
    {
        let url = site.url(config)?;
        for (key, value) in [
            (
                "CI_PAGES_DOMAIN",
                config.origin.domain().unwrap_or_default(),
            ),
            ("CI_PAGES_HOSTNAME", url.host_str().unwrap_or_default()),
            ("CI_PAGES_URL", url.as_str().trim_end_matches('/')),
        ] {
            vars.push(json!({"key":key,"value":value,"public":true,"masked":false,"internal":true,"raw":true}));
        }
    }
    Ok(())
}

pub(super) fn routes() -> Router<App> {
    Router::new().route(
        "/projects/{id}/pages",
        get(settings).patch(update).delete(remove),
    )
}
struct Authorized<'a> {
    cfg: &'a Config,
    actor: String,
    project: Project,
    site: Site,
    tx: Transaction<'static, Postgres>,
}
async fn authorize<'a>(app: &'a App, headers: &HeaderMap, id: &str) -> WebResult<Authorized<'a>> {
    let cfg = app.pages.as_deref().ok_or_else(missing)?;
    let (actor, digest) = access::authenticated_v4(&app.db, headers).await?;
    let project = super::find(app, &actor, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let permission = crate::push_access::lock_membership(
        &mut tx,
        project.id,
        &actor,
        Permission::from_role(&project.role)?,
    )
    .await?;
    if permission < Permission::Maintain {
        return Err(super::issues::forbidden());
    }
    access::lock_token(&mut tx, &actor, &digest).await?;
    sqlx::query("SELECT id FROM forge_projects WHERE id=$1 FOR NO KEY UPDATE")
        .bind(project.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let site = Site::load(&mut tx, project.id).await?.ok_or_else(missing)?;
    Ok(Authorized {
        cfg,
        actor,
        project,
        site,
        tx,
    })
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Settings {
    pages_unique_domain_enabled: Option<bool>,
    pages_https_only: Option<bool>,
    pages_primary_domain: Option<String>,
}
impl Authorized<'_> {
    async fn response(mut self) -> WebResult<Json<Value>> {
        let url = self.site.url(self.cfg)?;
        let url = url.as_str().trim_end_matches('/');
        let deployments:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('created_at',created_at,'url',$2::text,'path_prefix',NULL,'root_directory',root_directory) FROM pages_deployments WHERE project_id=$1 AND status='active'")
            .bind(self.project.api_id).bind(url).fetch_all(&mut *self.tx).await.map_err(internal)?;
        self.tx.commit().await.map_err(internal)?;
        Ok(Json(
            json!({"url":url,"is_unique_domain_enabled":self.site.pages_unique_domain_enabled,"force_https":self.cfg.https && self.site.pages_https_only,"pages_primary_domain":null,"deployments":deployments}),
        ))
    }
    async fn change(&mut self, settings: Settings, regenerate: bool) -> WebResult<()> {
        if settings.pages_primary_domain.is_some() {
            return Err(bad_request(
                "The assigned Pages domains do not contain this primary domain.",
            ));
        }
        if regenerate && !self.site.pages_unique_domain_enabled {
            return Err(super::issues::forbidden());
        }
        self.site=sqlx::query_as(&format!("UPDATE forge_projects SET pages_unique_domain_enabled=coalesce($2,pages_unique_domain_enabled),pages_https_only=coalesce($3,pages_https_only),pages_suffix=CASE WHEN $4 THEN left(replace(gen_random_uuid()::text,'-',''),12) ELSE pages_suffix END WHERE id=$1 RETURNING {}",Site::COLUMNS))
            .bind(self.site.id).bind(settings.pages_unique_domain_enabled).bind(settings.pages_https_only).bind(regenerate)
            .fetch_one(&mut *self.tx).await.map_err(internal)?;
        Ok(())
    }
    async fn unpublish(&mut self) -> WebResult<()> {
        sqlx::query("DELETE FROM pages_deployments WHERE project_id=$1")
            .bind(self.project.api_id)
            .execute(&mut *self.tx)
            .await
            .map_err(internal)?;
        sqlx::query("DELETE FROM pages_sessions WHERE project_id=$1")
            .bind(self.site.id)
            .execute(&mut *self.tx)
            .await
            .map_err(internal)?;
        Ok(())
    }
}
async fn settings(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<Json<Value>> {
    authorize(&app, &headers, &id).await?.response().await
}
async fn update(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
    super::input::Input(input): super::input::Input<Settings>,
) -> WebResult<Json<Value>> {
    let mut auth = authorize(&app, &headers, &id).await?;
    auth.change(input, false).await?;
    auth.response().await
}
async fn remove(
    State(app): State<App>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> WebResult<StatusCode> {
    let mut auth = authorize(&app, &headers, &id).await?;
    auth.unpublish().await?;
    auth.tx.commit().await.map_err(internal)?;
    Ok(StatusCode::NO_CONTENT)
}
