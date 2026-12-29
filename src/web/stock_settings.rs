use crate::{
    App,
    access::{WebResult, internal},
    sessions::page_locale,
    v4::{personal::navigation_counts, user_status, web_repository::stock_shell},
    web::escape,
};
use axum::{
    http::{HeaderMap, HeaderValue, header},
    response::{Html, IntoResponse, Response},
};
use serde_json::json;

pub(crate) const SPRITE: &str =
    "/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg";
const ASSET_PREFIX: &str = "/assets/webpack/";
const STYLE_HASHES: &str = concat!(
    "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=' ",
    "'sha256-0m4RDH5XAiSphI+u4vFSHwQBIbu74TRmLDPrl2D8El0=' ",
    "'sha256-U5z6lPSkjoPaEuFHlUzQKYvdWcpUyVv5MCpZw9gvzCs=' ",
    "'sha256-zisRE3ufxWo5wCyGP6QFuJ7bRaalgv8sGEe8iTW9yRU=' ",
    "'sha256-iQi8HnDMYhR/rg/stOXBtxyJeqmkqxpSKKGnAlAKC1w=' ",
    "'sha256-uwAo7+nYBlbhLMiKLQ7qeDacBcbZyIDxAuoqFe2BgAQ='",
);

#[derive(Clone, Copy)]
pub(crate) struct Page {
    title: &'static str,
    path: &'static str,
    id: &'static str,
    entry: Option<&'static str>,
}

pub(crate) const PROFILE: Page = Page {
    title: "Edit Profile",
    path: "/-/user_settings/profile",
    id: "user_settings:profiles:show",
    entry: Some("pages.user_settings.profiles.show.04ad521c.chunk.js"),
};
pub(crate) const EMAILS: Page = Page {
    title: "Emails",
    path: "/-/profile/emails",
    id: "profiles:emails:index",
    entry: Some("pages.profiles.e1df13f7.chunk.js"),
};
pub(crate) const PREFERENCES: Page = Page {
    title: "Preferences",
    path: "/-/profile/preferences",
    id: "profiles:preferences:show",
    entry: None,
};
pub(crate) const NOTIFICATIONS: Page = Page {
    title: "Notifications",
    path: "/-/profile/notifications",
    id: "profiles:notifications:show",
    entry: Some("pages.profiles.notifications.show.dbad5f8d.chunk.js"),
};
pub(crate) const SSH_KEYS: Page = Page {
    title: "SSH keys",
    path: "/-/user_settings/ssh_keys",
    id: "user_settings:ssh_keys:index",
    entry: Some("pages.user_settings.ssh_keys.9218aba7.chunk.js"),
};
pub(crate) const SSH_KEY: Page = Page {
    id: "user_settings:ssh_keys:show",
    ..SSH_KEYS
};
pub(crate) const PAT: Page = Page {
    title: "Personal access tokens",
    path: "/-/user_settings/personal_access_tokens",
    id: "user_settings:personal_access_tokens:index",
    entry: Some("pages.user_settings.personal_access_tokens.3ecd1c0f.chunk.js"),
};
pub(crate) const PAT_LEGACY: Page = Page {
    title: "Generate legacy token",
    id: "user_settings:personal_access_tokens:legacy_new",
    entry: Some("pages.user_settings.personal_access_tokens.legacy_new.f6ba306b.chunk.js"),
    ..PAT
};
pub(crate) const PAT_GRANULAR: Page = Page {
    title: "Generate fine-grained token",
    id: "user_settings:personal_access_tokens:granular_new",
    entry: Some("pages.user_settings.personal_access_tokens.granular_new.e7ff7702.chunk.js"),
    ..PAT
};
pub(crate) const INTEGRATION_ACCOUNTS: Page = Page {
    title: "Integration accounts",
    path: "/-/user_settings/integration_accounts",
    id: "profiles:chat_names:index",
    entry: Some("pages.profiles.e1df13f7.chunk.js"),
};
pub(crate) const INTEGRATION_ACCOUNT_NEW: Page = Page {
    id: "profiles:chat_names:new",
    ..INTEGRATION_ACCOUNTS
};
pub(crate) const ACTIVE_SESSIONS: Page = Page {
    title: "Active sessions",
    path: "/-/user_settings/active_sessions",
    id: "user_settings:active_sessions:index",
    entry: None,
};
pub(crate) const TWO_FACTOR_AUTH: Page = Page {
    title: "Password and authentication",
    path: "/-/profile/two_factor_auth",
    id: "profiles:two_factor_auths:show",
    entry: Some("pages.profiles.two_factor_auths.c45e5633.chunk.js"),
};
pub(crate) const PASSKEY: Page = Page {
    id: "profiles:passkeys:new",
    entry: Some("pages.profiles.passkeys.new.274981d2.chunk.js"),
    ..TWO_FACTOR_AUTH
};
pub(crate) const TWO_FACTOR_CODES: Page = Page {
    id: "profiles:two_factor_auths:codes",
    ..TWO_FACTOR_AUTH
};
pub(crate) const TWO_FACTOR_REGISTERED: Page = Page {
    id: "profiles:two_factor_auths:create",
    ..TWO_FACTOR_CODES
};

pub(crate) struct Body<'a> {
    pub(crate) html: &'a str,
    pub(crate) notice: &'a str,
    pub(crate) assets: &'a str,
    pub(crate) breadcrumb: Option<(&'a str, &'a str)>,
    pub(crate) webauthn: Option<serde_json::Value>,
    pub(crate) csrf_token: Option<&'a str>,
}

impl<'a> Body<'a> {
    pub(crate) fn html(html: &'a str) -> Self {
        Self {
            html,
            notice: "",
            assets: "",
            breadcrumb: None,
            webauthn: None,
            csrf_token: None,
        }
    }
}

pub(crate) async fn render(
    app: &App,
    headers: &HeaderMap,
    actor: &str,
    page: Page,
    body: Body<'_>,
) -> WebResult<Response> {
    let stock_shell::Account {
        id,
        name,
        instance_admin: admin,
        appearance,
        avatar: has_avatar,
        can_create_project,
        can_create_group,
    } = stock_shell::Account::load(app, actor).await?;
    let appearance =
        crate::profile_settings::Appearance::from_viewer(&appearance.unwrap_or_default());
    let status = user_status::sidebar(app, actor).await?;
    let lang = page_locale(headers);
    let nonce = uuid::Uuid::new_v4().simple();
    let avatar_url = has_avatar.then(|| format!("/api/v4/users/{id}/avatar"));
    let create = stock_shell::create_groups(can_create_project, can_create_group, lang, vec![]);
    let mut bootstrap = json!({
        "revision":"1d622aeef06", "version":"19.6.2", "api_version":"v4",
        "relative_url_root":"", "asset_host":null, "webpack_public_path":ASSET_PREFIX,
        "features":{}, "locale":lang,
        "gitlab_url":app.origin.origin().ascii_serialization(), "secure":app.origin.scheme()=="https",
        "current_user_id":id, "current_username":actor, "current_user_fullname":name,
        "current_user_avatar_url":avatar_url, "sprite_icons":SPRITE, "pat_prefix":"glpat-",
        "first_day_of_week":1, "time_display_relative":true,
    });
    appearance.bootstrap(&mut bootstrap);
    if let Some(options) = body.webauthn {
        bootstrap["webauthn"] = json!({"options":options});
    }
    let bootstrap = bootstrap.to_string().replace('<', "\\u003c");
    let access = [
        TWO_FACTOR_AUTH.path,
        SSH_KEYS.path,
        PAT.path,
        ACTIVE_SESSIONS.path,
    ]
    .contains(&page.path);
    let link = |id, title, child: Page, icon| {
        json!({
            "id":id,"title":title,"link":child.path,"icon":icon,
            "is_active":page.path==child.path,"items":[]
        })
    };
    let access_items = [
        link(
            "password_and_authentication",
            "Password and authentication",
            TWO_FACTOR_AUTH,
            "",
        ),
        link("personal_access_tokens", "Personal access tokens", PAT, ""),
        link("ssh_keys", "SSH keys", SSH_KEYS, ""),
        link("active_sessions", "Active sessions", ACTIVE_SESSIONS, ""),
    ];
    let sidebar = escape(&json!({
        "logo_url":super::brand::current().logo_url(),
        "panel_type":"profile", "current_context_header":"User settings", "current_context":{},
        "current_menu_items":[
            link("profile_menu", "Profile", PROFILE, "profile"),
            {"id":"access_menu","title":"Access","link":"/-/profile/two_factor_auth","icon":"key",
             "is_active":access,"items":access_items},
            link("chat_menu","Integration accounts",INTEGRATION_ACCOUNTS,"connected"),
            link("emails_menu", "Emails", EMAILS, "mail"),
            link("notifications_menu", "Notifications", NOTIFICATIONS, "notifications"),
            link("preferences_menu", "Preferences", PREFERENCES, "preferences")
        ],
        "is_logged_in":true, "name":name, "username":actor, "avatar_url":avatar_url,
        "admin_mode":{"user_is_admin":admin}, "create_new_menu_groups":create, "search":{"search_context":{}},
        "status":status,
        "user_counts":navigation_counts(app, actor).await?,
    }).to_string());
    let mut breadcrumbs = vec![
        json!({"text":"User Settings","href":PROFILE.path,"avatarPath":null}),
        json!({"text":page.title,"href":page.path,"avatarPath":null}),
    ];
    let title = if let Some((text, href)) = body.breadcrumb {
        breadcrumbs.push(json!({"text":text,"href":href,"avatarPath":null}));
        format!("{} · {}", escape(text), page.title)
    } else {
        page.title.to_owned()
    };
    let breadcrumbs = escape(&json!(breadcrumbs).to_string());
    let locale_tag = app
        .stock_ce_assets
        .as_ref()
        .and_then(|assets| assets.locale(lang))
        .map_or_else(String::new, |source| {
            format!(r#"<script defer src="{}"></script>"#, escape(source))
        });
    let entry = page.entry.map_or_else(String::new, |entry| {
        format!(r#"<script defer src="{ASSET_PREFIX}{entry}"></script>"#)
    });
    let search =
        if page.path == PAT.path || page.path == INTEGRATION_ACCOUNTS.path || page.id == PASSKEY.id
        {
            String::new()
        } else {
            let label = if lang == "ru" {
                "Поиск настроек"
            } else {
                "Search settings"
            };
            format!(
                include_str!("../../web/settings/search.html"),
                label = label
            )
        };
    let preview = if page.id == PROFILE.id { " blob:" } else { "" };
    let policy = HeaderValue::from_str(&format!(
        "default-src 'none'; script-src 'self' 'nonce-{nonce}'; style-src 'self' {STYLE_HASHES}; style-src-attr 'unsafe-inline'; img-src 'self' data:{preview}; connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )).map_err(internal)?;
    let (light, dark) = appearance.media();
    let html = format!(
        include_str!("../../web/settings/profile_stock.html"),
        bootstrap_tag = format_args!(
            r#"<script nonce="{nonce}">{color_mode_script}window.gon={bootstrap};window.gl={{onlySendDuoEvents:true,duoEvents:[]}};</script>"#,
            color_mode_script = appearance.color_mode_script(),
        ),
        appearance = appearance.classes(),
        light = light,
        dark = dark,
        layout = if appearance.fluid() {
            ""
        } else {
            " container-limited"
        },
        lang = lang,
        title = title,
        page_id = page.id,
        csrf_token = body.csrf_token.map_or_else(|| nonce.to_string(), escape),
        locale_tag = locale_tag,
        entry = entry,
        search = search,
        sidebar = sidebar,
        breadcrumbs = breadcrumbs,
        content = body.html,
        notice = body.notice,
        assets = body.assets,
    );
    Ok((
        [
            (header::CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (header::CONTENT_SECURITY_POLICY, policy),
            (
                header::X_CONTENT_TYPE_OPTIONS,
                HeaderValue::from_static("nosniff"),
            ),
        ],
        Html(super::brand::current().page(html, true)),
    )
        .into_response())
}
