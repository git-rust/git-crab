use super::{readable_repository, tree::resolve};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    ssh_keys::{self, FIELDS, Key},
};
use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use russh::keys::{Algorithm, HashAlg, PublicKey, ssh_key::SshSig};
use serde_json::{Value, json};

enum Signature {
    None,
    Unsupported,
    Invalid,
    Signed { pem: Vec<u8>, payload: Vec<u8> },
}

// Git signs the raw commit object without the multiline gpgsig header.
// Preserve all other bytes, including unknown headers and non-UTF-8 messages.
fn extract(raw: &[u8]) -> Signature {
    let Some(separator) = raw.windows(2).position(|s| s == b"\n\n") else {
        return Signature::None;
    };
    let mut pem = None;
    let mut payload = Vec::new();
    let mut signature_line = false;
    for line in raw[..=separator].split_inclusive(|&c| c == b'\n') {
        if let Some(value) = line.strip_prefix(b"gpgsig ") {
            if pem.is_some() {
                return Signature::Invalid;
            }
            pem = Some(value.to_vec());
            signature_line = true;
        } else if signature_line && line.starts_with(b" ") {
            if let Some(pem) = &mut pem {
                pem.extend_from_slice(&line[1..]);
            }
        } else {
            signature_line = false;
            payload.extend_from_slice(line);
        }
    }
    let Some(pem) = pem else {
        return Signature::None;
    };
    if !pem.starts_with(b"-----BEGIN SSH SIGNATURE-----\n") {
        return Signature::Unsupported;
    }
    payload.extend_from_slice(&raw[separator + 1..]);
    Signature::Signed { pem, payload }
}

pub(super) struct Verification {
    pub(super) status: &'static str,
    pub(super) fingerprint: Option<String>,
    key: Option<Value>,
}

impl Verification {
    fn invalid() -> Self {
        Self {
            status: "unverified",
            fingerprint: None,
            key: None,
        }
    }

    fn json(self) -> Value {
        json!({"signature_type":"SSH","verification_status":self.status,"key":self.key,"commit_source":"git"})
    }
}
pub(super) fn signature_missing() -> WebError {
    WebError(StatusCode::NOT_FOUND, "404 Signature Not Found")
}

pub(super) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference)): Path<(String, String)>,
) -> WebResult<Json<Value>> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    let sha = resolve(&repo, Some(&reference)).await?;
    Ok(Json(
        verify(&app, &repo, &sha)
            .await?
            .ok_or_else(signature_missing)?
            .json(),
    ))
}

pub(super) async fn verify(app: &App, repo: &Repo, sha: &str) -> WebResult<Option<Verification>> {
    let raw = repo.read(&["cat-file", "commit", sha], LIST_LIMIT).await?;
    let (pem, payload) = match extract(&raw) {
        Signature::None => return Ok(None),
        Signature::Unsupported => {
            return Err(WebError(
                StatusCode::NOT_IMPLEMENTED,
                "Only SSH commit signatures are supported",
            ));
        }
        Signature::Invalid => return Ok(Some(Verification::invalid())),
        Signature::Signed { pem, payload } => (pem, payload),
    };
    let fingerprint = tokio::task::spawn_blocking(move || {
        let sig = SshSig::from_pem(pem).ok()?;
        let key = PublicKey::new(sig.public_key().clone(), "");
        if !ssh_keys::supported(&key) || matches!(sig.algorithm(), Algorithm::Rsa { hash: None }) {
            return None;
        }
        key.verify("git", &payload, &sig).ok()?;
        Some(key.fingerprint(HashAlg::Sha256).to_string())
    })
    .await
    .map_err(internal)?;
    let Some(fp) = fingerprint else {
        return Ok(Some(Verification::invalid()));
    };
    let result=sqlx::query_as::<_,Signer>(&format!("SELECT username,{FIELDS} FROM ssh_keys WHERE fingerprint=$1 AND usage_type IN ('signing','auth_and_signing')"))
        .bind(&fp).fetch_optional(&app.db).await.map_err(internal)?;
    let Some(signer) = result else {
        return Ok(Some(Verification {
            status: "unknown_key",
            fingerprint: Some(fp),
            key: None,
        }));
    };
    let email = repo
        .read(&["show", "-s", "--format=format:%ce", sha], 4096)
        .await?;
    let expected = format!("{}@forge.invalid", signer.username);
    let status = if email.eq_ignore_ascii_case(expected.as_bytes()) {
        "verified"
    } else {
        "other_user"
    };
    let mut key = signer.key.v4();
    if let Some(fields) = key.as_object_mut() {
        fields.remove("last_used_at");
    }
    Ok(Some(Verification {
        status,
        fingerprint: Some(fp),
        key: Some(key),
    }))
}

#[derive(sqlx::FromRow)]
struct Signer {
    username: String,
    #[sqlx(flatten)]
    key: Key,
}
