use super::*;
use crate::sessions::{browser_session_digest, redirect_to_login};
use axum::{
    extract::{OriginalUri, Query},
    http::uri::Authority,
};
use sha2::{Digest, Sha256};

fn redirect(url: &str) -> Response {
    (
        StatusCode::FOUND,
        [
            (header::LOCATION, url),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::REFERRER_POLICY, "no-referrer"),
        ],
    )
        .into_response()
}

// Match the longest canonical site prefix on the configured host, never a path
// or authority supplied by a project. A nested site may shadow a namespace home.
async fn resolve(
    db: &mut PgConnection,
    cfg: &Config,
    headers: &HeaderMap,
    path: &str,
) -> WebResult<(Site, Url, String)> {
    let authority = headers
        .get(header::HOST)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.parse::<Authority>().ok())
        .ok_or_else(missing)?;
    let host = authority.host().to_ascii_lowercase();
    let domain = cfg.origin.domain().ok_or_else(missing)?;
    let label = if cfg.in_path {
        if host != domain {
            return Err(missing());
        }
        path.trim_start_matches('/')
            .split('/')
            .next()
            .unwrap_or_default()
    } else {
        host.strip_suffix(&format!(".{domain}"))
            .ok_or_else(missing)?
    };
    if label.is_empty() || label.contains('.') || authority.as_str().contains('@') {
        return Err(missing());
    }
    let suffix = label.rsplit_once('-').map(|(_, x)| x);
    let sites = sqlx::query_as::<_, Site>(&format!(
        "SELECT {} FROM forge_projects p
        WHERE p.ready AND p.deletion_marked_at IS NULL AND p.pages_access_level<>'disabled'
        AND (split_part(p.owner,'/',1)=$1 OR p.pages_suffix=$2)
        AND EXISTS(SELECT FROM pages_deployments d WHERE d.project_id=p.api_id AND d.status='active')
        ORDER BY p.pages_suffix=$2 DESC NULLS LAST,length(owner||'/'||name) DESC FOR SHARE",
        Site::COLUMNS
    ))
    .bind(label)
    .bind(suffix)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    let mut matched = None;
    let mut longest = 0;
    for site in sites {
        let url = site.url(cfg)?;
        if url.host_str() != Some(host.as_str()) {
            continue;
        }
        let prefix = url.path().trim_end_matches('/');
        if let Some(tail) = path.strip_prefix(prefix)
            && (tail.is_empty() || tail.starts_with('/'))
            && (matched.is_none() || prefix.len() > longest)
        {
            // The namespace cannot shadow a generated host, even with a longer path.
            if site.pages_unique_domain_enabled && suffix == Some(site.pages_suffix.as_str()) {
                return Ok((site, url, tail.to_owned()));
            }
            longest = prefix.len();
            matched = Some((site, url, tail.to_owned()));
        }
    }
    matched.ok_or_else(missing)
}

async fn permitted(db: &mut PgConnection, project: Uuid, actor: &str) -> WebResult<bool> {
    sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_membership WHERE id=$1 AND actor=$2)")
        .bind(project)
        .bind(actor)
        .fetch_one(db)
        .await
        .map_err(internal)
}

#[derive(Deserialize)]
pub(super) struct Login {
    path: String,
}

pub(super) async fn login(
    State(app): State<App>,
    Path(project): Path<Uuid>,
    Query(login): Query<Login>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    let cfg = app.pages.as_deref().ok_or_else(missing)?;
    let Some(session) = browser_session_digest(&headers) else {
        return Ok(redirect_to_login(&app, &uri));
    };
    let actor = access::identify_v4(&app.db, &headers).await?;
    let mut db = app.db.acquire().await.map_err(internal)?;
    let site = Site::load(&mut db, project).await?.ok_or_else(missing)?;
    if !site.private(cfg) || !permitted(&mut db, project, &actor).await? {
        return Err(missing());
    }
    let path = login.path.trim_matches('/');
    if !path.is_empty() && !worker::safe_path(path) {
        return Err(missing());
    }
    let mut url = site.url(cfg)?;
    if cfg.https {
        url.set_scheme("https").map_err(|_| missing())?;
    }
    url.set_path(&format!(
        "{}/{}",
        url.path().trim_end_matches('/'),
        login.path.trim_start_matches('/')
    ));
    let (ticket, digest) = access::random_credential("");
    sqlx::query("INSERT INTO pages_sessions(digest,project_id,session_digest,ticket,expires_at) VALUES($1,$2,$3,true,now()+interval '60 seconds')")
        .bind(digest.as_slice()).bind(project).bind(session.as_slice()).execute(&mut *db).await.map_err(internal)?;
    url.query_pairs_mut().append_pair("__pages_ticket", &ticket);
    Ok(redirect(url.as_str()))
}

async fn exchange(
    db: &mut PgConnection,
    id: Uuid,
    ticket: &str,
    url: &Url,
    path: &str,
) -> WebResult<Response> {
    let (secret, digest) = access::random_credential("");
    let n = sqlx::query(
        "UPDATE pages_sessions g SET digest=$1,ticket=false,expires_at=now()+interval '1 hour'
        FROM browser_sessions s JOIN accounts a USING(username)
        WHERE g.digest=$2 AND g.project_id=$3 AND g.ticket AND g.expires_at>now()
        AND s.digest=g.session_digest AND s.expires_at>now() AND NOT a.blocked
        AND (a.login_locked_until IS NULL OR a.login_locked_until<=now())",
    )
    .bind(digest.as_slice())
    .bind(Sha256::digest(ticket.as_bytes()).as_slice())
    .bind(id)
    .execute(db)
    .await
    .map_err(internal)?
    .rows_affected();
    if n != 1 {
        return Err(missing());
    }
    let secure = if url.scheme() == "https" {
        "; Secure"
    } else {
        ""
    };
    let cookie = format!(
        "pages_{id}={secret}; HttpOnly; SameSite=Lax; Path={}; Max-Age=3600{secure}",
        url.path()
    );
    let mut target = url.clone();
    target.set_path(path);
    let mut response = redirect(target.as_str());
    response
        .headers_mut()
        .insert(header::SET_COOKIE, cookie.parse().map_err(internal)?);
    Ok(response)
}

async fn session_user(
    db: &mut PgConnection,
    id: Uuid,
    headers: &HeaderMap,
) -> WebResult<Option<String>> {
    let key = format!("pages_{id}=");
    let Some(cookie) = headers
        .get(header::COOKIE)
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.split(';').find_map(|s| s.trim().strip_prefix(&key)))
    else {
        return Ok(None);
    };
    sqlx::query_scalar("SELECT s.username FROM pages_sessions g JOIN browser_sessions s ON s.digest=g.session_digest
        JOIN accounts a ON a.username=s.username
        WHERE NOT a.blocked AND (a.login_locked_until IS NULL OR a.login_locked_until<=now())
        AND g.project_id=$1 AND g.digest=$2 AND NOT g.ticket AND g.expires_at>now() AND s.expires_at>now()")
        .bind(id).bind(Sha256::digest(cookie.as_bytes()).as_slice()).fetch_optional(db).await.map_err(internal)
}

pub(super) async fn serve(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> WebResult<Response> {
    match content(app,uri,headers).await {
        Err(err) if err.0 == StatusCode::NOT_FOUND => Ok((
            StatusCode::NOT_FOUND,
            [(header::CACHE_CONTROL,"private, no-store")],
            axum::response::Html("<!doctype html><title>404 | GitCrab Pages</title><h1>404</h1><p>The page you are looking for could not be found.</p>"),
        ).into_response()),
        result=>result,
    }
}

async fn content(app: App, uri: axum::http::Uri, headers: HeaderMap) -> WebResult<Response> {
    let cfg = app.pages.as_deref().ok_or_else(missing)?;
    let path = percent_encoding::percent_decode_str(uri.path())
        .decode_utf8()
        .map_err(|_| missing())?;
    if path.len() > 2048
        || path.contains("//")
        || (path != "/" && !worker::safe_path(path.trim_matches('/')))
    {
        return Err(missing());
    }
    let actor = if headers.contains_key(header::AUTHORIZATION) {
        let Some(value) = headers
            .get(header::AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
        else {
            return Err(missing());
        };
        if !value.starts_with("Bearer ") || headers.contains_key("private-token") {
            return Err(missing());
        }
        Some(
            access::READ_API_REQUEST
                .scope((), access::identify_v4(&app.db, &headers))
                .await?,
        )
    } else {
        None
    };
    let mut tx = app.db.begin().await.map_err(internal)?;
    let (site, mut url, tail) = resolve(&mut tx, cfg, &headers, &path).await?;
    // A proxy serving both protocols must overwrite this header on its private listener.
    if cfg.https
        && url.scheme() == "http"
        && headers
            .get("x-forwarded-proto")
            .is_some_and(|x| x == "https")
    {
        url.set_scheme("https").map_err(|_| missing())?;
    }
    if cfg.https && site.pages_https_only && url.scheme() == "http" {
        let mut secure = url.clone();
        secure.set_scheme("https").map_err(|_| missing())?;
        secure.set_path(&path);
        secure.set_query(uri.query());
        return Ok(redirect(secure.as_str()));
    }
    if site.private(cfg) {
        if let Some(ticket) = uri.query().and_then(|q| q.strip_prefix("__pages_ticket=")) {
            let response = exchange(&mut tx, site.id, ticket, &url, &path).await?;
            tx.commit().await.map_err(internal)?;
            return Ok(response);
        }
        let actor = match actor {
            Some(actor) => Some(actor),
            None => session_user(&mut tx, site.id, &headers).await?,
        };
        let Some(actor) = actor else {
            let mut login = app
                .origin
                .join(&format!("-/pages/auth/{}", site.id))
                .map_err(internal)?;
            login.query_pairs_mut().append_pair("path", &tail);
            return Ok(redirect(login.as_str()));
        };
        if !permitted(&mut tx, site.id, &actor).await? {
            return Err(missing());
        }
    }
    let file = tail.trim_start_matches('/');
    let index = if file.is_empty() || file.ends_with('/') {
        format!("{file}index.html")
    } else {
        file.to_owned()
    };
    let paths = [
        index,
        format!("{file}.html"),
        format!("{file}/index.html"),
        "404.html".to_owned(),
    ];
    let record: Option<(String, Vec<u8>, i32)> = sqlx::query_as(
        "SELECT f.path,f.data,array_position($2::text[],f.path)
        FROM pages_files f JOIN pages_deployments d ON d.id=f.deployment_id
        JOIN forge_projects p ON p.api_id=d.project_id WHERE p.id=$1 AND d.status='active'
        AND f.path=ANY($2) ORDER BY 3 LIMIT 1",
    )
    .bind(site.id)
    .bind(&paths[..])
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let (file, data, rank) = record.ok_or_else(missing)?;
    if tail.is_empty() || rank == 3 {
        let mut canonical = url.clone();
        canonical.set_path(&format!("{path}/"));
        canonical.set_query(uri.query());
        return Ok(redirect(canonical.as_str()));
    }
    let status = if rank == 4 {
        StatusCode::NOT_FOUND
    } else {
        StatusCode::OK
    };
    let mut mime = mime_guess::from_path(&file)
        .first_or_octet_stream()
        .to_string();
    if mime.starts_with("text/") {
        mime.push_str("; charset=utf-8")
    }
    Ok((
        status,
        [
            (header::CONTENT_TYPE, mime.as_str()),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::REFERRER_POLICY, "no-referrer"),
        ],
        data,
    )
        .into_response())
}
