use super::{RefType, resolve};
use crate::{
    access::{WebError, internal},
    repository::{Repo, clean_path},
    v4::{
        commit_signature,
        graphql::{
            ApiRequest, Pipeline, PipelineConnection, graphql_error, pipeline_header::PipelineUser,
        },
        refs,
    },
    web::escape,
};
use async_graphql::{ComplexObject, Context, Error, ID, Interface, Result, SimpleObject};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::sync::LazyLock;

static WEB_URL: LazyLock<regex::Regex> =
    LazyLock::new(|| regex::Regex::new(r#"https?://[^\s<>()"']+"#).expect("valid URL pattern"));

fn message_html(text: &str) -> String {
    let mut html = String::new();
    let mut cursor = 0;
    for link in WEB_URL.find_iter(text) {
        let destination = link
            .as_str()
            .trim_end_matches(['.', ',', ';', ':', '!', '?']);
        if !url::Url::parse(destination).is_ok_and(|url| url.has_host()) {
            continue;
        }
        html.push_str(&escape(&text[cursor..link.start()]));
        let link_text = escape(destination);
        html.push_str(&format!(
            r#"<a href="{link_text}" rel="nofollow noreferrer noopener" target="_blank">{link_text}</a>"#
        ));
        cursor = link.start() + destination.len();
    }
    html.push_str(&escape(&text[cursor..]));
    html.replace('\n', "&#x000A;")
}

#[derive(SimpleObject)]
#[graphql(name = "Commit", complex)]
pub(in crate::v4::graphql) struct Commit {
    id: ID,
    pub(super) sha: String,
    short_id: String,
    pub(in crate::v4::graphql) title: String,
    pub(in crate::v4::graphql) web_path: String,
    web_url: String,
    title_html: Option<String>,
    description: Option<String>,
    description_html: Option<String>,
    message: Option<String>,
    committer_name: Option<String>,
    committer_email: Option<String>,
    committed_date: Option<String>,
    authored_date: Option<String>,
    pub(in crate::v4::graphql) author_name: Option<String>,
    pub(in crate::v4::graphql) author_email: Option<String>,
    pub(in crate::v4::graphql) author: Option<PipelineUser>,
    pub(super) tags: Vec<String>,
    has_agent_session: bool,
    #[graphql(skip)]
    signature: Option<CommitSignature>,
    #[graphql(skip)]
    unsupported_signature: bool,
    #[graphql(skip)]
    project_id: uuid::Uuid,
    #[graphql(skip)]
    project_path: String,
}

impl Commit {
    pub(in crate::v4::graphql) fn gravatar(&self, app: &crate::App) -> Option<String> {
        if !app.gravatar_enabled {
            return None;
        }
        self.author_email.as_ref().map(|email| {
            let hash = Sha256::digest(email.trim().to_ascii_lowercase());
            format!("https://www.gravatar.com/avatar/{hash:x}?s=80&d=identicon")
        })
    }

    pub(in crate::v4::graphql) fn from_metadata(
        sha: &str,
        project_id: uuid::Uuid,
        project_path: &str,
        data: &Value,
    ) -> Option<Self> {
        let field = |key| data[key].as_str().map(str::to_owned);
        let date = |key| {
            let value = data[key].as_str()?;
            DateTime::parse_from_rfc3339(value)
                .ok()
                .map(|date| date.to_rfc3339_opts(SecondsFormat::Secs, false))
        };
        let title = field("title")?;
        let message = field("message");
        let description = message
            .as_deref()
            .and_then(|message| {
                let first_line = message.lines().next().unwrap_or_default();
                if first_line.chars().count() >= 100 {
                    Some(message)
                } else {
                    message.split_once('\n').map(|(_, body)| body)
                }
            })
            .map(|body| body.trim_end_matches('\n').to_owned());
        let body = description.as_deref().map(message_html).unwrap_or_default();
        Some(Self {
            id: ID(format!("gid://gitlab/Commit/{sha}")),
            sha: sha.to_owned(),
            short_id: sha.chars().take(8).collect(),
            web_path: format!("{project_path}/-/commit/{sha}"),
            web_url: field("web_url").unwrap_or_else(|| format!("{project_path}/-/commit/{sha}")),
            title_html: Some(message_html(&title)),
            title,
            description: description.filter(|text| !text.is_empty()),
            description_html: Some(body),
            message,
            committer_name: field("committer_name"),
            committer_email: field("committer_email"),
            committed_date: date("committed_date"),
            authored_date: date("authored_date"),
            author_name: field("author_name"),
            author_email: field("author_email"),
            author: None,
            tags: Vec::new(),
            has_agent_session: false,
            signature: None,
            unsupported_signature: false,
            project_id,
            project_path: project_path.to_owned(),
        })
    }

    pub(super) async fn load_signature(&mut self, app: &crate::App, repo: &Repo) -> Result<()> {
        match commit_signature::verify(app, repo, &self.sha).await {
            Ok(Some(verification)) => {
                self.signature = Some(CommitSignature::Ssh(SshSignature {
                    verification_status: Some(match verification.status {
                        "verified" => VerificationStatus::Verified,
                        "unknown_key" => VerificationStatus::UnknownKey,
                        "other_user" => VerificationStatus::OtherUser,
                        _ => VerificationStatus::Unverified,
                    }),
                    key_fingerprint_sha256: verification.fingerprint,
                }));
            }
            Ok(None) => {}
            Err(WebError(StatusCode::NOT_IMPLEMENTED, _)) => self.unsupported_signature = true,
            Err(error) => return Err(graphql_error(error)),
        }
        Ok(())
    }
}

#[ComplexObject]
impl Commit {
    async fn signature(&self) -> Result<Option<&CommitSignature>> {
        if self.unsupported_signature {
            return Err(Error::new("Commit signature verification is unavailable"));
        }
        Ok(self.signature.as_ref())
    }

    async fn author_gravatar(&self, ctx: &Context<'_>) -> Result<Option<String>> {
        let request = ctx.data::<ApiRequest>()?;
        Ok(self.gravatar(&request.app))
    }

    async fn pipelines(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: Option<String>,
        first: Option<i32>,
    ) -> Result<PipelineConnection> {
        let request = ctx.data::<ApiRequest>()?;
        let limit = first.unwrap_or(20).clamp(0, 100);
        let rows: Vec<(i64, String)> = sqlx::query_as(
            "SELECT c.id,c.status FROM ci_pipelines c
             JOIN project_access a ON a.id=c.project_id AND a.actor=$3
             WHERE c.project_id=$1 AND c.sha=$2 AND ($4::text IS NULL OR c.branch=$4)
               AND c.source<>'parent_pipeline'
             ORDER BY c.id DESC LIMIT $5",
        )
        .bind(self.project_id)
        .bind(&self.sha)
        .bind(&request.actor)
        .bind(reference)
        .bind(i64::from(limit))
        .fetch_all(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(PipelineConnection::complete(
            rows.into_iter()
                .map(|(id, status)| Pipeline::new(id, &status, &self.project_path))
                .collect(),
        ))
    }

    async fn latest_pipeline(
        &self,
        ctx: &Context<'_>,
        #[graphql(name = "ref")] reference: Option<String>,
    ) -> Result<Option<Pipeline>> {
        let request = ctx.data::<ApiRequest>()?;
        let row: Option<(i64, String)> = sqlx::query_as(
            "SELECT c.id,c.status FROM ci_pipelines c
             JOIN project_membership member ON member.id=c.project_id AND member.actor=$3
             WHERE c.project_id=$1 AND c.sha=$2 AND ($4::text IS NULL OR c.branch=$4)
               AND c.source NOT IN ('parent_pipeline','security_orchestration_policy')
             ORDER BY c.id DESC LIMIT 1",
        )
        .bind(self.project_id)
        .bind(&self.sha)
        .bind(&request.actor)
        .bind(reference)
        .fetch_optional(&request.app.db)
        .await
        .map_err(|error| graphql_error(internal(error)))?;
        Ok(row.map(|(id, status)| Pipeline::new(id, &status, &self.project_path)))
    }
}

// These types let the stock client query an unsigned commit. A signed
// commit must not be reported as unsigned or given an invented verification result.
#[derive(Interface)]
#[graphql(field(name = "verification_status", ty = "&Option<VerificationStatus>"))]
#[allow(dead_code)]
enum CommitSignature {
    Gpg(GpgSignature),
    Ssh(SshSignature),
    X509(X509Signature),
}

#[derive(Clone, Copy, Eq, PartialEq, async_graphql::Enum)]
#[allow(dead_code)]
enum VerificationStatus {
    Verified,
    Unverified,
    SameUserDifferentEmail,
    OtherUser,
    UnverifiedKey,
    UnknownKey,
    MultipleSignatures,
    RevokedKey,
    VerifiedSystem,
    UnverifiedAuthorEmail,
    ExpiredKey,
}

#[derive(SimpleObject)]
struct GpgSignature {
    verification_status: Option<VerificationStatus>,
    gpg_key_primary_keyid: Option<String>,
}

#[derive(SimpleObject)]
struct SshSignature {
    verification_status: Option<VerificationStatus>,
    key_fingerprint_sha256: Option<String>,
}

#[derive(SimpleObject)]
struct X509Signature {
    verification_status: Option<VerificationStatus>,
    x509_certificate: Option<X509Certificate>,
}

#[derive(SimpleObject)]
struct X509Certificate {
    id: ID,
    subject: String,
    subject_key_identifier: Option<String>,
    x509_issuer: X509Issuer,
}

#[derive(SimpleObject)]
struct X509Issuer {
    id: Option<ID>,
    subject: String,
    subject_key_identifier: Option<String>,
}

pub(super) async fn lookup(
    ctx: &Context<'_>,
    repo: &Repo,
    path: Option<&str>,
    reference: Option<&str>,
    ref_type: Option<RefType>,
) -> Result<Option<Commit>> {
    let path = path.filter(|path| *path != "/").unwrap_or_default();
    clean_path(path).map_err(graphql_error)?;
    let qualified = reference
        .zip(ref_type)
        .map(|(name, kind)| format!("refs/{}/{name}", kind.namespace()));
    let tip = match resolve(repo, qualified.as_deref().or(reference)).await {
        Ok(tip) => tip,
        Err(WebError(StatusCode::NOT_FOUND, _)) => return Ok(None),
        Err(error) => return Err(graphql_error(error)),
    };
    let Some(sha) = refs::last_path_commit(repo, &tip, path)
        .await
        .map_err(graphql_error)?
    else {
        return Ok(None);
    };
    let mut metadata = refs::commits(repo, std::slice::from_ref(&sha))
        .await
        .map_err(graphql_error)?;
    let data = metadata
        .remove(&sha)
        .ok_or_else(|| graphql_error(internal("missing commit metadata")))?;
    let path = repo
        .project_url
        .as_ref()
        .ok_or_else(|| graphql_error(internal("missing project URL")))?
        .path();
    let mut result = Commit::from_metadata(&sha, repo.id, path, &data)
        .ok_or_else(|| graphql_error(internal("invalid commit metadata")))?;
    let fields = ctx.look_ahead();
    let request = ctx.data::<ApiRequest>()?;
    if fields.field("signature").exists() {
        result.load_signature(&request.app, repo).await?;
    }
    if fields.field("author").exists()
        && let Some(email) = &result.author_email
    {
        result.author = PipelineUser::by_commit_email(&request.app, email).await?;
    }
    Ok(Some(result))
}

pub(in crate::v4::graphql) async fn ensure_unsigned(repo: &Repo, sha: &str) -> Result<()> {
    let object = repo
        .read(&["cat-file", "commit", sha], 1024 * 1024)
        .await
        .map_err(graphql_error)?;
    let signed = object
        .split(|byte| *byte == b'\n')
        .take_while(|line| !line.is_empty())
        .any(|line| line.starts_with(b"gpgsig ") || line.starts_with(b"gpgsig-sha256 "));
    if signed {
        return Err(Error::new("Commit signature verification is unavailable"));
    }
    Ok(())
}

#[cfg(test)]
#[test]
fn renders_ordinary_commit_message_as_escaped_html_with_an_http_link() {
    assert_eq!(
        message_html("A <b>safe</b> title\nBody [link](https://example.test/)"),
        "A &lt;b&gt;safe&lt;/b&gt; title&#x000A;Body [link](<a href=\"https://example.test/\" rel=\"nofollow noreferrer noopener\" target=\"_blank\">https://example.test/</a>)"
    );
}
