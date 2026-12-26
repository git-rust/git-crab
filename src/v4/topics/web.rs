//! GitLab FOSS CE 19.6.2 shared/projects/_topics and explore/projects/topic.
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{bad_request, issues, profiles::projects, viewer},
    web::{auxiliary_page, escape},
};
use axum::{
    extract::{Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use serde::Deserialize;
use serde_json::Value;
use std::fmt::Write as _;

// CE's topic_explore_projects_cleaned_path encodes the form component first,
// then escapes percent signs when placing the result in a route segment.
fn path(topic: &str) -> String {
    let encoded = url::form_urlencoded::byte_serialize(topic.as_bytes()).collect::<String>();
    let segment = if matches!(topic, "." | "..") {
        "%252E".repeat(topic.len())
    } else {
        encoded.replace('%', "%25")
    };
    format!("/explore/projects/topics/{segment}")
}

fn truncated(topic: &str, limit: usize) -> String {
    let prefix: String = topic.chars().take(limit - 3).collect();
    escape(&format!("{prefix}..."))
}

pub(in crate::v4) fn links(values: &Value, lang: &str) -> String {
    const VISIBLE: usize = 3;
    let Some(topics) = values.as_array().filter(|items| !items.is_empty()) else {
        return String::new();
    };
    let mut html = String::from(
        r#"<div class="gl-mb-5"><div class="gl-w-full gl-inline-flex gl-flex-wrap gl-text-base gl-font-normal gl-items-center gl-gap-2" data-testid="project_topic_list">"#,
    );
    for (index, topic) in topics.iter().filter_map(Value::as_str).enumerate() {
        if index == VISIBLE {
            let count = topics.len() - VISIBLE;
            let (show, more) = if lang == "ru" {
                (format!("Показать ещё {count}"), format!("Ещё {count}"))
            } else {
                (format!("Show {count} more"), format!("+ {count} more"))
            };
            write!(html, r#"<span class="gl-inline-flex gl-flex-wrap gl-items-center gl-gap-2 js-toggle-container">
<button type="button" class="btn btn-default btn-sm btn-default-tertiary gl-button !gl-whitespace-nowrap !gl-text-subtle js-toggle-button js-toggle-content" aria-label="{show}"><span class="gl-button-text"><span class="js-toggle-text gl-text-sm">{more}</span></span></button>"#).unwrap();
        }
        let hidden = if index >= VISIBLE {
            " js-toggle-content gl-hidden"
        } else {
            ""
        };
        let url = path(topic);
        let full = escape(topic);
        let (label, tooltip, attributes) = if topic.chars().count() > 15 {
            (
                truncated(topic, 15),
                " has-tooltip",
                format!(r#" data-container="body" title="{full}""#),
            )
        } else {
            (full, "", String::new())
        };
        write!(html, r#"<a class="gl-badge badge badge-pill badge-muted{tooltip}{hidden}" href="{url}" itemprop="keywords"{attributes}><span class="gl-badge-content">{label}</span></a>"#).unwrap();
    }
    if topics.len() > VISIBLE {
        html.push_str("</span>");
    }
    html.push_str("</div></div>");
    html
}

#[derive(Deserialize)]
pub(in crate::v4) struct Filter {
    name: Option<String>,
    page: Option<u32>,
}

pub(in crate::v4) async fn page(
    State(app): State<App>,
    headers: HeaderMap,
    Path(segment): Path<String>,
    Query(query): Query<Filter>,
) -> WebResult<Response> {
    let actor = viewer(&app, &headers).await?;
    let encoded = segment.replace('+', " ");
    let name = percent_encoding::percent_decode_str(&encoded)
        .decode_utf8()
        .map_err(|_| missing())?;
    if name.chars().any(char::is_control) || name.chars().count() > 255 {
        return Err(missing());
    }
    let page = query.page.unwrap_or(1);
    let search = query.name.as_deref().unwrap_or_default().trim();
    if page == 0 || search.chars().any(char::is_control) {
        return Err(bad_request("Invalid topic filter"));
    }
    let mut tx = issues::snapshot(&app.db).await?;
    // Check access and render the filtered list against one snapshot. Detached
    // topic IDs and names used only on hidden projects cannot be discovered.
    let (id, topic): (i64, String) = sqlx::query_as(&format!(
        "SELECT t.id,t.name {} WHERE lower(t.name)=lower($2) AND p.deletion_marked_at IS NULL
         ORDER BY (t.name=$2) DESC,t.id LIMIT 1",
        super::VISIBLE
    ))
    .bind(&actor)
    .bind(&*name)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let url = path(&topic);
    let ru = crate::sessions::page_locale(&headers) == "ru";
    let text = |en, rus| if ru { rus } else { en };
    let projects = if !search.is_empty() && search.chars().count() < 3 {
        let prompt = text(
            "Enter at least three characters to search",
            "Введите не менее трёх символов для поиска",
        );
        format!(r#"<div class="nothing-here-block"><h5>{prompt}</h5></div>"#)
    } else {
        let mut rows: Vec<projects::Project> = sqlx::query_as(&format!(
            "{} AND $2 = ANY(p.topics) AND NOT p.archived AND
               (strpos(lower(v.display_name),lower($3))>0 OR strpos(lower(v.name),lower($3))>0)
             ORDER BY updated_at DESC,v.api_id DESC LIMIT 21 OFFSET $4",
            projects::VISIBLE
        ))
        .bind(&actor)
        .bind(&topic)
        .bind(search)
        .bind(i64::from(page - 1) * 20)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
        let next = rows.len() > 20;
        rows.truncate(20);
        projects::render(&rows, false, true, page, next, |number| {
            let params = url::form_urlencoded::Serializer::new(String::new())
                .append_pair("name", search)
                .append_pair("page", &number.to_string())
                .finish();
            format!("{url}?{params}")
        })
    };
    tx.commit().await.map_err(internal)?;
    let heading = if topic.chars().count() > 50 {
        format!(
            r#"<span class="gl-str-truncated has-tooltip" title="{}">{}</span>"#,
            escape(&topic),
            truncated(&topic, 50)
        )
    } else {
        escape(&topic)
    };
    let body = format!(
        include_str!("../../../web/explore/topic.html"),
        color = id.rem_euclid(7) + 1,
        initial = escape(&topic.chars().take(1).collect::<String>().to_uppercase()),
        heading = heading,
        url = url,
        name = escape(search),
        filter = text("Filter by name", "Фильтр по имени"),
        label = text("Projects with this topic", "Проекты с этой темой"),
        projects = projects,
    );
    Ok(auxiliary_page(
        &headers,
        &topic,
        &body,
        actor.is_empty(),
        "",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn overview_topics_keep_route_segments_and_labels_separate() {
        assert!(links(&json!([]), "en").is_empty());
        assert_eq!(path(".."), "/explore/projects/topics/%252E%252E");
        assert_eq!(
            path("rust/web + ci"),
            "/explore/projects/topics/rust%252Fweb+%252B+ci"
        );
        let visible = links(&json!(["one", "two", "123456789012345"]), "en");
        assert!(!visible.contains("js-toggle-button"));
        assert!(visible.contains(">123456789012345</span>"));
        let extra = links(&json!(["1", "2", "3", "界".repeat(16)]), "en");
        assert_eq!(extra.matches("js-toggle-content gl-hidden").count(), 1);
        assert!(extra.contains(&format!(">{}...</span>", "界".repeat(12))));
    }
}
