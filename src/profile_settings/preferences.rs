//! GitLab FOSS profiles/preferences/show, appearance, editing and localization sections.
use super::{Appearance, form_fields, load};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    sessions::{
        authenticate_browser, lock_browser_account, page_locale, same_origin, set_language_cookie,
    },
    stock_ce_assets,
    web::stock_settings,
};
use axum::{
    Json,
    extract::{Request, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
};
use serde_json::json;

pub(super) const PATH: &str = "/-/profile/preferences";

pub(super) async fn show(app: &App, headers: &HeaderMap, actor: &str) -> WebResult<Response> {
    let details = load(app, actor)
        .await?
        .profile_details
        .unwrap_or_default()
        .0;
    let language = match details.preferred_language.as_deref() {
        Some(lang @ ("en" | "ru")) => lang,
        _ => page_locale(headers),
    };
    let editor = details.text_editor.as_deref().unwrap_or("rich_text_editor");
    let appearance = details.appearance.unwrap_or_default();
    let modes = Appearance::modes();
    let checked = |value| if value { "checked" } else { "" };
    let html = format!(
        include_str!("../../web/settings/preferences.html"),
        appearance = appearance.controls(&modes),
        classes = Appearance::theme_classes(),
        modes = modes,
        themes = Appearance::themes(),
        language = language,
        shortcuts = checked(details.project_shortcut_buttons.unwrap_or(true)),
        keyboard = checked(appearance.keyboard_shortcuts_enabled.unwrap_or(true)),
        enabled = checked(editor != "not_set"),
        rich = checked(editor == "rich_text_editor"),
        plain = checked(editor == "plain_text_editor"),
    );
    let scripts = stock_ce_assets::scripts_excluding(
        &["pages.profiles.preferences.show"],
        include_str!("../../web/settings/profile_stock.html"),
    );
    let assets = format!(
        r#"<link rel="stylesheet" href="/assets/page_bundles/profiles/preferences-879d9491b8805a32939f18ef59f58fefda401b396e91c92bb32fad7417c14af5.css">{scripts}"#
    );
    stock_settings::render(
        app,
        headers,
        actor,
        stock_settings::PREFERENCES,
        stock_settings::Body {
            assets: &assets,
            ..stock_settings::Body::html(&html)
        },
    )
    .await
}

pub(super) async fn update(
    State(app): State<App>,
    method: Method,
    headers: HeaderMap,
    request: Request,
) -> WebResult<Response> {
    if !same_origin(&app, &headers) {
        return Err(WebError(
            StatusCode::FORBIDDEN,
            "A same-origin form is required",
        ));
    }
    let (actor, digest) = authenticate_browser(&app.db, &headers).await?;
    let (fields, _) = form_fields(&app, request).await?;
    if method == Method::POST
        && fields
            .get("_method")
            .is_none_or(|value| !value.eq_ignore_ascii_case("put"))
    {
        return Err(WebError(StatusCode::METHOD_NOT_ALLOWED, "Expected PUT"));
    }
    let language = fields.get("user[preferred_language]").map(String::as_str);
    let editor = fields.get("user[text_editor]").map(String::as_str);
    let invalid = || WebError(StatusCode::UNPROCESSABLE_ENTITY, "Invalid preferences");
    let checkbox = |key| match fields.get(key).map(String::as_str) {
        Some("1") => Ok(Some(true)),
        Some("0") => Ok(Some(false)),
        None => Ok(None),
        _ => Err(invalid()),
    };
    let shortcuts = checkbox("user[project_shortcut_buttons]")?;
    let id = |key| {
        fields
            .get(key)
            .map(|value| value.parse::<u8>())
            .transpose()
            .map_err(|_| invalid())
    };
    let appearance = Appearance {
        color_mode_id: id("user[color_mode_id]")?,
        theme_id: id("user[theme_id]")?,
        layout: fields.get("user[layout]").cloned(),
        keyboard_shortcuts_enabled: checkbox("user[keyboard_shortcuts_enabled]")?,
    };
    let has_appearance = appearance.color_mode_id.is_some()
        || appearance.theme_id.is_some()
        || appearance.layout.is_some()
        || appearance.keyboard_shortcuts_enabled.is_some();
    if language.is_none() && editor.is_none() && shortcuts.is_none() && !has_appearance
        || !appearance.valid()
        || !matches!(language, None | Some("en" | "ru"))
        || !matches!(
            editor,
            None | Some("not_set" | "rich_text_editor" | "plain_text_editor")
        )
    {
        return Err(invalid());
    }

    let mut tx = app.db.begin().await.map_err(internal)?;
    lock_browser_account(&mut tx, &actor, &digest).await?;
    sqlx::query(
        "UPDATE accounts SET profile_details=coalesce(profile_details,'{}'::jsonb) ||
                 jsonb_strip_nulls($2::jsonb) ||
                 CASE WHEN $3::jsonb IS NULL THEN '{}'::jsonb
                      ELSE jsonb_build_object('appearance',coalesce(profile_details->'appearance','{}'::jsonb)
                           || jsonb_strip_nulls($3::jsonb)) END
          WHERE username=$1",
    )
    .bind(&actor)
    .bind(json!({"preferred_language":language, "text_editor":editor, "project_shortcut_buttons":shortcuts}))
    .bind(has_appearance.then_some(sqlx::types::Json(appearance)))
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    let mut response = Json(json!({"message":"Preferences saved."})).into_response();
    if let Some(lang) = language {
        set_language_cookie(&mut response, lang);
    }
    Ok(response)
}
