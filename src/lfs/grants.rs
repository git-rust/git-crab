use crate::access::{WebError, WebResult};
use axum::http::StatusCode;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use serde::{Deserialize, Serialize};
use sha2_hmac::Sha256;
use std::time::{SystemTime, UNIX_EPOCH};
use uuid::Uuid;

const TTL: u64 = 1800;
#[derive(Clone)]
pub(crate) struct Signer([u8; 32]);

#[derive(Serialize, Deserialize)]
pub(super) struct Grant {
    pub(super) key: Uuid,
    pub(super) project: Uuid,
    pub(super) write: bool,
    expires: u64,
}

fn denied() -> WebError {
    WebError(
        StatusCode::UNAUTHORIZED,
        "Invalid or expired LFS credential",
    )
}

impl Signer {
    pub(crate) fn new() -> Self {
        Self(rand::random())
    }
    fn mac(&self) -> Hmac<Sha256> {
        Hmac::new_from_slice(&self.0).expect("HMAC with a 256-bit key")
    }
    pub(crate) fn authentication(
        &self,
        href: String,
        key: Uuid,
        project: Uuid,
        write: bool,
    ) -> anyhow::Result<Vec<u8>> {
        let expires = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() + TTL;
        let payload = URL_SAFE_NO_PAD.encode(serde_json::to_vec(&Grant {
            key,
            project,
            write,
            expires,
        })?);
        let mut mac = self.mac();
        mac.update(payload.as_bytes());
        let signature = URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes());
        Ok(serde_json::to_vec(
            &serde_json::json!({"href":href,"expires_in":TTL,
            "header":{"Authorization":format!("Bearer {payload}.{signature}")}}),
        )?)
    }
    pub(super) fn verify(&self, token: &str, write: bool) -> WebResult<Grant> {
        if token.len() > 512 {
            return Err(denied());
        }
        let (payload, signature) = token.split_once('.').ok_or_else(denied)?;
        let mut mac = self.mac();
        mac.update(payload.as_bytes());
        mac.verify_slice(&URL_SAFE_NO_PAD.decode(signature).map_err(|_| denied())?)
            .map_err(|_| denied())?;
        let grant: Grant =
            serde_json::from_slice(&URL_SAFE_NO_PAD.decode(payload).map_err(|_| denied())?)
                .map_err(|_| denied())?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| denied())?
            .as_secs();
        if grant.expires <= now {
            return Err(denied());
        }
        if grant.write != write {
            return Err(WebError(
                StatusCode::FORBIDDEN,
                "Wrong LFS operation for this credential",
            ));
        }
        Ok(grant)
    }
}
