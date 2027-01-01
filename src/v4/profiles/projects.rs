//! HTML fragments for the CE project cards and user profile projects list.
use crate::{
    App,
    access::{WebResult, internal},
    v4::{bad_request, web_repository::stock_shell::SPRITE_ICONS},
    web::escape,
};
use axum::Json;
use chrono::{DateTime, Utc};
use serde_json::{Value, json};

#[derive(sqlx::FromRow)]
pub(in crate::v4) struct Project {
    id: i64,
    path: String,
    name: String,
    namespace: String,
    visibility: String,
    stars: i64,
    updated_at: DateTime<Utc>,
    access: Option<i32>,
}

pub(in crate::v4) const VISIBLE: &str = "SELECT v.api_id AS id,v.owner||'/'||v.name AS path,v.display_name AS name,
            n.name AS namespace,v.visibility::text AS visibility,coalesce(p.last_activity_at,p.created_at) AS updated_at,
            greatest(v.direct_level,v.group_level)::int AS access,
            (SELECT count(*) FROM project_stars WHERE project_id=v.id) AS stars
         FROM forge_visible_projects($1) v JOIN namespaces n ON n.id=v.namespace_id JOIN forge_projects p ON p.id=v.id
         WHERE p.deletion_marked_at IS NULL";

pub(super) async fn list(
    app: &App,
    actor: &str,
    username: &str,
    section: &str,
    cards: bool,
    page: u32,
) -> WebResult<Json<Value>> {
    let offset = i64::from(
        page.checked_sub(1)
            .ok_or_else(|| bad_request("Invalid page"))?,
    ) * 20;
    let limit = if cards { 3 } else { 20 };
    let mut rows: Vec<Project> = sqlx::query_as(&format!(
        "{VISIBLE} AND CASE $3
            WHEN 'projects' THEN v.owner=$2 AND n.kind='user'
            WHEN 'starred' THEN EXISTS(SELECT FROM project_stars WHERE username=$2 AND project_id=v.id)
         END ORDER BY updated_at DESC,v.api_id DESC LIMIT $4 OFFSET $5"
    ))
    .bind(actor)
    .bind(username)
    .bind(section)
    .bind(limit as i64 + 1)
    .bind(offset)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let next = rows.len() > limit;
    rows.truncate(limit);
    let html = render(&rows, cards, section == "starred", page, next, |number| {
        format!("/users/{username}/{section}?page={number}")
    });
    Ok(Json(json!({"html":html,"count":rows.len()})))
}

pub(in crate::v4) fn render(
    rows: &[Project],
    cards: bool,
    show_namespace: bool,
    page: u32,
    next: bool,
    page_url: impl Fn(u32) -> String,
) -> String {
    let mut html =
        String::from(r#"<div class="js-projects-list-holder" data-testid="projects-list">"#);
    if rows.is_empty() {
        html.push_str(r#"<div class="nothing-here-block">There are no projects available to be displayed here</div>"#);
    } else {
        html.push_str(if cards {
            r#"<div class="projects-list gl-text-subtle gl-w-full gl-flex gl-flex-col gl-gap-4 gl-overflow-x-auto @lg/panel:gl-flex-row">"#
        }else{r#"<ul class="projects-list gl-text-subtle gl-w-full gl-my-2">"#});
        for row in rows {
            html.push_str(&row.partial(cards, show_namespace));
        }
        html.push_str(if cards { "</div>" } else { "</ul>" });
    }
    if !cards && (next || page > 1) {
        html.push_str(r#"<nav class="gl-pagination"><ul class="pagination">"#);
        for (number, label, show) in [
            (page - 1, "Prev", page > 1),
            (page.saturating_add(1), "Next", next),
        ] {
            if show {
                html.push_str(&format!(
                    r#"<li class="page-item"><a class="page-link" href="{}">{label}</a></li>"#,
                    escape(&page_url(number))
                ));
            }
        }
        html.push_str("</ul></nav>");
    }
    html.push_str("</div>");
    html
}
impl Project {
    pub(in crate::v4) fn partial(&self, cards: bool, show_namespace: bool) -> String {
        let name = escape(&self.name);
        let path = escape(&self.path);
        let color = self.id.rem_euclid(7) + 1;
        let initial = escape(&self.name.chars().take(1).collect::<String>().to_uppercase());
        let namespace = if show_namespace {
            format!(
                r#"<span class="namespace-name gl-font-normal">{}/ </span>"#,
                escape(&self.namespace)
            )
        } else {
            String::new()
        };
        let (icon, label) = match self.visibility.as_str() {
            "public" => (
                "earth",
                "Public - The project can be accessed without any authentication.",
            ),
            "internal" => (
                "shield",
                "Internal - The project can be accessed by any authenticated user except external users.",
            ),
            _ => (
                "lock",
                "Private - Project access must be granted explicitly to each user. If this project is part of a group, access is granted to members of the group.",
            ),
        };
        let visibility = format!(
            r#"<button class="has-tooltip gl-border-0 gl-bg-transparent gl-p-0 gl-leading-0 gl-text-inherit" data-container="body" data-placement="top" title="{label}" type="button" aria-label="{label}"><svg class="s16" data-testid="{icon}-icon"><use href="{SPRITE_ICONS}#{icon}"></use></svg></button>"#
        );
        let stars = format!(
            r#"<span class="gl-flex gl-items-center !gl-ml-0 !gl-text-inherit icon-wrapper has-tooltip stars" title="Stars" data-container="body" data-placement="top"><svg class="s14 gl-mr-2" data-testid="star-o-icon"><use href="{SPRITE_ICONS}#star-o"></use></svg>{}</span>"#,
            self.stars
        );
        let timestamp = self.updated_at.format("%b %-d, %Y %-I:%M%P");
        let updated = format!(
            r#"<time class="js-timeago" title="{timestamp}" datetime="{}" tabindex="0" aria-label="{timestamp}" data-toggle="tooltip" data-placement="top" data-container="body">{}</time>"#,
            self.updated_at.format("%Y-%m-%dT%H:%M:%SZ"),
            self.updated_at.format("%b %-d, %Y")
        );
        if cards {
            format!(
                include_str!("../../../web/profile/project_card.html"),
                name = name,
                path = path,
                color = color,
                initial = initial,
                namespace = namespace,
                visibility = visibility,
                stars = stars,
                updated = updated
            )
        } else {
            let role=self.access.map(|level|{
                let title=match level {50=>"Owner",40=>"Maintainer",30=>"Developer",20=>"Reporter",_=>"Guest"};
                format!(r#"<span class="gl-badge badge badge-pill badge-neutral" data-testid="user-access-role"><span class="gl-badge-content">{title}</span></span>"#)
            }).unwrap_or_default();
            format!(
                include_str!("../../../web/profile/project_row.html"),
                name = name,
                path = path,
                color = color,
                initial = initial,
                namespace = namespace,
                visibility = visibility,
                stars = stars,
                updated = updated,
                role = role
            )
        }
    }
}
