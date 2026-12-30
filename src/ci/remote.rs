use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, VecDeque},
    hash::{Hash, Hasher},
    io::Write,
    net::IpAddr,
    path::{Path, PathBuf},
    process::Stdio,
    sync::{Arc, Mutex, MutexGuard},
    time::Duration,
};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore, time::Instant};
use url::{Host, Origin, Url};
use yaml_serde::Value;

const HEADER_LIMIT: usize = 32 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(8);
const REDIRECTS: usize = 3;
const CACHE_ENTRIES: usize = 64;
const WEBHOOK_RESPONSE_BODY_LIMIT: usize = 8 * 1024;
const WEBHOOK_RESPONSE_HEADER_LIMIT: usize = 1024;

pub(crate) struct WebhookResponse {
    pub(crate) status: u16,
    pub(crate) headers: BTreeMap<String, String>,
    pub(crate) body: String,
}

enum WebhookMethod<'a> {
    Head,
    Get,
    Document,
    Post(&'a [u8]),
    Put(&'a [u8]),
}

#[derive(Clone)]
pub(crate) struct Fetch {
    local_origins: Vec<Origin>,
    ca_file: Option<PathBuf>,
    slots: Arc<Semaphore>,
    cache: Arc<Mutex<Cache>>,
}

impl Fetch {
    pub(crate) fn new(local_origins: &str, ca_file: Option<PathBuf>) -> Result<Self> {
        let local_origins = local_origins
            .split(',')
            .map(str::trim)
            .filter(|origin| !origin.is_empty())
            .map(|origin| {
                crate::v4::public_origin(origin)
                    .map(|url| url.origin())
                    .map_err(anyhow::Error::msg)
            })
            .collect::<Result<_>>()
            .context("invalid CI remote include local origin")?;
        ensure!(
            ca_file.as_ref().is_none_or(|path| path.is_file()),
            "CI remote include CA bundle is not a file"
        );
        Ok(Self {
            local_origins,
            ca_file,
            slots: Arc::new(Semaphore::new(8)),
            cache: Arc::default(),
        })
    }

    fn lock_cache(&self) -> Result<MutexGuard<'_, Cache>> {
        self.cache
            .lock()
            .map_err(|_| anyhow::anyhow!("remote include cache lock poisoned"))
    }

    pub(super) async fn download(&self, source: &Source, deadline: Instant) -> Result<Vec<u8>> {
        let cached = match source.cache {
            Some(policy) => self.lock_cache()?.get(policy.key, Instant::now()),
            None => None,
        };
        let result = if let Some(bytes) = cached {
            ensure!(
                Instant::now() < deadline,
                "remote include exceeded the config fetch deadline"
            );
            bytes
        } else {
            let bytes = tokio::time::timeout_at(
                deadline,
                self.follow(source.url.clone(), super::composition::FILE_LIMIT),
            )
            .await
            .context("remote include exceeded the config fetch deadline")?
            .with_context(|| format!("Remote file `{}` could not be fetched", source.label()))?;
            if let Some(policy) = source.cache {
                self.lock_cache()?.store(policy, bytes, Instant::now())
            } else {
                bytes
            }
        };
        if let Some(expected) = &source.integrity {
            ensure!(
                Sha256::digest(&result).as_slice() == expected,
                "Remote file `{}` failed integrity check!",
                source.label()
            );
        }
        ensure!(
            result.iter().any(|byte| !byte.is_ascii_whitespace()),
            "Included file `{}` is empty or does not exist!",
            source.label()
        );
        Ok(result)
    }

    pub(crate) async fn webhook_url(&self, raw: &str) -> Result<Url> {
        ensure!(!raw.chars().any(char::is_control), "invalid webhook URL");
        let url = Url::parse(raw).context("invalid webhook URL")?;
        validate(&url)?;
        ensure!(url.fragment().is_none(), "webhook URL contains a fragment");
        self.pin(&url).await?;
        Ok(url)
    }

    pub(crate) async fn post_webhook(
        &self,
        url: Url,
        headers: &[(impl AsRef<str>, String)],
        body: &[u8],
        verify_tls: bool,
    ) -> Result<WebhookResponse> {
        self.webhook_request(url, headers, WebhookMethod::Post(body), verify_tls)
            .await
    }

    pub(crate) async fn head_webhook(&self, url: Url) -> Result<WebhookResponse> {
        self.webhook_request(url, &[] as &[(&str, String)], WebhookMethod::Head, true)
            .await
    }

    pub(crate) async fn get_webhook(
        &self,
        url: Url,
        headers: &[(impl AsRef<str>, String)],
        verify_tls: bool,
    ) -> Result<WebhookResponse> {
        self.webhook_request(url, headers, WebhookMethod::Get, verify_tls)
            .await
    }

    // Webhook previews may be truncated for display. A client making a
    // decision from a JSON document must receive the entire document.
    pub(crate) async fn get_webhook_json(
        &self,
        url: Url,
        headers: &[(&str, String)],
    ) -> Result<serde_json::Value> {
        let response = self
            .webhook_request(url, headers, WebhookMethod::Document, true)
            .await?;
        ensure!(
            (200..300).contains(&response.status),
            "integration returned HTTP {}",
            response.status
        );
        serde_json::from_str(&response.body)
            .map_err(|_| anyhow::anyhow!("invalid integration JSON"))
    }

    pub(crate) async fn put_webhook(
        &self,
        url: Url,
        headers: &[(impl AsRef<str>, String)],
        body: &[u8],
    ) -> Result<WebhookResponse> {
        self.webhook_request(url, headers, WebhookMethod::Put(body), true)
            .await
    }

    async fn webhook_request(
        &self,
        url: Url,
        headers: &[(impl AsRef<str>, String)],
        method: WebhookMethod<'_>,
        verify_tls: bool,
    ) -> Result<WebhookResponse> {
        let _slot = self.slots.acquire().await?;
        validate(&url)?;
        let resolve = self.pin(&url).await?;
        // Pass the URL and headers through a mode-0600 temporary file. The
        // endpoint query string and token stay out of the child process argv.
        let mut config = tempfile::NamedTempFile::new()?;
        writeln!(config, "url = {}", serde_json::to_string(url.as_str())?)?;
        for (name, value) in headers {
            ensure!(
                !value.chars().any(char::is_control),
                "invalid webhook header"
            );
            let line = format!("{}: {value}", name.as_ref());
            writeln!(config, "header = {}", serde_json::to_string(&line)?)?;
        }
        let mut command = Command::new("curl");
        command
            .env_clear()
            .kill_on_drop(true)
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        command
            .args([
                "--disable",
                "--silent",
                "--noproxy",
                "*",
                "--proto",
                "=http,https",
                "--http1.1",
                "--connect-timeout",
                "3",
                "--max-time",
                "10",
                "--include",
                "--globoff",
                "--config",
            ])
            .arg(config.path());
        command.stdin(Stdio::null());
        match method {
            WebhookMethod::Head => {
                command.arg("--head");
            }
            WebhookMethod::Get | WebhookMethod::Document => {}
            WebhookMethod::Post(bytes) | WebhookMethod::Put(bytes) => {
                if matches!(method, WebhookMethod::Put(_)) {
                    command.args(["--request", "PUT"]);
                }
                let mut body_file = tempfile::tempfile()?;
                body_file.write_all(bytes)?;
                std::io::Seek::rewind(&mut body_file)?;
                command
                    .stdin(Stdio::from(body_file))
                    .args(["--data-binary", "@-"]);
            }
        }
        if let Some(resolve) = resolve {
            command.arg("--resolve").arg(resolve);
        }
        if !verify_tls {
            command.arg("--insecure");
        }
        let mut child = command.spawn()?;
        let mut stdout = child.stdout.take().context("missing curl output")?;
        let mut bytes = Vec::new();
        let complete = matches!(method, WebhookMethod::Document);
        let limit = if complete {
            1024 * 1024
        } else {
            WEBHOOK_RESPONSE_BODY_LIMIT
        };
        (&mut stdout)
            .take((HEADER_LIMIT + limit + 5) as u64)
            .read_to_end(&mut bytes)
            .await?;
        // Drain the rest within curl's existing timeout without saving it.
        tokio::io::copy(&mut stdout, &mut tokio::io::sink()).await?;
        ensure!(child.wait().await?.success(), "webhook connection failed");
        let response = Response::parse(&bytes)?;
        let mut headers = BTreeMap::<String, String>::new();
        let response_headers = response_text(response.headers);
        for (name, value) in response_headers
            .lines()
            .filter_map(|line| line.split_once(':'))
            .take(50)
        {
            let mut name = name.to_ascii_lowercase().into_bytes();
            for part in name.split_mut(|byte| *byte == b'-') {
                if let Some(first) = part.first_mut() {
                    first.make_ascii_uppercase();
                }
            }
            let name = String::from_utf8(name)?;
            let entry = headers.entry(name).or_default();
            if !entry.is_empty() {
                entry.push_str(", ");
            }
            entry.push_str(value.trim());
            truncate_utf8(entry, WEBHOOK_RESPONSE_HEADER_LIMIT);
        }
        let body = if complete {
            ensure!(
                response.body.len() <= limit,
                "integration response too large"
            );
            std::str::from_utf8(response.body)?.to_owned()
        } else {
            let mut text = response_text(response.body);
            truncate_utf8(&mut text, limit);
            text
        };
        Ok(WebhookResponse {
            status: response.code,
            headers,
            body,
        })
    }

    async fn follow(&self, mut url: Url, limit: usize) -> Result<Vec<u8>> {
        let _slot = self.slots.acquire().await?;
        for attempt in 0..=REDIRECTS {
            validate(&url)?;
            let resolve = self.pin(&url).await?;
            let bytes = request(
                &url,
                resolve.as_deref(),
                limit,
                self.ca_file.as_deref(),
                None,
                "GET",
            )
            .await?;
            let response = Response::parse(&bytes)?;
            match response.code {
                200..=299 => {
                    ensure!(
                        response.body.len() <= limit,
                        "remote YAML exceeds the file size limit"
                    );
                    return Ok(response.body.to_vec());
                }
                301 | 302 | 303 | 307 | 308 => {
                    ensure!(attempt < REDIRECTS, "too many remote include redirects");
                    let location = response.location.context("redirect has no location")?;
                    url = url
                        .join(location)
                        .map_err(|_| anyhow::anyhow!("invalid redirect location"))?;
                    url.set_fragment(None);
                }
                other => bail!("HTTP code `{other}`"),
            }
        }
        unreachable!()
    }

    async fn pin(&self, url: &Url) -> Result<Option<String>> {
        let allow_local = self.local_origins.contains(&url.origin());
        let port = url
            .port_or_known_default()
            .context("missing remote include port")?;
        let resolve = match url.host().context("missing remote include host")? {
            Host::Domain(host) => {
                ensure!(
                    !host
                        .trim_end_matches('.')
                        .eq_ignore_ascii_case("metadata.google.internal"),
                    "blocked remote include hostname"
                );
                let addresses =
                    tokio::time::timeout(REQUEST_TIMEOUT, tokio::net::lookup_host((host, port)))
                        .await
                        .context("remote include DNS lookup timed out")?
                        .context("remote include DNS lookup failed")?;
                let mut addresses = addresses.map(|addr| addr.ip()).collect::<Vec<_>>();
                addresses.sort_unstable();
                addresses.dedup();
                ensure!(
                    !addresses.is_empty(),
                    "remote include host has no addresses"
                );
                ensure!(
                    addresses
                        .iter()
                        .all(|&address| allowed(address, allow_local)),
                    "blocked remote include address"
                );
                let addresses = addresses
                    .into_iter()
                    .map(|address| match address {
                        IpAddr::V4(ip) => ip.to_string(),
                        IpAddr::V6(ip) => format!("[{ip}]"),
                    })
                    .collect::<Vec<_>>()
                    .join(",");
                Some(format!("{host}:{port}:{addresses}"))
            }
            Host::Ipv4(ip) => {
                ensure!(
                    allowed(ip.into(), allow_local),
                    "blocked remote include address"
                );
                None
            }
            Host::Ipv6(ip) => {
                ensure!(
                    allowed(ip.into(), allow_local),
                    "blocked remote include address"
                );
                None
            }
        };
        Ok(resolve)
    }
}

#[derive(Default)]
struct Cache(VecDeque<CachedBody>);

#[derive(Clone, Copy, Debug)]
struct CachePolicy {
    key: [u8; 32],
    ttl: Duration,
}

struct CachedBody {
    policy: CachePolicy,
    stored: Instant,
    bytes: Vec<u8>,
}

impl Cache {
    fn get(&mut self, key: [u8; 32], now: Instant) -> Option<Vec<u8>> {
        self.0
            .retain(|body| now.saturating_duration_since(body.stored) < body.policy.ttl);
        self.0
            .iter()
            .find(|body| body.policy.key == key)
            .map(|body| body.bytes.clone())
    }

    fn store(&mut self, policy: CachePolicy, bytes: Vec<u8>, now: Instant) -> Vec<u8> {
        if let Some(cached) = self.get(policy.key, now) {
            return cached;
        }
        // Each download is bounded by the CI file limit.
        if self.0.len() == CACHE_ENTRIES {
            self.0.pop_front();
        }
        self.0.push_back(CachedBody {
            policy,
            stored: now,
            bytes: bytes.clone(),
        });
        bytes
    }
}

pub(super) fn cache_ttl(value: Option<Value>, remote: bool) -> Result<Option<Duration>> {
    let value = match value {
        None | Some(Value::Null | Value::Bool(false)) => return Ok(None),
        Some(Value::String(value)) if value.trim().is_empty() => return Ok(None),
        Some(Value::Mapping(value)) if value.is_empty() => return Ok(None),
        Some(Value::Sequence(value)) if value.is_empty() => return Ok(None),
        Some(value) => value,
    };
    ensure!(
        remote,
        "include config cache can only be specified for remote includes"
    );
    let seconds = match value {
        Value::Bool(true) => 3600.0,
        Value::String(duration) => super::artifact_expiry::parse_seconds(&duration)
            .ok()
            .flatten()
            .context("include config cache contains an invalid duration")?,
        _ => bail!("include config cache must be a boolean or a duration string"),
    };
    ensure!(
        seconds >= 60.0,
        "include config cache duration must be at least 1 minute"
    );
    let ttl = Duration::try_from_secs_f64(seconds)
        .context("include config cache contains an invalid duration")?;
    Ok(Some(ttl))
}

#[derive(Clone, Debug)]
pub(super) struct Source {
    pub url: Url,
    integrity: Option<[u8; 32]>,
    cache: Option<CachePolicy>,
}

// Cache settings do not change the included file's identity for cycle checks.
impl PartialEq for Source {
    fn eq(&self, other: &Self) -> bool {
        self.url == other.url && self.integrity == other.integrity
    }
}

impl Eq for Source {}

impl Hash for Source {
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.url.hash(state);
        self.integrity.hash(state);
    }
}

impl Source {
    pub(super) fn parse(raw: &str, integrity: Option<&str>, ttl: Option<Duration>) -> Result<Self> {
        ensure!(
            raw.len() <= 2048 && !raw.chars().any(char::is_control),
            "invalid remote include URL"
        );
        let mut url = Url::parse(raw).map_err(|_| anyhow::anyhow!("invalid remote include URL"))?;
        url.set_fragment(None);
        validate(&url)?;
        let integrity = integrity
            .map(|integrity| {
                let hash = STANDARD
                    .decode(integrity.strip_prefix("sha256-").unwrap_or(integrity))
                    .context("invalid remote include integrity hash")?;
                <[u8; 32]>::try_from(hash)
                    .map_err(|_| anyhow::anyhow!("invalid remote include integrity hash"))
            })
            .transpose()?;
        let cache = ttl.map(|ttl| CachePolicy {
            key: Sha256::digest(raw.as_bytes()).into(),
            ttl,
        });
        Ok(Self {
            url,
            integrity,
            cache,
        })
    }

    pub(super) fn label(&self) -> Url {
        let mut url = self.url.clone();
        url.set_query(None);
        url
    }
}

fn validate(url: &Url) -> Result<()> {
    ensure!(
        matches!(url.scheme(), "http" | "https")
            && url.host().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.as_str().len() <= 2048,
        "remote includes require an HTTP(S) URL without credentials"
    );
    Ok(())
}

pub(crate) fn allowed(address: IpAddr, allow_local: bool) -> bool {
    // Match IPv4-mapped IPv6 addresses against the same policy as IPv4.
    match address.to_canonical() {
        IpAddr::V4(ip) => {
            let address = u32::from(ip);
            let in_prefix = |prefix, length| address >> (32 - length) == prefix >> (32 - length);
            let blocked = [
                (0x0000_0000_u32, 8_u32), // This network
                (0x6440_0000, 10),        // Carrier-grade NAT
                (0xa9fe_0000, 16),        // Link-local and cloud metadata
                (0xc000_0000, 24),        // IETF assignments and cloud metadata
                (0xc000_0200, 24),
                (0xc633_6400, 24),
                (0xcb00_7100, 24), // Documentation
                (0xc058_6300, 24), // 6to4 relay anycast
                (0xc612_0000, 15), // Benchmarking
                (0xe000_0000, 3),  // Multicast and reserved
                (0xa83f_8110, 32), // Azure WireServer
            ]
            .into_iter()
            .any(|(prefix, length)| in_prefix(prefix, length));
            !blocked && (allow_local || !(ip.is_loopback() || ip.is_private()))
        }
        IpAddr::V6(ip) => {
            let address = u128::from(ip);
            let in_prefix = |prefix, length| address >> (128 - length) == prefix >> (128 - length);
            if ip.is_loopback() || ip.is_unique_local() {
                return allow_local && ip != "fd00:ec2::254".parse::<std::net::Ipv6Addr>().unwrap();
            }
            in_prefix(0x2000_u128 << 112,3)
                && !in_prefix(0x2001_u128 << 112,23) // Protocol assignments (including Teredo).
                && !in_prefix(0x2001_0db8_u128 << 96,32) // Documentation.
                && !in_prefix(0x2002_u128 << 112,16) // 6to4.
                && !in_prefix(0x3fff_u128 << 112,20) // Documentation.
        }
    }
}

pub(crate) async fn registry_get(
    url: &Url,
    bearer: &str,
    limit: usize,
) -> Result<(u16, String, Vec<u8>)> {
    registry_request(url, bearer, limit, "GET").await
}

pub(crate) async fn registry_request(
    url: &Url,
    bearer: &str,
    limit: usize,
    method: &str,
) -> Result<(u16, String, Vec<u8>)> {
    let bytes = request(url, None, limit, None, Some(bearer), method).await?;
    let response = Response::parse(&bytes)?;
    ensure!(
        response.body.len() <= limit,
        "registry HTTP response is too large"
    );
    let links = response
        .headers
        .split(|byte| *byte == b'\n')
        .filter_map(|line| std::str::from_utf8(line).ok())
        .filter_map(|line| line.split_once(':'))
        .filter(|(name, _)| name.eq_ignore_ascii_case("link"))
        .map(|(_, value)| value.trim())
        .collect::<Vec<_>>()
        .join(", ");
    Ok((response.code, links, response.body.to_vec()))
}

async fn request(
    url: &Url,
    resolve: Option<&str>,
    limit: usize,
    ca_file: Option<&Path>,
    bearer: Option<&str>,
    method: &str,
) -> Result<Vec<u8>> {
    let mut command = Command::new("curl");
    command
        .env_clear()
        .kill_on_drop(true)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    command
        .args([
            "--disable",
            "--silent",
            "--noproxy",
            "*",
            "--proto",
            "=http,https",
            "--http1.1",
            "--connect-timeout",
            "3",
            "--max-time",
            "8",
            "--include",
            "--compressed",
            "--max-filesize",
        ])
        .arg(limit.to_string())
        .args(["--request", method]);
    if let Some(token) = bearer {
        ensure!(
            !token.chars().any(char::is_control),
            "invalid HTTP bearer token"
        );
        let mut config = tempfile::tempfile()?;
        let header = format!("Authorization: Bearer {token}");
        writeln!(config, "header = {}", serde_json::to_string(&header)?)?;
        writeln!(
            config,
            "header = \"Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json, */*\""
        )?;
        std::io::Seek::rewind(&mut config)?;
        command.stdin(Stdio::from(config)).args(["--config", "-"]);
    }
    if let Some(resolve) = resolve {
        command.args(["--resolve", resolve]);
    }
    if let Some(ca_file) = ca_file {
        command.arg("--cacert").arg(ca_file);
    }
    // -- disables option parsing. --globoff prevents a URL from expanding to
    // several requests and no implicit proxy or redirect can bypass pinning.
    let mut child = command
        .args(["--globoff", "--", url.as_str()])
        .spawn()
        .context("could not start curl")?;
    let bound = limit + HEADER_LIMIT;
    let mut bytes = Vec::new();
    child
        .stdout
        .take()
        .context("missing curl output")?
        .take(bound as u64 + 1)
        .read_to_end(&mut bytes)
        .await?;
    let limit_error = if bearer.is_some() {
        "registry HTTP response exceeds the size limit"
    } else {
        "remote YAML exceeds the file size limit"
    };
    ensure!(bytes.len() <= bound, "{limit_error}");
    let status = child.wait().await?;
    if status.code() == Some(63) {
        bail!("{limit_error}");
    }
    ensure!(status.success(), "curl failed with {status}");
    Ok(bytes)
}

struct Response<'a> {
    code: u16,
    location: Option<&'a str>,
    headers: &'a [u8],
    body: &'a [u8],
}

fn response_text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).replace('\0', "�")
}

fn truncate_utf8(value: &mut String, limit: usize) {
    if value.len() <= limit {
        return;
    }
    let mut end = limit - '…'.len_utf8();
    while !value.is_char_boundary(end) {
        end -= 1;
    }
    value.truncate(end);
    value.push('…');
}

impl<'a> Response<'a> {
    fn parse(mut bytes: &'a [u8]) -> Result<Self> {
        let initial = bytes.len();
        loop {
            let end = bytes
                .windows(4)
                .position(|pair| pair == b"\r\n\r\n")
                .context("invalid remote HTTP response headers")?;
            ensure!(
                initial - bytes.len() + end <= HEADER_LIMIT,
                "remote HTTP headers are too large"
            );
            let header = &bytes[..end];
            let status_end = header.iter().position(|byte| *byte == b'\n').unwrap_or(end);
            let status =
                std::str::from_utf8(&header[..status_end]).context("invalid remote HTTP status")?;
            let headers = header.get(status_end + 1..).unwrap_or_default();
            let code = status
                .strip_prefix("HTTP/1.1 ")
                .or_else(|| status.strip_prefix("HTTP/1.0 "))
                .and_then(|line| line.split_whitespace().next())
                .context("invalid remote HTTP status")?
                .parse()?;
            bytes = &bytes[end + 4..];
            if (100..200).contains(&code) {
                continue;
            }
            let location = headers
                .split(|byte| *byte == b'\n')
                .filter_map(|line| std::str::from_utf8(line).ok())
                .filter_map(|line| line.split_once(':'))
                .find_map(|(name, value)| {
                    name.eq_ignore_ascii_case("location").then(|| value.trim())
                });
            return Ok(Self {
                code,
                location,
                headers,
                body: bytes,
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn poison_cache(cache: &Mutex<Cache>) {
        let result = std::panic::catch_unwind(|| {
            let Ok(_guard) = cache.lock() else {
                return;
            };
            std::panic::resume_unwind(Box::new("interrupted cache update"));
        });
        assert!(result.is_err() && cache.is_poisoned());
    }

    #[tokio::test]
    async fn remote_cache_poisoned_before_read_returns_error() -> Result<()> {
        let fetch = Fetch::new("", None)?;
        let source = Source::parse("http://127.0.0.1/file.yml", None, Some(REQUEST_TIMEOUT))?;
        poison_cache(&fetch.cache);
        let deadline = Instant::now() + REQUEST_TIMEOUT;
        let Err(error) = fetch.download(&source, deadline).await else {
            bail!("read succeeded with a poisoned cache");
        };
        assert_eq!(error.to_string(), "remote include cache lock poisoned");
        Ok(())
    }

    #[tokio::test]
    async fn remote_cache_poisoned_before_write_allows_uncached_download() -> Result<()> {
        use axum::{Router, routing::get};

        const BODY: &str = "job: {script: echo ok}\n";
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
        let origin = format!("http://{}", listener.local_addr()?);
        let fetch = Fetch::new(&origin, None)?;
        let cache = fetch.cache.clone();
        let router = Router::new().route(
            "/file.yml",
            get(move || async move {
                if !cache.is_poisoned() {
                    poison_cache(&cache);
                }
                BODY
            }),
        );
        let server = tokio::spawn(async move { axum::serve(listener, router).await });
        let path = format!("{origin}/file.yml");
        let cached = Source::parse(&path, None, Some(REQUEST_TIMEOUT))?;
        let uncached = Source::parse(&path, None, None)?;
        let deadline = Instant::now() + Duration::from_secs(30);
        let Err(error) = fetch.download(&cached, deadline).await else {
            bail!("write succeeded with a poisoned cache");
        };
        assert_eq!(error.to_string(), "remote include cache lock poisoned");
        assert_eq!(fetch.download(&uncached, deadline).await?, BODY.as_bytes());
        server.abort();
        Ok(())
    }

    #[test]
    fn remote_cache_preserves_the_original_ttl_and_bounds_entries() {
        let default = cache_ttl(Some(Value::Bool(true)), true).unwrap().unwrap();
        assert_eq!(default, Duration::from_secs(3600));
        let minute = cache_ttl(Some(Value::String("1 minute".into())), true)
            .unwrap()
            .unwrap();
        let now = Instant::now();
        let mut cache = Cache::default();
        let key = [0; 32];
        let old = CachePolicy { key, ttl: minute };
        let new = CachePolicy { key, ttl: default };
        assert_eq!(cache.store(old, vec![1], now), [1]);
        assert_eq!(
            cache.store(new, vec![2], now + Duration::from_secs(59)),
            [1]
        );
        assert_eq!(cache.store(new, vec![2], now + minute), [2]);

        for next in 1..=CACHE_ENTRIES as u8 {
            cache.store(
                CachePolicy {
                    key: [next; 32],
                    ttl: default,
                },
                vec![next],
                now + minute,
            );
        }
        assert_eq!(cache.0.len(), CACHE_ENTRIES);
        assert!(cache.get(key, now + minute).is_none());
        assert_eq!(cache.get([1; 32], now + minute), Some(vec![1]));
        assert!(cache.get([1; 32], now + minute + default).is_none());
        assert!(cache.0.is_empty());
    }

    #[tokio::test]
    async fn remote_cache_skips_failed_responses_and_checks_integrity_on_every_read() {
        use axum::{Router, http::StatusCode, routing::get};
        use std::sync::atomic::{AtomicUsize, Ordering};

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        let calls = Arc::new(AtomicUsize::new(0));
        let requests = calls.clone();
        let router = Router::new().route(
            "/file.yml",
            get(move || {
                let index = requests.fetch_add(1, Ordering::Relaxed);
                async move {
                    if index == 0 {
                        (StatusCode::SERVICE_UNAVAILABLE, String::new())
                    } else {
                        (StatusCode::OK, format!("job: {{script: echo {index}}}\n"))
                    }
                }
            }),
        );
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let fetch = Fetch::new(&origin, None).unwrap();
        let path = format!("{origin}/file.yml?ref=current");
        let ttl = Some(Duration::from_secs(60));
        let bad_hash = STANDARD.encode([0; 32]);
        let wrong = Source::parse(&path, Some(&bad_hash), ttl).unwrap();
        let body = b"job: {script: echo 1}\n";
        let hash = STANDARD.encode(Sha256::digest(body));
        let verified = Source::parse(&path, Some(&hash), ttl).unwrap();
        let uncached = Source::parse(&path, None, None).unwrap();
        let other = Source::parse(&format!("{origin}/file.yml?ref=other"), None, ttl).unwrap();
        let deadline = Instant::now() + Duration::from_secs(30);

        let error = fetch.download(&wrong, deadline).await.unwrap_err();
        assert_eq!(error.root_cause().to_string(), "HTTP code `503`");
        let error = fetch.download(&wrong, deadline).await.unwrap_err();
        assert!(error.to_string().ends_with("failed integrity check!"));
        assert_eq!(
            fetch.clone().download(&verified, deadline).await.unwrap(),
            body.as_slice()
        );
        assert_eq!(
            fetch.download(&uncached, deadline).await.unwrap(),
            b"job: {script: echo 2}\n".as_slice()
        );
        assert_eq!(
            fetch.download(&other, deadline).await.unwrap(),
            b"job: {script: echo 3}\n".as_slice()
        );
        assert_eq!(
            fetch.download(&verified, deadline).await.unwrap(),
            body.as_slice()
        );
        let error = fetch.download(&wrong, deadline).await.unwrap_err();
        assert!(error.to_string().ends_with("failed integrity check!"));
        assert_eq!(calls.load(Ordering::Relaxed), 4);
        server.abort();
    }

    #[test]
    fn rejects_metadata_and_special_addrs_even_for_an_explicit_private_origin() {
        for ip in [
            "169.254.169.254",
            "::ffff:169.254.169.254",
            "fd00:ec2::254",
            "192.0.0.192",
            "100.100.100.200",
            "168.63.129.16",
            "::1:1",
            "2002:7f00:1::",
            "224.0.0.1",
            "0.0.0.0",
            "198.18.0.1",
            "2001:db8::1",
            "3fff::1",
        ] {
            assert!(!allowed(ip.parse().unwrap(), true), "{ip}");
        }
        for ip in [
            "127.0.0.1",
            "192.168.1.1",
            "172.16.0.1",
            "::1",
            "fd00:20::1",
            "::ffff:10.0.0.1",
        ] {
            assert!(!allowed(ip.parse().unwrap(), false), "{ip}");
            assert!(allowed(ip.parse().unwrap(), true), "{ip}");
        }
        for ip in ["1.1.1.1", "2606:4700:4700::1111"] {
            assert!(allowed(ip.parse().unwrap(), false), "{ip}");
        }
    }

    #[test]
    fn parses_http_informationals_and_only_takes_redirects_from_headers() {
        let bytes = b"HTTP/1.1 103 Early Hints\r\nLink: </x>\r\n\r\nHTTP/1.1 302 Found\r\nLocation: /file.yml\r\n\r\nLocation: bad";
        let response = Response::parse(bytes).unwrap();
        assert_eq!(response.code, 302);
        assert_eq!(response.location, Some("/file.yml"));
        assert_eq!(response.body, b"Location: bad");
    }

    #[test]
    fn preserves_the_status_when_a_response_header_is_not_utf8() {
        let bytes = b"HTTP/1.1 503 Service Unavailable\r\nX-Metadata: \xff\r\n\r\nresponse\0";
        let response = Response::parse(bytes).unwrap();
        assert_eq!(response.code, 503);
        assert_eq!(response.headers, b"X-Metadata: \xff");
        assert_eq!(response_text(response.body), "response�");
    }
}
