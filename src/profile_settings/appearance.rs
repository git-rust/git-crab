//! Color modes, themes and layout choices from GitLab CE 19.6.2.
use crate::web::escape;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::borrow::Cow;

#[derive(Clone, Copy, Serialize)]
struct Choice {
    id: u8,
    name: &'static str,
    css_class: &'static str,
}

const fn choice(id: u8, name: &'static str, css_class: &'static str) -> Choice {
    Choice {
        id,
        name,
        css_class,
    }
}

const MODES: [Choice; 3] = [
    choice(1, "Light", "gl-light"),
    choice(2, "Dark", "gl-dark"),
    choice(3, "Auto", "gl-system"),
];
const THEMES: [Choice; 6] = [
    choice(3, "Default", "ui-neutral"),
    choice(1, "Indigo", "ui-indigo"),
    choice(4, "Blue", "ui-blue"),
    choice(5, "Green", "ui-green"),
    choice(9, "Red", "ui-red"),
    choice(2, "Gray", "ui-gray"),
];

#[derive(Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Appearance {
    pub(super) color_mode_id: Option<u8>,
    pub(super) theme_id: Option<u8>,
    pub(super) layout: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) keyboard_shortcuts_enabled: Option<bool>,
}

const LIGHT: &str = "(prefers-color-scheme: light)";
const DARK: &str = "(prefers-color-scheme: dark)";

impl Appearance {
    pub(crate) fn valid(&self) -> bool {
        self.color_mode_id
            .is_none_or(|id| MODES.iter().any(|mode| mode.id == id))
            && self
                .theme_id
                .is_none_or(|id| THEMES.iter().any(|theme| theme.id == id))
            && matches!(self.layout.as_deref(), None | Some("fixed" | "fluid"))
    }

    pub(crate) fn from_viewer(data: &Value) -> Self {
        Self::deserialize(data).unwrap_or_default()
    }

    fn mode(&self) -> Choice {
        MODES
            .into_iter()
            .find(|mode| Some(mode.id) == self.color_mode_id)
            .unwrap_or(MODES[2])
    }

    fn theme(&self) -> Choice {
        THEMES
            .into_iter()
            .find(|theme| Some(theme.id) == self.theme_id)
            .unwrap_or(THEMES[0])
    }

    pub(crate) fn theme_id(&self) -> u8 {
        self.theme().id
    }

    pub(crate) fn classes(&self) -> String {
        format!("{} {}", self.mode().css_class, self.theme().css_class)
    }

    pub(crate) fn fluid(&self) -> bool {
        self.layout.as_deref() == Some("fluid")
    }

    pub(crate) fn bootstrap(&self, gon: &mut Value) {
        let mode = self.mode();
        gon["keyboard_shortcuts_enabled"] = json!(self.keyboard_shortcuts_enabled.unwrap_or(true));
        gon["user_color_mode"] = json!(mode.css_class);
        gon["user_color_scheme"] = json!(if mode.id == 2 { "dark" } else { "white" });
        gon["user_dark_color_scheme"] = json!("dark");
    }

    pub(crate) fn color_mode_script(&self) -> &'static str {
        if self.mode().id == 3 {
            include_str!("../../web/settings/application_color_mode.js")
        } else {
            ""
        }
    }

    pub(crate) fn media(&self) -> (&'static str, &'static str) {
        match self.mode().id {
            1 => ("all", "not all"),
            2 => ("not all", "all"),
            _ => (LIGHT, DARK),
        }
    }

    // Only the pinned stylesheet tags are passed here, never user-provided HTML.
    pub(crate) fn styles<'a>(&self, tags: &'a str) -> Cow<'a, str> {
        let (light, dark) = self.media();
        if light == LIGHT {
            Cow::Borrowed(tags)
        } else {
            Cow::Owned(tags.replace(LIGHT, light).replace(DARK, dark))
        }
    }

    pub(super) fn modes() -> String {
        escape(&json!(MODES).to_string())
    }

    pub(super) fn themes() -> String {
        escape(&json!(THEMES).to_string())
    }

    pub(super) fn theme_classes() -> String {
        THEMES.map(|theme| theme.css_class).join(" ")
    }

    pub(super) fn controls(&self, modes: &str) -> String {
        let checked = |yes| if yes { "checked" } else { "" };
        let theme_choices = THEMES
            .into_iter()
            .map(|theme| {
                format!(
                    include_str!("../../web/settings/theme.html"),
                    preview = include_str!("../../web/settings/theme.svg"),
                    class = theme.css_class,
                    id = theme.id,
                    name = theme.name,
                    checked = checked(self.theme().id == theme.id)
                )
            })
            .collect::<String>();
        format!(
            include_str!("../../web/settings/appearance.html"),
            modes = modes,
            mode_id = self.mode().id,
            theme_choices = theme_choices,
            fixed = checked(!self.fluid()),
            fluid = checked(self.fluid()),
        )
    }
}
