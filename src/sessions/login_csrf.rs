use super::{cookie, cookie_values, session_cookie};
use crate::App;
use axum::{
    http::{HeaderMap, HeaderValue, header},
    response::Response,
};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use sha2_hmac::Sha256;
use std::{
    sync::LazyLock,
    time::{SystemTime, UNIX_EPOCH},
};

const TTL: u32 = 600;
const CONTEXT: &[u8] = b"password sign-in context\0";
const FORM: &[u8] = b"POST /users/sign_in\0";
// Forms are short-lived and must be reloaded if the process restarts or traffic moves to a different instance.
static KEY: LazyLock<[u8; 32]> = LazyLock::new(rand::random);

pub(super) struct Form {
    mac: Hmac<Sha256>,
    new_cookie: Option<HeaderValue>,
}

impl Form {
    pub(super) fn new(app: &App, headers: &HeaderMap) -> Self {
        Self::for_action(app, headers, FORM)
    }

    pub(super) fn for_action(app: &App, headers: &HeaderMap, action: &[u8]) -> Self {
        let (name, path) = attributes(app);
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
        let session = session_cookie(headers).unwrap_or_default();
        if let Some(context) = cookie_values(headers, name).find(|value| valid(value, now)) {
            return Self {
                mac: mac(action, context, session),
                new_cookie: None,
            };
        }
        let context = fresh(now);
        Self {
            mac: mac(action, &context, session),
            new_cookie: Some(cookie_header(app, name, &context, path, TTL)),
        }
    }

    pub(super) fn token(&self) -> String {
        URL_SAFE_NO_PAD.encode(self.mac.clone().finalize().into_bytes())
    }

    pub(super) fn accepts(&self, token: &str) -> bool {
        self.new_cookie.is_none() && verifies(self.mac.clone(), token)
    }

    pub(super) fn set_cookie(&self, response: &mut Response) {
        if let Some(value) = &self.new_cookie {
            response
                .headers_mut()
                .append(header::SET_COOKIE, value.clone());
        }
    }
}

pub(super) fn clear(app: &App, headers: &HeaderMap, response: &mut Response) {
    let (name, path) = attributes(app);
    if cookie_values(headers, name).next().is_some() {
        response
            .headers_mut()
            .append(header::SET_COOKIE, cookie_header(app, name, "", path, 0));
    }
}

fn attributes(app: &App) -> (&'static str, &'static str) {
    if app.origin.scheme() == "https" {
        ("__Host-forge_login_form", "/")
    } else {
        ("forge_login_form", "/users")
    }
}

fn cookie_header(app: &App, name: &str, value: &str, path: &str, ttl: u32) -> HeaderValue {
    let mut header = HeaderValue::from_str(&cookie(app, name, value, path, ttl))
        .expect("valid login form cookie");
    header.set_sensitive(true);
    header
}

fn fresh(now: u64) -> String {
    let nonce = URL_SAFE_NO_PAD.encode(rand::random::<[u8; 16]>());
    let context = format!("{}.{nonce}", now + u64::from(TTL));
    let signature = URL_SAFE_NO_PAD.encode(mac(CONTEXT, &context, "").finalize().into_bytes());
    format!("{context}.{signature}")
}

fn valid(context: &str, now: u64) -> bool {
    if context.len() > 90 {
        return false;
    }
    let Some((payload, signature)) = context.rsplit_once('.') else {
        return false;
    };
    let Some((expires, _)) = payload.split_once('.') else {
        return false;
    };
    expires.parse::<u64>().is_ok_and(|expires| expires > now)
        && verifies(mac(CONTEXT, payload, ""), signature)
}

fn mac(purpose: &[u8], context: &str, session: &str) -> Hmac<Sha256> {
    let mut mac = Hmac::new_from_slice(&*KEY).expect("HMAC with a 256-bit key");
    mac.update(purpose);
    mac.update(context.as_bytes());
    mac.update(b"\0");
    mac.update(session.as_bytes());
    mac
}

fn verifies(mac: Hmac<Sha256>, encoded: &str) -> bool {
    // An unpadded, base64url-encoded SHA-256 MAC has 43 bytes.
    encoded.len() == 43
        && URL_SAFE_NO_PAD
            .decode(encoded)
            .is_ok_and(|bytes| mac.verify_slice(&bytes).is_ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn forms_expire_and_are_bound_to_the_browser_context_and_session() {
        let issued = 1_790_000_000;
        let context = fresh(issued);
        assert!(valid(&context, issued + u64::from(TTL) - 1));
        assert!(!valid(&context, issued + u64::from(TTL)));
        assert!(!valid(&format!("1{context}"), issued));

        let token = URL_SAFE_NO_PAD.encode(mac(FORM, &context, "").finalize().into_bytes());
        assert!(verifies(mac(FORM, &context, ""), &token));
        assert!(!verifies(mac(CONTEXT, &context, ""), &token));
        assert!(!verifies(mac(FORM, &fresh(issued), ""), &token));
        assert!(!verifies(mac(FORM, &context, "session"), &token));
    }
}
