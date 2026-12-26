use super::login_csrf::Form;
use crate::{App, access::WebResult};
use axum::{
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{Html, IntoResponse, Response},
};
use serde::Deserialize;

const FORM: &str = include_str!("../../web/login.html");

#[derive(Deserialize, Default)]
pub struct LanguageChoice {
    locale: Option<String>,
    two_factor_method: Option<String>,
}

#[derive(Clone, Copy)]
pub(super) enum Language {
    English,
    Russian,
}

impl Language {
    fn parse(tag: &str) -> Option<Self> {
        match tag.split('-').next()? {
            t if t.eq_ignore_ascii_case("en") => Some(Self::English),
            t if t.eq_ignore_ascii_case("ru") => Some(Self::Russian),
            _ => None,
        }
    }

    pub(super) fn preferred(headers: &HeaderMap) -> Self {
        headers
            .get(header::COOKIE)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| {
                s.split(';')
                    .find_map(|s| Self::parse(s.trim().strip_prefix("preferred_language=")?))
            })
            .unwrap_or(Self::English)
    }

    pub(super) fn text<'a>(self, en: &'a str, ru: &'a str) -> &'a str {
        match self {
            Self::English => en,
            Self::Russian => ru,
        }
    }
}

pub(super) fn escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}
pub(super) fn response(status: StatusCode, html: String) -> Response {
    (status, [
        (header::CACHE_CONTROL, "no-store"),
        (header::CONTENT_SECURITY_POLICY, "default-src 'none'; script-src 'self'; style-src 'self' 'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=' 'sha256-iQi8HnDMYhR/rg/stOXBtxyJeqmkqxpSKKGnAlAKC1w='; style-src-attr 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
        (header::REFERRER_POLICY, "same-origin"),
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
    ], Html(html)).into_response()
}

// CE mounts the footer language switcher from the sign-in and registration
// entries only. Pages without either load the sign-in entry. Its other parts
// need elements that these pages do not have.
const LANGUAGE_SWITCHER: &str = "pages.sessions.new";

pub(super) enum Page {
    SignIn,
    Register,
    RequestPassword,
    ResetPassword,
    Unlock,
    Passkey,
}

pub(super) fn frame(
    page: Page,
    lang: Language,
    body: &str,
    title: &str,
    notice: &str,
    head: &str,
) -> String {
    let locale = lang.text("",r#"<script defer src="/assets/locale/ru/app-59547bbf38dfd8c2318105a2a2e8288e517bfcfb65f7ec1ba959a1ea71d79a0a.js"></script>"#);
    let (id, entries): (&str, &[&str]) = match page {
        Page::SignIn => (
            "sessions:new",
            &["main", "pages.sessions", "pages.sessions.new"],
        ),
        Page::Register => ("registrations:new", &["main", "pages.registrations.new"]),
        Page::RequestPassword => (
            "passwords:new",
            &["main", "pages.passwords.new", LANGUAGE_SWITCHER],
        ),
        Page::ResetPassword => ("passwords:edit", &["main", LANGUAGE_SWITCHER]),
        Page::Unlock => ("devise:unlocks:new", &["main", LANGUAGE_SWITCHER]),
        Page::Passkey => (
            "sessions:passkeys",
            &["main", "pages.sessions", LANGUAGE_SWITCHER],
        ),
    };
    let scripts = crate::stock_ce_assets::scripts(entries);
    let layout = FORM
        .replace("{{page}}", id)
        .replace("{{styles}}", include_str!("../../web/ce_styles.html"))
        .replace("{{scripts}}", &format!("{locale}{scripts}"))
        .replace("{{head}}", head)
        .replace("<title>{{sign-in}}", &format!("<title>{title}"))
        .replace("{{notice}}", notice);
    crate::web::brand::current().login(translate(lang, layout).replace("{{body}}", body))
}
pub(super) fn sign_in_link(lang: Language) -> String {
    format!(
        r#"<p class="gl-mt-3 gl-text-center">{} <a href="/users/sign_in?redirect_to_referer=yes">{}</a></p>"#,
        lang.text("Already have an account?", "Уже есть учётная запись?"),
        lang.text("Sign in", "Войти")
    )
}

pub(super) fn flash(message: &str, error: bool) -> String {
    if message.is_empty() {
        return String::new();
    }
    let (role, variant, icon) = if error {
        ("alert", "danger", "error")
    } else {
        ("status", "info", "information-o")
    };
    format!(
        r#"<div class="gl-alert gl-alert-{variant}" role="{role}" data-testid="alert-{variant}">
<div class="gl-alert-icon-container"><svg aria-hidden="true" class="gl-icon s16 gl-alert-icon"><use href="{}#{icon}"></use></svg></div>
<div class="gl-alert-content"><div class="gl-alert-body">{}</div></div></div>"#,
        crate::web::stock_settings::SPRITE,
        escape(message)
    )
}

fn translate(lang: Language, mut html: String) -> String {
    let text = |en, ru| lang.text(en, ru);

    for (key, en, ru) in [
        ("{{lang}}", "en", "ru"),
        ("{{sign-in}}", "Sign in", "Войти"),
        ("{{password}}", "Password", "Пароль"),
        ("{{help}}", "Help", "Справка"),
        ("{{about}}", "About GitCrab", "О GitCrab"),
        ("{{forum}}", "GitCrab issues", "Задачи GitCrab"),
        ("{{resources}}", "Resources", "Ресурсы"),
    ] {
        html = html.replace(key, text(en, ru));
    }
    html.replace(
        "{{explore}}",
        &format!(r#"<a href="/explore">{}</a>"#, text("Explore", "Обзор")),
    )
}

pub(super) fn form(lang: Language, csrf: &Form, input: Option<&super::Login>) -> Response {
    sign_in_form(lang, csrf, input, None, super::registration::enabled())
}
pub(super) fn login_notice(
    lang: Language,
    csrf: &Form,
    message: &str,
    status: StatusCode,
) -> Response {
    sign_in_form(
        lang,
        csrf,
        None,
        Some((message, status)),
        super::registration::enabled(),
    )
}
fn sign_in_form(
    lang: Language,
    csrf: &Form,
    input: Option<&super::Login>,
    flash: Option<(&str, StatusCode)>,
    signup_enabled: bool,
) -> Response {
    let title = lang.text("Sign in", "Войти");
    let notice = if let Some((message, _)) = flash {
        self::flash(message, false)
    } else if input.is_some() {
        self::flash(
            lang.text(
                "Invalid login or password.",
                "Неверное имя пользователя или пароль.",
            ),
            true,
        )
    } else {
        String::new()
    };
    let signup = if signup_enabled {
        format!(
            r#"<div class="gl-mt-3 gl-text-center">{} <a data-testid="register-link" data-track-action="click_register_from_sign_in_page" href="/users/sign_up">{}</a></div>"#,
            lang.text("Don't have an account yet?", "Ещё нет учётной записи?"),
            lang.text("Register now", "Зарегистрироваться")
        )
    } else {
        String::new()
    };
    let body = include_str!("../../web/login/password-form.html")
        .replace("{{signup}}", &signup)
        .replace(
            "{{remember-value}}",
            if input.is_some_and(super::Login::remember) {
                "1"
            } else {
                "0"
            },
        )
        .replace(
            "{{login-value}}",
            &input.map(|i| escape(&i.username)).unwrap_or_default(),
        );
    let head = format!(r#"<meta name="csrf-token" content="{}">"#, csrf.token());
    let html = frame(Page::SignIn, lang, &body, title, &notice, &head);
    let mut response = response(
        if let Some((_, status)) = flash {
            status
        } else if input.is_some() {
            StatusCode::UNPROCESSABLE_ENTITY
        } else {
            StatusCode::OK
        },
        html,
    );
    csrf.set_cookie(&mut response);
    response
}

pub async fn page(
    State(app): State<App>,
    headers: HeaderMap,
    Query(choice): Query<LanguageChoice>,
) -> WebResult<Response> {
    if super::signed_in(&app, &headers).await? {
        return Ok(super::signed_in_redirect());
    }
    let selected = choice.locale.as_deref().and_then(Language::parse);
    let language = selected.unwrap_or_else(|| Language::preferred(&headers));
    if let Some(method @ ("recovery" | "totp")) = choice.two_factor_method.as_deref()
        && let Some(challenge) = super::totp_login::show(&app, &headers, language, method).await?
    {
        return Ok(challenge);
    }
    let csrf = Form::new(&app, &headers);
    let signup_enabled = super::registration::signup_enabled(&app.db).await?;
    let mut result = super::account_lock::sign_in_notice(&app, &headers, language, &csrf)
        .unwrap_or_else(|| sign_in_form(language, &csrf, None, None, signup_enabled));
    if let Some(lang) = selected {
        set_language_cookie(&mut result, lang.text("en", "ru"));
    }
    Ok(result)
}

pub(crate) fn set_language_cookie(response: &mut Response, language: &str) {
    if matches!(language, "en" | "ru") {
        response.headers_mut().append(
            header::SET_COOKIE,
            format!("preferred_language={language}; Path=/; Max-Age=31536000; SameSite=Lax")
                .parse()
                .expect("fixed language code"),
        );
    }
}

pub async fn asset(Path(name): Path<String>) -> Response {
    let (kind, data): (&str, &[u8]) = match name.as_str() {
        "form.js" => (
            "text/javascript; charset=utf-8",
            concat!(
                include_str!("../../web/login/form.js"),
                include_str!("../../web/settings/application_color_mode.js")
            )
            .as_bytes(),
        ),
        _ => return StatusCode::NOT_FOUND.into_response(),
    };
    (
        [
            (header::CONTENT_TYPE, kind),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        data,
    )
        .into_response()
}
