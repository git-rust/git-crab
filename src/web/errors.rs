//! GitLab FOSS layouts/errors and the not_found and expired_sent_notification views.
use axum::{
    body::Body,
    http::{HeaderMap, HeaderValue, header},
    response::Response,
};

pub(super) fn render_not_found(headers: &HeaderMap, path: &str, response: &mut Response) {
    // Keep API, Git transport, AJAX, and asset errors in their original representation.
    if !super::accepts_html(headers)
        || headers.contains_key("x-requested-with")
        || matches!(
            path.split('/').nth(1),
            Some("api" | "assets" | "oauth" | "health")
        )
        || path.contains(".git/")
        || path.ends_with(".json")
        || path.ends_with("/info/refs")
    {
        return;
    }
    let session = if crate::sessions::has_browser_authorization(headers) {
        r##"<a class="js-sign-out-link" href="#">Sign out and sign in with a different account</a>
<form action="/users/sign_out" class="js-sign-out-form" method="post"></form>"##
    } else {
        r#"<a href="/users/sign_in?redirect_to_referer=yes">Sign In / Register</a>"#
    };
    let nonce = uuid::Uuid::new_v4().simple();
    let policy = format!(
        "default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self'; img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    );
    let (title, illustration, heading, message) = if super::is_unsubscribe(path) {
        response.headers_mut().insert(
            header::REFERRER_POLICY,
            HeaderValue::from_static("no-referrer"),
        );
        (
            "Expired link",
            "status/status-fail-md-c1ec2346072375b7d0b5eb08a89e2b1a680ce3568a5e87b40e0fbfba082eeb42.svg",
            "Expired link",
            "This link is no longer valid. Use a direct link to the item to unsubscribe."
                .to_owned(),
        )
    } else {
        (
            "Not Found",
            "error/error-404-lg-52d9b54aa7ded080374127237cf1530e5d936fe11b052d5c173372afdfcf6430.svg",
            "404: Page not found",
            format!(
                "Make sure the address is correct and the page has not moved.\nPlease contact your {} administrator if you think this is a mistake.",
                super::brand::current().name_html()
            ),
        )
    };
    let html = format!(
        include_str!("../../web/errors/not_found.html"),
        nonce = nonce,
        color_mode_tag = format_args!(
            r#"<script nonce="{nonce}">{}</script>"#,
            include_str!("../../web/settings/application_color_mode.js"),
        ),
        lang = crate::sessions::page_locale(headers),
        session = session,
        title = title,
        illustration = illustration,
        heading = heading,
        message = message,
    );
    let output = response.headers_mut();
    output.remove(header::CONTENT_LENGTH);
    output.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    output.insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_str(&policy).expect("static policy with UUID"),
    );
    output.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    output.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    *response.body_mut() = Body::from(html);
}
